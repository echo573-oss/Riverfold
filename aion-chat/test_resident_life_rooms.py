"""原两人的生活功能（主动联系、日程、相机、位置、牌局战报、购物回执、厨房、串门、愿望、维修成果）只落到
没有其他居民的房间；扩员房里的线路只走核对过的接口线路。

沿用 test_resident_group 的 A/B/C 对照房：A 房扩员，B 房原两人默认名单，C 房原第二槽已离开。
"""
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import resident_scenes as scenes
import residents as r
from test_resident_group import GUEST, GroupBase

# 覆盖现役已核验隔离陪伴线路与未放行（隐藏、停用、未知、编码代理）线路。
WORKSPACE_MODELS = {
    "AGY · Gemini 4 Hydrogen": {"provider": "antigravity_cli", "model": "gemini-4-hydrogen"},
    "AGY · Gemini 4 Neon": {"provider": "antigravity_cli", "model": "gemini-4-neon"},
    "AGY ACP · Gemini Argon": {"provider": "antigravity_acp", "model": "gemini-4-argon"},
    "Kiro ACP · Claude": {"provider": "kiro_acp", "model": "claude"},
    "Codex-5.6-Sol": {"provider": "codex_cli", "model": "gpt"},
    "CLI-3.1pro": {"provider": "gemini_cli", "model": "gemini-3.1-pro"},
    "Coding-Agent": {"provider": "coding_agent", "model": "dev"},
    "DeepSeek V4.1 Flash": {"provider": "deepseek", "model": "deepseek-flash"},
}
# 隐藏旧 CLI、强度后缀、已停用、未知键与未审计编码代理：不核对时会执行隐藏/未审计或回退到 DEFAULT_MODEL（antigravity_cli）。
BYPASSES = ("AGY · Gemini 4 Hydrogen", "AGY · Gemini 4 Neon (High)", "CLI-3.1pro",
            "deleted-custom-model-key", "Coding-Agent")
# 已通过隔离核验的陪伴线路（含旧别名到已核验 ACP 的同源解析）。
ADMITTED = (
    ("DeepSeek V4.1 Flash", "DeepSeek V4.1 Flash"),
    ("Codex-5.6-Sol", "Codex-5.6-Sol"),
    ("Kiro ACP · Claude", "Kiro ACP · Claude"),
    ("AGY ACP · Gemini Argon", "AGY ACP · Gemini Argon"),
    ("AGY ACP · 实验（Argon）", "AGY ACP · Gemini Argon"),
)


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
        cfg_codex = {"connor_name": "乙", "connor_model": "Codex", "aion_model": "DeepSeek V4.1 Flash", "reply_order": "aion"}
        with patch.dict(config.MODELS, WORKSPACE_MODELS, clear=True), \
                patch.object(self.cr, "load_chatroom_config", lambda: cfg_codex):
            for key in BYPASSES:
                executed = config.MODELS[config.resolve_model_key(key)]["provider"]
                self.assertNotIn(executed, resident_runtime.COMPANION_PROVIDERS, f"{key} 不核对时会执行 {executed}")
                for actor in r.LEGACY_IDS:
                    with self.subTest(key=key, actor=actor), self.assertRaises(resident_runtime.RouteError):
                        self.cr._reply_route(actor, key, expanded, False)
            # 岚、Lumi 与新居民都能在扩员房使用已通过隔离核验的 API / Codex / AGY ACP / Kiro ACP 线路。
            for raw_key, expected_key in ADMITTED:
                for actor in r.LEGACY_IDS:
                    with self.subTest(raw_key=raw_key, actor=actor):
                        route = self.cr._reply_route(actor, raw_key, expanded, False)
                        self.assertEqual((route.key, route.resolved), (expected_key, expected_key))
            # Lumi 默认 Codex 伪键在扩员房映射到已登记的 codex_cli 模型并放行；原两人房照旧。
            lumi_route = self.cr._reply_route(r.COMPANION, "Codex", expanded, False)
            self.assertEqual((lumi_route.key, lumi_route.resolved), ("Codex-5.6-Sol", "Codex-5.6-Sol"))
            self.assertEqual(self.cr._reply_route(r.COMPANION, "Codex", pair, True).resolved, "Codex-5.6-Sol", "原两人房照旧")
            # 新居民的房间覆盖与线路绑定按同一口径：放行已核验陪伴线路，拒绝隐藏旧 CLI。
            await self.set_model("A", GUEST, "Kiro ACP · Claude")
            self.assertEqual(resident_runtime.resident_route(await self.cr._room_roster("A"), GUEST), "Kiro ACP · Claude")
            await self.set_model("A", GUEST, "AGY · Gemini 4 Neon (High)")
            with self.assertRaises(resident_runtime.RouteError):
                resident_runtime.resident_route(await self.cr._room_roster("A"), GUEST)
            # 端到端：扩员房里已核验线路正常执行（含 Lumi 的 Codex 与旧别名解析），不合格的线路显式失败且不回退。
            await self.set_model("A", r.PRIMARY, "AGY ACP · 实验（Argon）")
            await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=r.PRIMARY)))
            self.assertEqual(self.frame(r.PRIMARY)["model"], "AGY ACP · Gemini Argon")
            await self.set_model("A", r.COMPANION, "Codex")
            await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=r.COMPANION)))
            self.assertEqual(self.frame(r.COMPANION)["model"], "Codex-5.6-Sol")
            events = await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(
                speaker=r.COMPANION, connor_model="AGY · Gemini 4 Neon (High)")))
        self.assertEqual([f["model"] for f in self.frames if f["actor"] == r.COMPANION], ["Codex-5.6-Sol"], "不合格线路一次都不调用")
        [failed] = [e for e in events if e.get("type") == "connor_failed"]
        self.assertIn("换一条可用线路", failed["content"])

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


