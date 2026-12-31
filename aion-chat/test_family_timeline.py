"""家庭动态统一数据源、三方视角隔离、闲时唤醒注入与旧动作清理回归测试。"""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import album
import autonomy
import autonomy_state
import config
import database
import family_timeline
import recent_thoughts
import rooms
import wish_pool


class FamilyTimelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await database.init_db()
        async with database.get_db() as db:
            await rooms.ensure_rooms_schema(db)
            await recent_thoughts.ensure_recent_thoughts_table(db)
            await db.execute("DELETE FROM moments")
            await db.execute("DELETE FROM gifts")
            await db.execute("DELETE FROM idle_events")
            await db.execute("DELETE FROM room_notes")
            await db.execute("DELETE FROM room_note_access")
            await db.execute("DELETE FROM recent_thoughts")
            await db.execute("DELETE FROM wishes")
            await db.commit()

    async def test_user_timeline_keeps_full_text_and_all_recent_thought_statuses(self):
        long_moment = "窗外下了一整晚的雨，" + ("滴答声落在阳台栏杆上，让人想泡一杯热茶慢慢坐着。" * 15)
        self.assertGreater(len(long_moment), 240)
        now = time.time()

        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO moments (id, author, content, attachments, created_at) VALUES (?,?,?,?,?)",
                ("m_long", "aion", long_moment, "[]", now - 30),
            )
            await db.commit()

        # 写入多个不同状态的近期想法（包括 done / faded / archived / promoted 到 private_note），均按创建时间保留
        t_active = await recent_thoughts.save_recent_thought("aion", "活跃念头：周末想去听一次雨声。", source_action="web_roam")
        t_done = await recent_thoughts.save_recent_thought("connor", "已完成念头：给书架换了一排暖光灯。", source_action="study_visit")
        t_archived = await recent_thoughts.save_recent_thought("aion", "已归档念头：记住楼下桂花树开花的日期。", source_action="album_browse")
        t_promoted = await recent_thoughts.save_recent_thought("connor", "已转私人页念头：写给以后自己的小注脚。", source_action="room_visit")
        t_deleted = await recent_thoughts.save_recent_thought("aion", "已物理删除念头：不该再出现在时间线里。", source_action="web_roam")

        async with database.get_db() as db:
            await db.execute("UPDATE recent_thoughts SET status='done' WHERE id=?", (t_done["id"],))
            await db.execute("UPDATE recent_thoughts SET status='archived' WHERE id=?", (t_archived["id"],))
            await db.execute(
                "UPDATE recent_thoughts SET status='promoted', promoted_target='private_note' WHERE id=?",
                (t_promoted["id"],),
            )
            await db.execute("DELETE FROM recent_thoughts WHERE id=?", (t_deleted["id"],))
            await db.commit()

        user_tl = await family_timeline.list_family_timeline(viewer="user", hours=24)
        by_source = {item["source_id"]: item for item in user_tl["items"]}

        # 不再 180 字硬截断
        self.assertEqual(by_source["m_long"]["detail"], long_moment)

        # 近期想法全部状态在知视角按创建时间保留，物理删除不出现
        thought_ids = {item["source_id"] for item in user_tl["items"] if item["kind"] == "recent_thought"}
        self.assertEqual(thought_ids, {t_active["id"], t_done["id"], t_archived["id"], t_promoted["id"]})
        self.assertNotIn(t_deleted["id"], thought_ids)
        self.assertEqual(by_source[t_archived["id"]]["detail"], "已归档念头：记住楼下桂花树开花的日期。")

        # 岚与 Lumi 视角不出现任何近期想法
        for resident in ("aion", "connor"):
            res_tl = await family_timeline.list_family_timeline(viewer=resident, hours=24)
            res_thoughts = [item for item in res_tl["items"] if item["kind"] == "recent_thought"]
            self.assertEqual(res_thoughts, [], f"{resident} timeline must not contain recent_thoughts")
            self.assertNotIn("活跃念头", str(res_tl))
            self.assertNotIn("已完成念头", str(res_tl))

    async def test_diary_title_visibility_and_room_deep_links_across_viewers(self):
        only_user = await rooms.create_room_note(
            "aion", status="diary", title="只给知看的晚风日记", content="ONLY_USER_BODY", readers=["user"],
        )
        shared_with_lumi = await rooms.create_room_note(
            "aion", status="diary", title="给知和Lumi一起看的夏夜", content="SHARED_BODY", readers=["user", "connor"],
        )
        private_note = await rooms.create_room_note(
            "aion", status="private", title="私人页秘密标题", content="PRIVATE_BODY",
        )
        locked_note = await rooms.create_room_note(
            "aion", status="locked", title="暗号页秘密标题", content="LOCKED_BODY",
            passphrase="月光", passphrase_hint="夜色", readers=["user", "connor"],
        )

        user_tl = await family_timeline.list_family_timeline(viewer="user", hours=24)
        user_diaries = {item["source_id"]: item for item in user_tl["items"] if item["kind"] == "diary"}
        self.assertEqual(set(user_diaries.keys()), {only_user["id"], shared_with_lumi["id"]})
        self.assertIn("只给知看的晚风日记", user_diaries[only_user["id"]]["title"])
        self.assertEqual(user_diaries[only_user["id"]]["detail"], "")
        self.assertIn(f"/rooms?room=aion&note={only_user['id']}", user_diaries[only_user["id"]]["link"]["href"])

        lumi_tl = await family_timeline.list_family_timeline(viewer="connor", hours=24)
        lumi_diaries = {item["source_id"]: item for item in lumi_tl["items"] if item["kind"] == "diary"}
        # Lumi 未获权读的日记整条不出现；获权的展示标题
        self.assertEqual(set(lumi_diaries.keys()), {shared_with_lumi["id"]})
        self.assertIn("给知和Lumi一起看的夏夜", lumi_diaries[shared_with_lumi["id"]]["title"])
        self.assertNotIn("只给知看的晚风日记", str(lumi_tl))
        self.assertNotIn(only_user["id"], str(lumi_tl))

        # 任何视角绝不泄露日记正文、私人页、暗号页
        for payload in (str(user_tl), str(lumi_tl)):
            for secret in ("ONLY_USER_BODY", "SHARED_BODY", "私人页秘密标题", "PRIVATE_BODY", "暗号页秘密标题", "LOCKED_BODY"):
                self.assertNotIn(secret, payload)
            self.assertNotIn(private_note["id"], payload)
            self.assertNotIn(locked_note["id"], payload)

    async def test_cross_resident_separates_activity_facts_from_private_details(self):
        now = time.time()
        names = {"user": "知", "assistant": "岚", "aion": "岚", "connor": "Lumi", "system": "系统"}

        async with database.get_db() as db:
            # 公开朋友圈
            await db.execute(
                "INSERT INTO moments (id, author, content, attachments, created_at) VALUES (?,?,?,?,?)",
                ("m_pub", "aion", "院子里的晚霞很温柔。", "[]", now - 200),
            )
            # 岚给知送的礼物
            await db.execute(
                "INSERT INTO gifts (id, image_path, message, created_at, sender) VALUES (?,?,?,?,?)",
                ("g_lan", "/uploads/gift_lan.jpg", "LAN_GIFT_SECRET_NOTE", now - 190, "aion"),
            )
            # 私密许愿 & 共享许愿
            await db.execute(
                "INSERT INTO wishes (id, author, content, status, visibility, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                ("w_priv", "user", "PRIVATE_WISH_SECRET", "active", "private", now - 500, now - 500),
            )
            await db.execute(
                "INSERT INTO wishes (id, author, content, status, visibility, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                ("w_pub", "user", "SHARED_WISH_CONTENT", "active", "shared", now - 500, now - 500),
            )
            # 各类自主活动
            events = [
                # 1. 给知发私聊
                ("e_pm", "aion", "wake_summary", "岚发了一条私聊", "PRIVATE_CHAT_BODY_SECRET", "", "", "", "",
                 json.dumps({"session_id": "s1", "selected_action": "private_chat", "outcome": "finished", "deliveries": ["private"]}), now - 180),
                # 2. 阅读《河》（内部事件含 chapter_id + 公开收尾）
                ("e_river_int", "aion", "river_browse", "岚重读了《河》的《初遇之夜》", "RIVER_REFLECTION_SECRET",
                 "river_chapter", "chap_river_42", "", "", json.dumps({"autonomy_wake_internal": True}), now - 171),
                ("e_river_sum", "aion", "wake_summary", "岚翻看了《河》的《初遇之夜》", "RIVER_REFLECTION_SECRET",
                 "", "", "", "", json.dumps({"session_id": "s2", "selected_action": "river_browse", "outcome": "finished"}), now - 170),
                # 3. 阅读《记忆星云》（Lumi 的书）
                ("e_neb_int", "connor", "nebula_browse", "Lumi重读了《记忆星云》的《冬夜星图》", "NEBULA_REFLECTION_SECRET",
                 "nebula_chapter", "chap_neb_9", "", "", json.dumps({"autonomy_wake_internal": True}), now - 166),
                ("e_neb_sum", "connor", "wake_summary", "Lumi翻看了《记忆星云》的《冬夜星图》", "NEBULA_REFLECTION_SECRET",
                 "", "", "", "", json.dumps({"session_id": "s2b", "selected_action": "nebula_browse", "outcome": "finished"}), now - 165),
                # 4. 翻阅旧日记 / 回房间
                ("e_diary_b", "aion", "wake_summary", "岚翻看了旧日记", "OLD_DIARY_SECRET",
                 "", "", "", "", json.dumps({"session_id": "s3", "selected_action": "diary_browse", "outcome": "finished"}), now - 160),
                ("e_room_v", "aion", "wake_summary", "岚回自己房间待了一会儿", "ROOM_PRIVATE_SECRET",
                 "", "", "", "", json.dumps({"session_id": "s4", "selected_action": "room_visit", "outcome": "finished"}), now - 155),
                # 5. 浏览相册后给知发消息
                ("e_album_pm", "aion", "wake_summary", "岚翻看了 2 张家庭照片", "ALBUM_PM_SECRET",
                 "", "", "", "", json.dumps({
                     "session_id": "s5", "selected_action": "album_browse", "outcome": "finished",
                     "deliveries": ["private"], "album_reflection": "ALBUM_REFL_SECRET",
                     "album_photos": [{"id": "p_unshared", "url": "/uploads/album/secret.jpg"}],
                 }), now - 150),
                # 6. 公开活动混入后续私聊摘要
                ("e_web_pm", "aion", "wake_summary", "岚去网上冲浪了", "冲浪摘要；私聊里对知说了悄悄话SECRET",
                 "", "", "", "", json.dumps({
                     "session_id": "s6", "selected_action": "web_roam", "outcome": "finished",
                     "followup_chat": "private_chat", "deliveries": ["private"],
                 }), now - 145),
                # 7. 纯公开活动（无私聊后续）
                ("e_web_pub", "aion", "wake_summary", "岚去网上冲浪了", "看到一篇讲手工陶器的文章。",
                 "", "", "", "", json.dumps({
                     "session_id": "s7", "selected_action": "web_roam", "outcome": "finished", "deliveries": [],
                 }), now - 140),
                # 8. 私密许愿（内部事件带 wish_id + 收尾）
                ("e_wpriv_int", "aion", "wish_pool", "岚查看了许愿池", "",
                 "", "", "", "", json.dumps({"autonomy_wake_internal": True, "wish_id": "w_priv"}), now - 136),
                ("e_wpriv_sum", "aion", "wake_summary", "岚查看了许愿池", "PRIVATE_WISH_REPLY_SECRET",
                 "", "", "", "", json.dumps({"session_id": "s8", "selected_action": "wish_pool", "outcome": "finished", "deliveries": ["private"]}), now - 135),
                # 9. 历史 home_dynamics 记录仍保留展示
                ("e_old_hd", "aion", "home_dynamics", "岚查看了近期家庭动态", "看看家里有没有新鲜事",
                 "", "", "", "", json.dumps({}), now - 130),
            ]
            await db.executemany(
                "INSERT INTO idle_events (id, actor, action, title, detail, target_type, target_id, result_type, result_id, metadata, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                events,
            )
            await db.commit()

        fake_compressions = [
            {
                "timestamp": now - 125, "kind": "memory_compression", "actor": "岚", "author": "aion",
                "title": "岚整理了 2026-12-30 的记忆",
                "detail": "LAN_MEMORY_REFLECTION_SECRET\n\n整理了 10 条记忆。",
                "reflection": "LAN_MEMORY_REFLECTION_SECRET",
                "source_id": "comp_lan", "attachments": [],
            },
        ]

        with patch.object(family_timeline, "_timeline_names", return_value=names), \
             patch.object(family_timeline, "list_compression_events", new=AsyncMock(return_value=fake_compressions)):
            user_tl = await family_timeline.list_family_timeline(viewer="user", hours=24)
            lumi_tl = await family_timeline.list_family_timeline(viewer="connor", hours=24)
            lan_tl = await family_timeline.list_family_timeline(viewer="aion", hours=24)

        user_map = {item["source_id"]: item for item in user_tl["items"]}
        lumi_map = {item["source_id"]: item for item in lumi_tl["items"]}
        lan_map = {item["source_id"]: item for item in lan_tl["items"]}

        # 知视角：《河》与《记忆星云》分别带精确章节跳转链接，且历史 home_dynamics 保留
        self.assertIn("/river?chapter=chap_river_42", user_map["e_river_sum"]["link"]["href"])
        self.assertIn("/memory-nebula?chapter=chap_neb_9", user_map["e_neb_sum"]["link"]["href"])
        self.assertIn("e_old_hd", user_map)

        # Lumi 视角看岚：保留活动事实，绝不暴露任何私密内容与章节名/感想/寄语/私聊摘要
        self.assertEqual(lumi_map["m_pub"]["detail"], "院子里的晚霞很温柔。")
        self.assertEqual(lumi_map["e_pm"]["title"], "岚给知发了一条私聊")
        self.assertEqual(lumi_map["e_pm"]["detail"], "")
        self.assertEqual(lumi_map["e_river_sum"]["title"], "岚阅读了《河》")
        self.assertEqual(lumi_map["e_river_sum"]["detail"], "")
        self.assertNotIn("link", lumi_map["e_river_sum"])
        self.assertEqual(lumi_map["comp_lan"]["title"], "岚进行了记忆整理")
        self.assertEqual(lumi_map["comp_lan"]["detail"], "")
        self.assertEqual(lumi_map["comp_lan"]["reflection"], "")
        self.assertEqual(lumi_map["g_lan"]["title"], "岚给知送了一份礼物")
        self.assertEqual(lumi_map["g_lan"]["detail"], "")
        self.assertEqual(lumi_map["g_lan"]["attachments"], [])
        self.assertEqual(lumi_map["e_diary_b"]["title"], "岚翻阅了旧日记")
        self.assertEqual(lumi_map["e_diary_b"]["detail"], "")
        self.assertEqual(lumi_map["e_room_v"]["title"], "岚回到了自己的房间")
        self.assertEqual(lumi_map["e_room_v"]["detail"], "")
        self.assertEqual(lumi_map["e_album_pm"]["title"], "岚浏览了相册，并给知发了消息")
        self.assertEqual(lumi_map["e_album_pm"]["detail"], "")
        self.assertEqual(lumi_map["e_album_pm"]["attachments"], [])
        # 公开活动混入私聊摘要 -> 退回基本行动说明，不泄私聊
        self.assertEqual(lumi_map["e_web_pm"]["detail"], "")
        self.assertIn("网上冲浪", lumi_map["e_web_pm"]["title"])
        # 纯公开活动保留正文
        self.assertEqual(lumi_map["e_web_pub"]["detail"], "看到一篇讲手工陶器的文章。")
        # 私密许愿不向 Lumi 展示
        self.assertNotIn("e_wpriv_sum", lumi_map)

        lumi_blob = str(lumi_tl)
        for secret in (
            "LAN_GIFT_SECRET_NOTE", "PRIVATE_CHAT_BODY_SECRET", "初遇之夜", "RIVER_REFLECTION_SECRET",
            "OLD_DIARY_SECRET", "ROOM_PRIVATE_SECRET", "ALBUM_PM_SECRET", "ALBUM_REFL_SECRET",
            "secret.jpg", "私聊里对知说了悄悄话SECRET", "PRIVATE_WISH_REPLY_SECRET", "LAN_MEMORY_REFLECTION_SECRET",
        ):
            self.assertNotIn(secret, lumi_blob)

        # 反向同样成立：岚看 Lumi 的《记忆星云》只见“Lumi阅读了《记忆星云》”，不露章节名与感想
        self.assertEqual(lan_map["e_neb_sum"]["title"], "Lumi阅读了《记忆星云》")
        self.assertEqual(lan_map["e_neb_sum"]["detail"], "")
        self.assertNotIn("冬夜星图", str(lan_tl))
        self.assertNotIn("NEBULA_REFLECTION_SECRET", str(lan_tl))

    async def test_idle_wake_injects_24h_family_timeline_alongside_today_receipts_and_drops_old_action(self):
        self.assertNotIn("home_dynamics", autonomy.ACTION_DEFS)
        self.assertNotIn("home_dynamics", autonomy_state.ACTION_IDS)

        now = time.time()
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO moments (id, author, content, attachments, created_at) VALUES (?,?,?,?,?)",
                ("m_wake", "aion", "刚才煮了一壶桂花乌龙。", "[]", now - 600),
            )
            await db.commit()
        await recent_thoughts.save_recent_thought("aion", "岚独享想法SECRET", source_action="web_roam")

        captured = []

        async def fake_ask(_actor, instruction, **_kwargs):
            captured.append(instruction)
            return {"action": "rest", "reason": "先休息一下", "message": ""}

        with patch.object(autonomy, "get_actor_config", new=AsyncMock(return_value={
            "enabled": True,
            "actions": {"rest": True, "web_roam": False},
        })), \
             patch.object(autonomy, "recent_niche_index", new=AsyncMock(return_value=[])), \
             patch.object(autonomy, "today_wake_context", new=AsyncMock(return_value="\n\n[你今天已做过的闲时行动]\n- 09:00 休息：自己选了休息")), \
             patch.object(autonomy, "_ask_actor_json", new=fake_ask):
            selected = await autonomy._select_action("connor", idle_minutes=45)

        self.assertEqual(selected["action"], "rest")
        self.assertEqual(len(captured), 1)
        prompt = captured[0]
        self.assertIn("[你今天已做过的闲时行动]", prompt)
        self.assertIn("[最近 24 小时的家庭动态]", prompt)
        self.assertIn("刚才煮了一壶桂花乌龙。", prompt)
        self.assertNotIn("岚独享想法SECRET", prompt)
        self.assertNotIn("- home_dynamics:", prompt)


if __name__ == "__main__":
    unittest.main()
