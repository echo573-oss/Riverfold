"""原两人的生活功能（主动联系、日程、相机、购物回执）只落到本人在场、没有其他居民的房间；
扩员房里的线路只走核对过的接口线路。

沿用 test_resident_group 的 A/B/C 对照房：A 房扩员，B 房原两人默认名单，C 房原第二槽已离开。
"""
from unittest.mock import AsyncMock, MagicMock, patch

import resident_scenes as scenes
import residents as r
from test_resident_group import GUEST, GroupBase

# 线路解析会走到的几类本机工作区线路；默认线路（DEFAULT_MODEL）也是本机命令行线路。
WORKSPACE_MODELS = {
    "AGY · Gemini 4 Hydrogen": {"provider": "antigravity_cli", "model": "gemini-4-hydrogen"},
    "AGY · Gemini 4 Neon": {"provider": "antigravity_cli", "model": "gemini-4-neon"},
    "AGY ACP · Gemini Argon": {"provider": "antigravity_acp", "model": "gemini-4-argon"},
    "Kiro ACP · Claude": {"provider": "kiro_acp", "model": "claude"},
    "Codex-5.6-Sol": {"provider": "codex_cli", "model": "gpt"},
    "Codex": {"provider": "codex_cli", "model": "gpt"},
    "CLI-3.1pro": {"provider": "gemini_cli", "model": "gemini-3.1-pro"},
    "DeepSeek V4.1 Flash": {"provider": "deepseek", "model": "deepseek-flash"},
}
# 旧别名、推理强度后缀、已停用、未知键与直接的命令行键：不核对时都会在模型调用里变成本机工作区线路。
BYPASSES = ("AGY ACP · 实验（Argon）", "AGY · Gemini 4 Neon (High)", "CLI-3.1pro", "deleted-custom-model-key",
            "Codex", "Codex-5.6-Sol", "Kiro ACP · Claude", "AGY ACP · Gemini Argon")


class LifeRoomTests(GroupBase):
    async def test_life_features_land_only_in_rooms_without_other_residents(self):
        import active_window_state
        import autonomy
        manager = MagicMock()
        with patch.object(active_window_state, "_upsert_many", AsyncMock()):
            for room in ("A", "B", "C"):
                await active_window_state.record_chatroom_active(room, "group", manager_obj=manager)
        self.assertEqual([c.args for c in manager.set_aion_last_active.call_args_list], [("chatroom:B",), ("chatroom:C",)])
        self.assertEqual([c.args for c in manager.set_connor_last_active.call_args_list], [("B",)])
        async with self.database.get_db() as db:
            rooms = await (await db.execute(
                f"SELECT r.id FROM chatroom_rooms r WHERE {scenes.life_room_sql(r.COMPANION)} ORDER BY r.id")).fetchall()
            self.assertEqual([row[0] for row in rooms], ["B"])
            with self.assertRaises(r.IdentityError):
                await scenes.require_life_room(db, "A", r.PRIMARY)
        with self.assertRaises(r.IdentityError):
            await autonomy._save_autonomy_chatroom_message("A", r.PRIMARY, "主动醒来")
        from routes import doudizhu
        self.assertEqual(await doudizhu._latest_group_room_id(), "B", "牌局结算只同步到原两人都在的群聊")
        self.assertEqual((await doudizhu._latest_group_context())[0], "B")

    async def test_expanded_room_routes_are_checked_with_the_same_resolution_as_execution(self):
        import config
        import resident_runtime
        expanded, pair = await self.cr._room_roster("A"), await self.cr._room_roster("B")
        with patch.dict(config.MODELS, WORKSPACE_MODELS):
            for key in BYPASSES:
                executed = config.MODELS[config.resolve_model_key(key)]["provider"]
                self.assertNotIn(executed, resident_runtime.API_PROVIDERS, f"{key} 不核对时会执行 {executed}")
                for actor in r.LEGACY_IDS:
                    with self.subTest(key=key, actor=actor), self.assertRaises(resident_runtime.RouteError):
                        self.cr._reply_route(actor, key, expanded, False)
            route = self.cr._reply_route(r.PRIMARY, "DeepSeek V4.1 Flash", expanded, False)
            self.assertEqual((route.key, route.resolved), ("DeepSeek V4.1 Flash", "DeepSeek V4.1 Flash"))
            self.assertEqual(self.cr._reply_route(r.COMPANION, "Codex", pair, True).resolved, "Codex", "原两人房照旧")
            # 新居民的房间覆盖与线路绑定按同一口径。
            await self.set_model("A", GUEST, "AGY · Gemini 4 Neon (High)")
            with self.assertRaises(resident_runtime.RouteError):
                resident_runtime.resident_route(await self.cr._room_roster("A"), GUEST)
            # 端到端：执行的就是核对过的键；不合格的线路这次显式失败，不改用别的线路。
            await self.set_model("A", r.PRIMARY, "DeepSeek V4.1 Flash")
            await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=r.PRIMARY)))
            self.assertEqual(self.frame(r.PRIMARY)["model"], "DeepSeek V4.1 Flash")
            events = await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(
                speaker=r.COMPANION, connor_model="AGY ACP · 实验（Argon）")))
        self.assertEqual([f for f in self.frames if f["actor"] == r.COMPANION], [], "没有调用任何线路")
        [failed] = [e for e in events if e.get("type") == "connor_failed"]
        self.assertIn("换一条接口线路", failed["content"])

    async def test_reminders_and_camera_wakeups_fall_back_from_expanded_rooms(self):
        import camera
        import schedule
        with patch.object(schedule.manager, "get_aion_last_active", return_value="chatroom:A"), \
                patch.object(schedule.manager, "get_connor_last_active", return_value="A"):
            self.assertEqual(await schedule.schedule_mgr._checked_target({"origin": r.PRIMARY}),
                             ({"type": "private"}, r.PRIMARY), "岚的提醒回私聊")
            with self.assertRaises(r.IdentityError, msg="Lumi 没有单聊可回时不发"):
                await schedule.schedule_mgr._checked_target({"origin": r.COMPANION})
            self.assertEqual(await camera.cam._resolve_actor_target(r.PRIMARY), {"type": "private", "conv_id": "p"})
            self.assertIsNone(await camera.cam._resolve_actor_target(r.COMPANION))
        with patch.object(schedule.manager, "get_aion_last_active", return_value="chatroom:B"):
            self.assertEqual(await schedule.schedule_mgr._checked_target({"origin": r.PRIMARY}),
                             ({"type": "chatroom", "room_id": "B"}, r.PRIMARY))
            self.assertEqual(await camera.cam._resolve_actor_target(r.PRIMARY),
                             {"type": "chatroom", "room_id": "B", "room_type": scenes.GROUP})