class LifeWriteTests(GroupBase):
    """写入口：选房跳过扩员房；写事务里再核一次，生成期间有人加入也改投安全窗口，不丢消息。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.database.get_db() as db:
            await db.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) "
                             "VALUES('D1','单聊','connor_1v1',1,1)")
            # A 房最近活跃；C 房（乙已离开）其次；B 房（原两人都在）再次。
            for room, stamp in (("A", 500), ("C", 300), ("B", 200), ("D1", 100)):
                await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (stamp, room))
            await db.commit()
        self.enterContext(patch("routes.files.export_conversation", AsyncMock()))

    async def where(self, message_id):
        async with self.database.get_db() as db:
            room = await (await db.execute("SELECT room_id FROM chatroom_messages WHERE id=?", (message_id,))).fetchone()
            conv = await (await db.execute("SELECT conv_id FROM messages WHERE id=?", (message_id,))).fetchone()
        return room[0] if room else (f"private:{conv[0]}" if conv else None)

    async def landed(self, content):
        async with self.database.get_db() as db:
            rooms = await (await db.execute("SELECT room_id FROM chatroom_messages WHERE content=?", (content,))).fetchall()
            convs = await (await db.execute("SELECT conv_id FROM messages WHERE content=?", (content,))).fetchall()
        return [row[0] for row in rooms] + [f"private:{row[0]}" for row in convs]

    def join_once(self, room):
        """模拟生成期间有人加入：第一次被调用时让小满进房，之后照常返回。"""
        state = {"done": False}

        async def hook(*args):
            if not state["done"]:
                state["done"] = True
                await self.change(scenes.join, room, GUEST)
            return args[-1]
        return hook

    async def test_background_messages_and_notices_fall_back_instead_of_entering_expanded_rooms(self):
        import schedule
        mgr = schedule.schedule_mgr
        await mgr._save_to_chatroom("A", r.PRIMARY, "⏰ 提醒", "岚的提醒正文", "bg-aion", "[]", [])
        await mgr._save_to_chatroom("A", r.COMPANION, "", "乙的提醒正文", "bg-connor", "[]", [])
        await mgr._save_to_chatroom("B", r.PRIMARY, "", "原两人房照常", "bg-pair", "[]", [])
        await schedule._chatroom_sys_msg("A", "乙的指令提示", actor=r.COMPANION)
        await schedule._chatroom_sys_msg("A", "监督结果提示")
        self.assertEqual(await self.where("bg-aion"), "private:p")
        self.assertEqual(await self.landed("⏰ 提醒"), ["private:p"])
        self.assertEqual(await self.where("bg-connor"), "D1")
        self.assertEqual(await self.where("bg-pair"), "B")
        self.assertEqual(await self.landed("乙的指令提示"), ["D1"])
        self.assertEqual(await self.landed("监督结果提示"), ["private:p"])
        # 生成期间 B 房加了人：写事务里拦下，改投岚的私聊。
        with patch.object(schedule, "with_band_vibration_attachment", self.join_once("B")):
            await mgr._save_to_chatroom("B", r.PRIMARY, "", "生成期间有人加入", "bg-race", "[]", [])
        self.assertEqual(await self.where("bg-race"), "private:p")
        async with self.database.get_db() as db:
            await db.execute("DELETE FROM chatroom_rooms WHERE id='D1'")
            await db.commit()
        with self.assertRaises(r.IdentityError, msg="乙没有单聊可改投时显式失败"):
            await mgr._save_to_chatroom("A", r.COMPANION, "", "无处可投", "bg-none", "[]", [])
        self.assertIsNone(await self.where("bg-none"))

    async def test_location_alerts_choose_the_target_like_reminders(self):
        import context_builder
        import location
        import schedule
        spy = AsyncMock(wraps=schedule.schedule_mgr._checked_target)

        class Stop(Exception):
            pass

        with patch.object(schedule.manager, "get_aion_last_active", return_value="chatroom:A"), \
                patch.object(schedule.schedule_mgr, "_checked_target", spy), \
                patch.object(location, "_is_committed_status_current", return_value=True), \
                patch.object(location, "format_location_for_prompt", return_value=""), \
                patch.object(location, "load_worldbook", return_value={}), \
                patch.object(context_builder, "fetch_merged_timeline", AsyncMock(side_effect=Stop)):
            with self.assertRaises(Stop):
                await location._call_core_location("外出", {}, "测试", [], 1.0)
        # 选房走与日程提醒相同的核对（扩员房回私聊，见 test_reminders_and_camera_wakeups_fall_back_from_expanded_rooms）。
        spy.assert_awaited_once_with({"origin": r.PRIMARY})

    async def test_autonomous_deliveries_pick_safe_windows_and_recheck_inside_the_write(self):
        import autonomy
        from lounge_visit_status import create_chatroom_status
        self.assertEqual(await autonomy._latest_group_room_id(r.PRIMARY), "C")
        self.assertEqual(await autonomy._latest_group_room_id(*r.LEGACY_IDS), "B", "两人互聊只在两人都在的群聊")
        with patch.object(autonomy.manager, "get_aion_last_active", return_value="chatroom:A"), \
                patch.object(autonomy.manager, "get_connor_last_active", return_value="A"):
            await autonomy._save_private_message(r.PRIMARY, "岚主动醒来", auto_tts=False)
            await autonomy._save_private_message(r.COMPANION, "乙主动醒来", auto_tts=False)
            handle = await autonomy._create_autonomy_lounge_status(r.PRIMARY, "朋友甲")
            monitor = SimpleNamespace(image_result=SimpleNamespace(source="camera", status="ready"),
                                      snapshot_attachment={"type": "image", "url": "/screenshots/x.jpg"})
            await autonomy._save_autonomy_monitor_card(r.PRIMARY, monitor)
        self.assertEqual(await self.landed("岚主动醒来"), ["private:p"])
        self.assertEqual(await self.landed("乙主动醒来"), ["B"], "乙回最近一个本人在场、没有其他居民的房间")
        self.assertEqual(handle.channel, "private")
        self.assertNotIn("A", await self.landed("甲查看了监控"))
        async with self.database.get_db() as db:
            with self.assertRaises(r.IdentityError):
                await create_chatroom_status(db, "A", "甲", "朋友甲")
        # 生成期间 B 房加了人：落库的写事务里拦下，岚这条改回私聊。
        with patch.object(autonomy.manager, "get_aion_last_active", return_value="chatroom:B"), \
                patch.object(self.cr, "_with_link_previews", self.join_once("B")):
            await autonomy._save_private_message(r.PRIMARY, "生成期间有人加入", auto_tts=False)
        self.assertEqual(await self.landed("生成期间有人加入"), ["private:p"])
        with self.assertRaises(r.IdentityError):
            await self.cr._save_msg("B", "system", "牌局结算", life=True)
        self.assertEqual(await self.landed("牌局结算"), [])

    async def test_reports_menus_wishes_syncs_and_repairs_skip_expanded_rooms(self):
        import config
        import date_theater
        import kitchen_notices
        import repair_routes
        import tabletop_reports
        from billiards import reports
        from routes import wishes
        await self.say("A", "user", "A房最新的话")
        self.assertEqual(await reports.last_active_window(), {"type": "chatroom", "id": "A"}, "悬浮窗仍跟最后窗口")
        self.assertNotEqual(await reports.last_active_window(report=True), {"type": "chatroom", "id": "A"})
        self.assertNotEqual((await tabletop_reports.last_active_group())["id"], "A")
        # 存下的目标房后来扩员：战报改投主人最近的安全窗口。
        self.assertTrue(await reports.save_chat_card("card-1", "台球战报", [{"type": "billiards_result"}],
                                                     {"type": "chatroom", "id": "A"}))
        self.assertNotIn(await self.where("card-1"), (None, "A"))
        async with self.database.get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            event = await kitchen_notices.record_notice(
                db, menu_id="m1", proposal_id="p1", meal={"meal": "lunch", "name": "番茄炒蛋"}, action="confirm",
                origin={"scope": "chatroom", "parent_id": "A"})
            await db.commit()
        self.assertIn(event["data"]["room_id"], ("B", "C"), "厨房提示回落到最近没有其他居民的群聊")
        self.assertEqual(await wishes._get_or_create_group_room(), "B")
        async with self.database.get_db() as db:
            last = await date_theater.find_last_chat_target(db, private_label="私聊")
            group = await date_theater._latest_chatroom_target(db, room_type=scenes.GROUP, label="群聊")
        self.assertNotEqual(last.get("id"), "A")
        self.assertNotEqual(group["id"], "A")
        con = sqlite3.connect(":memory:")
        try:
            con.execute("ATTACH DATABASE ? AS home", (str(config.DB_PATH),))
            rooms = con.execute(f"SELECT r.id FROM home.chatroom_rooms r WHERE r.type='group' AND "
                                f"{repair_routes._home_life_sql(con)} ORDER BY r.id").fetchall()
        finally:
            con.close()
        self.assertEqual(rooms, [("B",)], "维修成果只进原两人都在、没有其他居民的群聊")
        # 选房之后房间才扩员：愿望重选（必要时新建群聊），内容不进扩员房。
        with patch.object(self.cr, "_with_link_previews", self.join_once("B")):
            result = await wishes.api_announce_wish(await self._wish(), wishes.WishAnnounce(target="group"))
        self.assertNotIn(result["room_id"], ("A", "B"))
        self.assertEqual(await self.landed(result["message"]["content"]), [result["room_id"]])

    async def _wish(self):
        from wish_pool import create_wish
        wish = await create_wish(author="user", content="想去看海")
        return wish["id"]
