"""原两人的生活功能（主动联系、日程、相机、购物回执）只落到本人在场、没有其他居民的房间。

沿用 test_resident_group 的 A/B/C 对照房：A 房扩员，B 房原两人默认名单，C 房原第二槽已离开。
"""
from unittest.mock import AsyncMock, MagicMock, patch

import resident_scenes as scenes
import residents as r
from test_resident_group import GroupBase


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

    async def test_workspace_routes_stay_out_of_expanded_rooms(self):
        import resident_runtime
        expanded, pair = await self.cr._room_roster("A"), await self.cr._room_roster("B")
        for actor in r.LEGACY_IDS:
            with self.subTest(actor=actor), self.assertRaises(resident_runtime.RouteError):
                self.cr._reply_route(actor, "cli-x", expanded, False)
        with self.assertRaises(resident_runtime.RouteError):
            resident_runtime.require_scene_route(resident_runtime.CLI_ALIAS)
        self.assertEqual(self.cr._reply_route(r.COMPANION, "cli-x", pair, True).key, "cli-x", "原两人房照旧")
        events = await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=r.COMPANION,
                                                                                   connor_model="cli-x")))
        self.assertEqual([f for f in self.frames if f["actor"] == r.COMPANION], [], "没有调用命令行线路")
        [failed] = [e for e in events if e.get("type") == "connor_failed"]
        self.assertIn("换一条接口线路", failed["content"])
        self.assertEqual([row[1] for row in await self.replies("A")], [r.COMPANION], "只留一条可重生的失败提示")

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
