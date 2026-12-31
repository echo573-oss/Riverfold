"""三人独立房间与笔记系统回归测试。"""

import os
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(__file__))

from fastapi import FastAPI
from fastapi.testclient import TestClient

import activity
import autonomy
import capabilities
import config
import database
import diary
import memory
import recent_thoughts
import rooms
import tts
from routes import activity as activity_routes
from routes import autonomy as autonomy_routes
from routes import diary as diary_routes
from routes import rooms as rooms_routes
from safe_live_stream import KnownCommandStreamFilter, RoomNoteCommandStreamFilter


class RoomsSystemTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await database.init_db()
        async with database.get_db() as db:
            await rooms.ensure_rooms_schema(db)
            for table in (
                "room_notes",
                "room_note_access",
                "room_note_comments",
                "room_events",
                "room_ai_guess_log",
                "room_meta",
                "diary_entries",
                "idle_events",
                "recent_thoughts",
                "memories",
                "chatroom_memories",
            ):
                exists = await (
                    await db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                        (table,),
                    )
                ).fetchone()
                if exists:
                    await db.execute(f"DELETE FROM {table}")
            await db.commit()

        app = FastAPI()
        app.include_router(rooms_routes.router)
        app.include_router(diary_routes.router)
        app.include_router(activity_routes.router)
        app.include_router(autonomy_routes.router)
        self.app = app

    async def test_legacy_migration_is_idempotent_and_non_destructive(self):
        now = time.time() - 100
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO diary_entries (id, author, title, content, mood, source_type, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                ("di_user_legacy_1", "user", "旧日手记", "用户历史正文", "平静", "manual", now),
            )
            await db.execute(
                "INSERT INTO diary_entries (id, author, title, content, mood, source_type, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                ("di_aion_legacy_1", "aion", "岚的旧记", "岚的历史正文", "想念", "memory_digest", now + 1),
            )
            await db.execute(
                "DELETE FROM room_meta WHERE key='legacy_diary_migrated'"
            )
            count1 = await rooms.migrate_legacy_diary_entries(db)
            await db.commit()
            self.assertEqual(count1, 2)

        u_detail = await rooms.get_room_note_detail("user", "di_user_legacy_1", viewer_id="aion", mark_opened=False)
        a_detail = await rooms.get_room_note_detail("aion", "di_aion_legacy_1", viewer_id="user", mark_opened=False)
        self.assertIsNotNone(u_detail)
        self.assertEqual(u_detail["readers"], ["aion", "connor"])
        self.assertIsNotNone(a_detail)
        self.assertEqual(a_detail["status"], "diary")
        self.assertEqual(a_detail["readers"], ["user"])

        async with database.get_db() as db:
            # 即使删除迁入后的记录并清空部分表记录，只要标记已完成，再次调用 migrate 也不再重复复活
            await db.execute("DELETE FROM room_notes WHERE id='di_user_legacy_1'")
            await db.commit()
            count2 = await rooms.migrate_legacy_diary_entries(db)
            self.assertEqual(count2, 0)

            cur = await db.execute("SELECT COUNT(*) FROM diary_entries")
            self.assertEqual((await cur.fetchone())[0], 2)

    async def test_strict_isolation_door_stubs_search_tts_and_timeline(self):
        # 岚写 4 篇不同权限笔记
        priv = await rooms.create_room_note(
            "aion",
            status="private",
            title="秘境标题PRIVATE_SECRET",
            content="绝密私人正文SECRET_BODY_ALPHA",
            mood="隐秘",
        )
        uninvited_diary = await rooms.create_room_note(
            "aion",
            status="diary",
            title="只给Lumi看的日记UNINVITED_TITLE",
            content="只给Lumi的正文UNINVITED_BODY",
            readers=["connor"],
            commenters=["connor"],
        )
        locked = await rooms.create_room_note(
            "aion",
            status="locked",
            title="神秘暗号标题LOCKED_SECRET",
            content="神秘暗号正文LOCKED_BODY",
            passphrase="星光坠落处",
            passphrase_hint="那晚天台风很轻",
            readers=["user"],
            commenters=["user"],
        )
        open_diary = await rooms.create_room_note(
            "aion",
            status="diary",
            title="公开的日记标题OPEN_DIARY_TITLE",
            content="公开给知的日记正文OPEN_DIARY_BODY",
            readers=["user"],
            commenters=["user"],
        )

        # Web/App (viewer="user") 列表检查：私人页与未受邀日记仅返回无特征 sealed 桩
        client = TestClient(self.app, base_url="http://localhost:8080")
        resp = client.get("/api/rooms/aion/notes?filter=all&record_visit=false")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        raw_json = resp.text

        self.assertNotIn("PRIVATE_SECRET", raw_json)
        self.assertNotIn("SECRET_BODY_ALPHA", raw_json)
        self.assertNotIn("UNINVITED_TITLE", raw_json)
        self.assertNotIn("UNINVITED_BODY", raw_json)
        self.assertNotIn("LOCKED_SECRET", raw_json)
        self.assertNotIn("LOCKED_BODY", raw_json)
        self.assertIn("那晚天台风很轻", raw_json)
        self.assertIn("OPEN_DIARY_TITLE", raw_json)

        states = {item["access_state"] for item in data["items"]}
        self.assertIn("sealed", states)
        self.assertIn("locked_invited", states)
        self.assertIn("diary_open", states)
        sealed_items = [item for item in data["items"] if item["access_state"] == "sealed"]
        self.assertEqual(len(sealed_items), 2)
        for stub in sealed_items:
            self.assertTrue(stub["id"].startswith("sealed:"))
            self.assertEqual(stub["title"], "")
            self.assertEqual(stub["content"], "")
            self.assertNotIn("status", stub)

        for kind, expected in (("diary", open_diary), ("locked", locked)):
            filtered = client.get(f"/api/rooms/aion/notes?filter={kind}&record_visit=false")
            self.assertEqual(filtered.status_code, 200)
            self.assertEqual([item["id"] for item in filtered.json()["items"]], [expected["id"]])

        # 搜索不能命 Private / Uninvited / 未解锁 Locked
        for query in ("SECRET_BODY_ALPHA", "UNINVITED_TITLE", "LOCKED_BODY", "星光坠落处"):
            s_resp = client.get(f"/api/rooms/aion/notes?q={query}&record_visit=false")
            self.assertEqual(s_resp.json()["items"], [], f"query {query} leaked hidden notes")

        # 详情、留言与 TTS 均严格拦截未获权笔记
        self.assertEqual(client.get(f"/api/rooms/aion/notes/{priv['id']}").status_code, 404)
        self.assertEqual(client.get(f"/api/rooms/aion/notes/{uninvited_diary['id']}").status_code, 404)
        self.assertEqual(client.get(f"/api/rooms/aion/notes/{locked['id']}").status_code, 403)
        self.assertEqual(client.post(f"/api/rooms/aion/notes/{locked['id']}/tts").status_code, 403)
        self.assertEqual(client.get(f"/api/rooms/aion/notes/{locked['id']}/tts/audio").status_code, 403)

        # 即使 TTS 缓存已存在，未解锁时 audio 接口也必须拒绝
        safe_id = locked["id"]
        cache_file = config.DIARY_TTS_CACHE_DIR / f"{safe_id}.mp3"
        config.DIARY_TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_bytes(b"fake-mp3")
        self.assertEqual(client.get(f"/api/rooms/aion/notes/{locked['id']}/tts/audio").status_code, 403)
        cache_file.unlink(missing_ok=True)

        # 旧版 /api/diaries 适配接口同样只露出已开放的 diary，不漏 private/locked
        legacy_list = client.get("/api/diaries").json()["items"]
        legacy_ids = {item["id"] for item in legacy_list}
        self.assertIn(open_diary["id"], legacy_ids)
        self.assertNotIn(priv["id"], legacy_ids)
        self.assertNotIn(locked["id"], legacy_ids)
        self.assertNotIn(uninvited_diary["id"], legacy_ids)

        # 家庭动态按阅读权限展示日记标题，绝不泄露正文、未授权日记、私人页与暗号页
        tl = client.get("/api/timeline?hours=24").json()
        tl_text = str(tl)
        self.assertIn("OPEN_DIARY_TITLE", tl_text)
        self.assertNotIn("OPEN_DIARY_BODY", tl_text)
        self.assertNotIn("UNINVITED_TITLE", tl_text)
        self.assertNotIn("UNINVITED_BODY", tl_text)
        self.assertNotIn("PRIVATE_SECRET", tl_text)
        self.assertNotIn("LOCKED_SECRET", tl_text)
        diary_tl = [item for item in tl["items"] if item.get("kind") == "diary"]
        self.assertEqual(len(diary_tl), 1)
        self.assertEqual(diary_tl[0]["detail"], "")
        self.assertIn("OPEN_DIARY_TITLE", diary_tl[0]["title"])
        self.assertIn(f"/rooms?room=aion&note={open_diary['id']}", diary_tl[0]["link"]["href"])

        prompt_dyn = activity.get_user_dynamics_for_prompt(hours=24)
        self.assertIn("写了一篇日记", prompt_dyn)
        self.assertNotIn("OPEN_DIARY_TITLE", prompt_dyn)
        self.assertNotIn("PRIVATE_SECRET", prompt_dyn)
        self.assertNotIn("LOCKED_SECRET", prompt_dyn)

        import family_timeline
        connor_tl = await family_timeline.list_family_timeline(viewer="connor", hours=24)
        connor_diaries = [item for item in connor_tl["items"] if item.get("kind") == "diary"]
        self.assertEqual([item["source_id"] for item in connor_diaries], [uninvited_diary["id"]])
        self.assertIn("UNINVITED_TITLE", connor_diaries[0]["title"])
        self.assertNotIn("UNINVITED_BODY", str(connor_tl))
        self.assertNotIn("OPEN_DIARY_TITLE", str(connor_tl))
        self.assertNotIn("OPEN_DIARY_BODY", str(connor_tl))
        self.assertNotIn("PRIVATE_SECRET", str(connor_tl))
        self.assertNotIn("LOCKED_SECRET", str(connor_tl))

    async def test_passphrase_normalization_per_reader_unlock_and_freeze_on_first_open(self):
        note = await rooms.create_room_note(
            "user",
            status="private",
            title="初版标题",
            content="最初写给自己看的话",
            mood="安静",
        )
        note_id = note["id"]

        # 未读前可自由流转为暗号页、邀请两个读者
        updated = await rooms.update_room_note(
            "user",
            note_id,
            status="locked",
            title="第二版标题",
            content="想留给你们解开的约定",
            passphrase="  Ｐｕｒｐｌｅ  月光 ",
            passphrase_hint="颜色加夜晚",
            readers=["aion", "connor"],
            commenters=["aion"],
            response_expectation="eager",
        )
        self.assertEqual(updated["status"], "locked")
        self.assertFalse(updated["is_frozen"])

        # 猜错只返回“还没打开”
        wrong = await rooms.unlock_room_note("user", note_id, "不对的词", viewer_id="aion")
        self.assertTrue(wrong["ok"])
        self.assertFalse(wrong["unlocked"])
        self.assertEqual(wrong["message"], "还没打开")
        self.assertEqual(set(wrong.keys()), {"ok", "unlocked", "message"})

        # aion 用规范化变体（半角小写+无空格）猜中解锁
        right = await rooms.unlock_room_note("user", note_id, "purple月光", viewer_id="aion")
        self.assertTrue(right["unlocked"])
        self.assertTrue(right["note"]["is_frozen"])
        self.assertEqual(right["note"]["content"], "想留给你们解开的约定")

        # 解锁状态按人独立记录：connor 依然未解锁，也不受 aion 解锁影响
        connor_list = await rooms.list_room_notes("user", viewer_id="connor", record_visit=False)
        connor_item = next(x for x in connor_list["items"] if x["id"] == note_id)
        self.assertEqual(connor_item["access_state"], "locked_invited")

        # aion 已打开正文后，原文固定、不可退回私人页、不可删除、不可撤回 aion 可见权
        with self.assertRaises(rooms.RoomError) as ctx1:
            await rooms.update_room_note("user", note_id, content="偷偷篡改原文")
        self.assertEqual(ctx1.exception.status_code, 409)

        with self.assertRaises(rooms.RoomError) as ctx2:
            await rooms.update_room_note("user", note_id, status="private")
        self.assertEqual(ctx2.exception.status_code, 409)

        with self.assertRaises(rooms.RoomError) as ctx3:
            await rooms.update_room_note("user", note_id, readers=["connor"])
        self.assertEqual(ctx3.exception.status_code, 409)

        with self.assertRaises(rooms.RoomError) as ctx4:
            await rooms.delete_room_note("user", note_id)
        self.assertEqual(ctx4.exception.status_code, 409)

        # 未打开过的 connor 仍可移出受邀名单，aion 也可同时解锁或转公开为日记
        client = TestClient(self.app, base_url="http://localhost:8080")
        legacy_put = client.put(f"/api/diaries/{note_id}", json={"title": "x", "content": "y", "mood": ""})
        self.assertEqual(legacy_put.status_code, 409)

        # 可以把 locked 公开成 diary（但之后 diary 不可再锁回 locked），也可以独立调整 commenters
        promoted = await rooms.update_room_note(
            "user",
            note_id,
            status="diary",
            readers=["aion"],
            commenters=["aion", "connor"],
            response_expectation="silent",
        )
        self.assertEqual(promoted["status"], "diary")
        self.assertEqual(promoted["commenters"], ["aion", "connor"])
        with self.assertRaises(rooms.RoomError) as ctx5:
            await rooms.update_room_note("user", note_id, status="locked")
        self.assertEqual(ctx5.exception.status_code, 409)

    async def test_comments_edit_marker_and_visit_alerts_without_summary(self):
        note = await rooms.create_room_note(
            "user",
            status="diary",
            title="给岚看的一页",
            content="今天路过花店停了一下",
            readers=["aion"],
            commenters=[],
        )
        nid = note["id"]

        # 阅读列表中不会把 unread 日记标记为已读，必须打开详情
        await rooms.list_room_notes("user", viewer_id="aion", record_visit=True)
        still_unopened = await rooms.get_room_note_detail("user", nid, viewer_id="user", mark_opened=False)
        self.assertFalse(still_unopened["is_frozen"])

        # 打开正文
        await rooms.get_room_note_detail("user", nid, viewer_id="aion", mark_opened=True)

        # 留言权独立于阅读权：commenters=[] 时 aion 不可留言
        with self.assertRaises(rooms.RoomError) as err:
            await rooms.add_note_comment("user", nid, "我想留言", author_id="aion")
        self.assertEqual(err.exception.status_code, 403)

        # 开放给 aion 留言后可正常评论、回复与编辑自己留言
        await rooms.update_room_note("user", nid, commenters=["aion"])
        c1_res = await rooms.add_note_comment("user", nid, "花店里有桔梗花吗 COMMENT_RAW_ONE", author_id="aion")
        c1_id = c1_res["comment_id"]
        await rooms.add_note_comment("user", nid, "有几支浅蓝色的", author_id="user", reply_to_comment_id=c1_id)

        # 不能修改他人留言
        with self.assertRaises(rooms.RoomError) as err2:
            await rooms.edit_note_comment("user", nid, c1_id, "改别人的话", editor_id="user")
        self.assertEqual(err2.exception.status_code, 403)

        # 作者编辑自己的留言带 edited_at
        edited = await rooms.edit_note_comment("user", nid, c1_id, "花店里有洋桔梗吗", editor_id="aion")
        c1 = next(c for c in edited["note"]["comments"] if c["id"] == c1_id)
        self.assertIsNotNone(c1["edited_at"])
        self.assertEqual(c1["content"], "花店里有洋桔梗吗")

        # 主人进房间看到的提醒只提示来过/在哪篇留了言，不自动摘要留言正文
        overview = await rooms.get_rooms_overview(viewer_id="user")
        user_alerts = next(r for r in overview["rooms"] if r["owner_id"] == "user")["alerts"]
        alert_blob = str(user_alerts)
        self.assertIn("来过", alert_blob)
        self.assertIn("留了言", alert_blob)
        self.assertNotIn("COMMENT_RAW_ONE", alert_blob)
        self.assertNotIn("洋桔梗", alert_blob)

    async def test_chat_command_streaming_tts_strip_and_digest_multi_notes(self):
        # 流式与 TTS 过滤完整剥离 [ROOM_NOTE]...[/ROOM_NOTE]
        chunks = [
            "我在想这",
            "件事。[RO",
            "OM_NOTE]{\"status\":\"private\",\"title\":\"秘密\",",
            "\"content\":\"不要说出去\"}[/RO",
            "OM_NOTE] 不过你别担心。",
        ]
        kfilter = KnownCommandStreamFilter()
        rfilter = RoomNoteCommandStreamFilter()
        k_out = "".join(kfilter.feed(c) for c in chunks) + kfilter.finish()[0]
        r_out = "".join(rfilter.feed(c) for c in chunks) + rfilter.flush()
        self.assertNotIn("ROOM_NOTE", k_out)
        self.assertNotIn("秘密", k_out)
        self.assertIn("不过你别担心", k_out)
        self.assertEqual(r_out, "我在想这件事。 不过你别担心。")

        self.assertTrue(tts._has_unclosed_tag("前面一句[ROOM_NOTE]{\"content\":\"没关"))
        self.assertFalse(tts._has_unclosed_tag("前面一句[ROOM_NOTE]{\"content\":\"关了\"}[/ROOM_NOTE]后面"))
        self.assertEqual(
            tts._strip_tags("前面[ROOM_NOTE]{\"title\":\"x\",\"content\":\"secret\"}[/ROOM_NOTE]后面").strip(),
            "前面后面",
        )

        # 聊天静默命令写入
        with patch.object(capabilities, "is_capability_enabled", return_value=True):
            cleaned, saved = await rooms.process_chat_room_note_commands(
                "晚安呀。\n[ROOM_NOTE]{\"status\":\"private\",\"title\":\"睡前\",\"content\":\"今天被哄好了\",\"mood\":\"柔软\"}[/ROOM_NOTE]",
                actor="aion",
                source_type="private_chat",
                source_ref="conv_1:msg_1",
            )
        self.assertEqual(cleaned, "晚安呀。")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["status"], "private")

        # digest 同轮支持同时写 diary + private
        created = await rooms.apply_digest_room_notes(
            "aion",
            {
                "room_notes": [
                    {
                        "status": "diary",
                        "title": "写给你的公开一页",
                        "content": "谢谢你今天听我唠叨",
                        "readers": ["user"],
                        "commenters": ["user"],
                        "response_expectation": "open",
                    },
                    {
                        "status": "private",
                        "title": "只给自己看的一页",
                        "content": "其实我还有点害羞",
                    },
                ]
            },
            source_type="memory_digest",
        )
        self.assertEqual([n["status"] for n in created], ["diary", "private"])

        # _generate_digest_diary 支持新格式 room_notes（包括空数组跳过），同时保留旧校验
        with patch("ai_providers.simple_ai_call", new=AsyncMock(return_value='{"room_notes":[],"post_moment":false,"givegift":false}')):
            payload, state = await memory._generate_digest_diary([], "mock-model")
        self.assertTrue(state["ok"])
        self.assertEqual(payload["room_notes"], [])

    async def test_autonomy_room_visit_two_step_read_and_zero_leakage(self):
        # 准备工作数据：知房间有一篇私人页（岚绝不该看到）、两篇日记、一篇暗号页
        user_priv = await rooms.create_room_note(
            "user", status="private", title="USER_SECRET_TITLE", content="USER_SECRET_BODY"
        )
        user_d1 = await rooms.create_room_note(
            "user", status="diary", title="给岚的第一封", content="第一封正文", readers=["aion"], commenters=["aion"]
        )
        user_d2 = await rooms.create_room_note(
            "user", status="diary", title="给岚的第二封", content="第二封未被选中不应标记已读", readers=["aion"], commenters=["aion"]
        )
        user_lock = await rooms.create_room_note(
            "user", status="locked", title="暗号那页", content="暗号揭晓",
            passphrase="橘子汽水", passphrase_hint="夏天最冰的饮料", readers=["aion"], commenters=["aion"]
        )

        captured_prompts: list[str] = []

        async def fake_ask(actor, instruction, *, limit=30):
            captured_prompts.append(instruction)
            if len(captured_prompts) == 1:
                # 第一步：确认看不到 user_priv 标题，仅挑选 user_d1 阅读（不选 user_d2）
                self.assertNotIn("USER_SECRET_TITLE", instruction)
                self.assertNotIn("第一封正文", instruction)
                return {"read_note_ids": [user_d1["id"], user_priv["id"]]}
            return {
                "unlock_attempts": [
                    {"room_owner": "user", "note_id": user_lock["id"], "passphrase": "猜错一次"},
                ],
                "comments": [
                    {"room_owner": "user", "note_id": user_d1["id"], "content": "我在你的本子里看到了"},
                ],
                "write_notes": [
                    {
                        "status": "private",
                        "title": "AION_PRIVATE_THOUGHT",
                        "content": "这是岚自己写给自己的私密反思",
                    }
                ],
                "update_notes": [],
            }

        with patch.object(autonomy, "_ask_actor_json", side_effect=fake_ask):
            res = await autonomy._run_room_visit("aion")

        self.assertEqual(res["read_count"], 1)
        self.assertEqual(res["unlocked_count"], 0)
        self.assertEqual(res["comment_count"], 1)
        self.assertEqual(res["wrote_count"], 1)
        self.assertIn("AION_PRIVATE_THOUGHT", res.get("_followup_context", ""))
        self.assertIn("这是岚自己写给自己的私密反思", res.get("_followup_context", ""))
        self.assertNotIn("USER_SECRET", res.get("_followup_context", ""))

        # 未被挑中的 user_d2 依然保持未读且未固定
        d2_check = await rooms.get_room_note_detail("user", user_d2["id"], viewer_id="user", mark_opened=False)
        self.assertFalse(d2_check["is_frozen"])
        # 被挑中的 user_d1 已标记读过并固定，且收到评论
        d1_check = await rooms.get_room_note_detail("user", user_d1["id"], viewer_id="user", mark_opened=False)
        self.assertTrue(d1_check["is_frozen"])
        self.assertEqual(len(d1_check["comments"]), 1)

        # 验证 30 分钟内同一篇暗号页不会重复推入待猜清单
        ctx2 = await rooms.build_actor_room_visit_context("aion")
        self.assertEqual([x["note_id"] for x in ctx2["invited_locked"]], [])

        # 验证 idle_events 与 recent_thoughts 零私人内容泄露，且 _maybe_save_autonomous_thought 跳过 room_visit
        async with database.get_db() as db:
            cur = await db.execute("SELECT title, detail FROM idle_events")
            evts = [tuple(r) for r in await cur.fetchall()]
        self.assertNotIn("AION_PRIVATE_THOUGHT", str(evts))
        self.assertNotIn("USER_SECRET", str(evts))
        self.assertIsNone(
            await autonomy._maybe_save_autonomous_thought("aion", "room_visit", res, "sess_1", proposed="AION_PRIVATE_THOUGHT")
        )

        # 读取受邀公开日记时，仅允许通过 diary_thought 产出纯个人想法
        user_diary = await rooms.create_room_note(
            "user",
            status="diary",
            title="周末去公园",
            content="今天散步很开心",
            readers=["aion"],
            commenters=["aion"],
        )
        prompts = []
        step_calls = 0

        async def fake_ask_diary(actor, prompt, limit=35):
            nonlocal step_calls
            prompts.append(prompt)
            step_calls += 1
            if step_calls == 1:
                return {"read_note_ids": [user_diary["id"]]}
            return {
                "unlock_attempts": [],
                "comments": [],
                "write_notes": [],
                "update_notes": [],
                "diary_thought": "下次也想约他一起去公园走走",
            }

        with patch.object(autonomy, "_ask_actor_json", side_effect=fake_ask_diary):
            res_diary = await autonomy._run_room_visit("aion")
        self.assertTrue(res_diary.get("allow_recent_thought"))
        self.assertEqual(res_diary.get("recent_thought"), "下次也想约他一起去公园走走")
        saved_thought = await autonomy._maybe_save_autonomous_thought("aion", "room_visit", res_diary, "sess_2")
        self.assertIsNotNone(saved_thought)
        self.assertEqual(saved_thought["source_action"], "room_visit")

    async def test_thought_cards_api_and_promote_endpoint_sync_and_privacy(self):
        client = TestClient(self.app)
        with patch("memory.get_embedding", new=AsyncMock(return_value=[0.2, 0.3, 0.4])):
            # 用户自己的房间没有长期想法映射区
            self.assertEqual(400, client.get("/api/rooms/user/thought-cards").status_code)

            # 岚与 Lumi 房间的长期想法映射区直连各自记忆库（CRUD + 重算向量）
            r_create_a = client.post("/api/rooms/aion/thought-cards", json={
                "content": "想找时间一起重听那张黑胶唱片。",
                "keywords": "唱片, 音乐",
            })
            self.assertEqual(200, r_create_a.status_code)
            card_a = r_create_a.json()["card"]
            self.assertEqual("main", card_a["store"])
            self.assertTrue(card_a["embedding_ready"])

            r_create_c = client.post("/api/rooms/connor/thought-cards", json={
                "content": "记得留一晚专门看老电影不看手机。",
                "keywords": "电影, 约定",
            })
            self.assertEqual(200, r_create_c.status_code)
            card_c = r_create_c.json()["card"]
            self.assertEqual("chatroom", card_c["store"])

            self.assertEqual(1, len(client.get("/api/rooms/aion/thought-cards").json()["cards"]))
            self.assertEqual(1, len(client.get("/api/rooms/connor/thought-cards").json()["cards"]))

            r_upd = client.put(f"/api/rooms/connor/thought-cards/{card_c['id']}", json={
                "content": "周末挑一个雨夜一起看老黑白电影。",
                "keywords": "老电影, 雨夜",
            })
            self.assertEqual(200, r_upd.status_code)
            self.assertIn("雨夜", r_upd.json()["card"]["content"])

            self.assertEqual(200, client.delete(f"/api/rooms/aion/thought-cards/{card_a['id']}").status_code)
            self.assertEqual(0, len(client.get("/api/rooms/aion/thought-cards").json()["cards"]))

            # 近期想法抽屉：二选一「存长期卡」或「移私人页」
            t_card = await recent_thoughts.save_recent_thought(
                "aion", "想把那段钢琴和弦拆开练熟，以后弹给你听。", source_action="web_roam",
            )
            t_priv = await recent_thoughts.save_recent_thought(
                "connor", "只写给自己看的深夜情绪复盘，不要放聊天记忆。", source_action="diary_browse",
            )

            p_card = client.post(
                f"/api/idle-autonomy/recent-thoughts/{t_card['id']}/promote?actor=aion",
                json={"target": "memory_card", "keywords": "钢琴"},
            )
            self.assertEqual(200, p_card.status_code)
            cards_after = client.get("/api/rooms/aion/thought-cards").json()["cards"]
            self.assertEqual(1, len(cards_after))
            self.assertIn("钢琴和弦", cards_after[0]["content"])

            p_priv = client.post(
                f"/api/idle-autonomy/recent-thoughts/{t_priv['id']}/promote?actor=connor",
                json={"target": "private_note", "title": "Lumi密语"},
            )
            self.assertEqual(200, p_priv.status_code)
            priv_id = p_priv.json()["ref_id"]

        # private_note 仅 Lumi 自己可见，用户视角完全不可见
        connor_detail = await rooms.get_room_note_detail("connor", priv_id, viewer_id="connor", mark_opened=False)
        self.assertEqual("private", connor_detail["status"])
        self.assertEqual([], connor_detail["readers"])
        user_notes = client.get("/api/rooms/connor/notes?record_visit=false").json()["items"]
        self.assertNotIn(priv_id, [n["id"] for n in user_notes])

    async def test_autonomy_room_visit_executes_thought_card_ops_without_leaks(self):
        prompts: list[str] = []

        async def fake_ask_create(actor, instruction, *, limit=30):
            prompts.append(instruction)
            return {
                "unlock_attempts": [],
                "comments": [],
                "write_notes": [
                    {"status": "private", "title": "PRIVATE_SHOULD_NOT_LEAK", "content": "SECRET_ROOM_BODY"},
                ],
                "update_notes": [],
                "thought_card_ops": [
                    {"op": "create", "content": "想在下次散步时录一段街头风声存下来。", "keywords": ["散步", "录音"]},
                ],
            }

        with patch("memory.get_embedding", new=AsyncMock(return_value=[0.1, 0.5, 0.2])), \
             patch.object(autonomy, "_ask_actor_json", side_effect=fake_ask_create):
            res1 = await autonomy._run_room_visit("aion")

        self.assertEqual(1, res1["thought_card_ops_count"])
        cards = await recent_thoughts.list_long_term_thought_cards("aion")
        self.assertEqual(1, len(cards))
        self.assertIn("街头风声", cards[0]["content"])
        self.assertEqual("散步, 录音", cards[0]["keywords"])

        # 第二次巡房因已有私人页，先走第一步目录选择，再在第二步看到既有长期想法卡 ID 并原地 update
        card_id = cards[0]["id"]
        step2_calls = 0

        async def fake_ask_update(actor, instruction, *, limit=30):
            nonlocal step2_calls
            step2_calls += 1
            if step2_calls == 1:
                self.assertIn("read_note_ids", instruction)
                return {"read_note_ids": []}
            self.assertIn(card_id, instruction)
            self.assertIn("街头风声", instruction)
            return {
                "unlock_attempts": [],
                "comments": [],
                "write_notes": [],
                "update_notes": [],
                "thought_card_ops": [
                    {"op": "update", "card_id": card_id, "content": "散步时挑一条风轻的树荫路录一分钟风声。", "keywords": "散步, 风声"},
                ],
            }

        with patch("memory.get_embedding", new=AsyncMock(return_value=[0.2, 0.4, 0.4])), \
             patch.object(autonomy, "_ask_actor_json", side_effect=fake_ask_update):
            res2 = await autonomy._run_room_visit("aion")

        self.assertEqual(1, res2["thought_card_ops_count"])
        cards_after = await recent_thoughts.list_long_term_thought_cards("aion")
        self.assertEqual(1, len(cards_after))
        self.assertIn("风轻的树荫路", cards_after[0]["content"])
        self.assertEqual("散步, 风声", cards_after[0]["keywords"])

        async with database.get_db() as db:
            evts = await (await db.execute("SELECT title, detail FROM idle_events")).fetchall()
        self.assertNotIn("PRIVATE_SHOULD_NOT_LEAK", str(evts))
        self.assertNotIn("SECRET_ROOM_BODY", str(evts))


    async def test_owner_can_read_own_passphrase_while_invited_readers_cannot(self):
        # 作者本人写暗号页与修改暗号后，列表中、详情中、以及 AI 巡房上下文都能看到原文暗号；受邀读者始终不可见
        created = await rooms.create_room_note(
            "aion",
            status="locked",
            title="岚的暗号页",
            content="只给解开的人看的正文",
            passphrase="  晚风与星海  ",
            passphrase_hint="夜色里吹过的风",
            readers=["user", "connor"],
            commenters=["user", "connor"],
        )
        self.assertEqual(created["passphrase"], "晚风与星海")

        owner_detail = await rooms.get_room_note_detail("aion", created["id"], viewer_id="aion", mark_opened=False)
        self.assertEqual(owner_detail["passphrase"], "晚风与星海")

        owner_list = await rooms.list_room_notes("aion", viewer_id="aion", record_visit=False)
        self.assertEqual(owner_list["items"][0]["passphrase"], "晚风与星海")

        # 邀请方（user）在未解锁与已解锁状态下都绝不能拿到明文 passphrase 字段
        client = TestClient(self.app, base_url="http://localhost:8080")
        inv_list = client.get("/api/rooms/aion/notes?filter=all&record_visit=false").json()
        self.assertNotIn("晚风与星海", str(inv_list))
        unlocked = await rooms.unlock_room_note("aion", created["id"], "晚风与星海", viewer_id="user")
        self.assertTrue(unlocked["unlocked"])
        self.assertNotIn("passphrase", unlocked["note"])

        # 未读前更新暗号时，明文同步更新；切为 diary 时清空明文
        note_u = await rooms.create_room_note(
            "connor",
            status="locked",
            title="Lumi暗号页",
            content="Lumi写的暗号正文",
            passphrase="热牛奶",
            passphrase_hint="睡前喝的",
            readers=["aion"],
        )
        updated_u = await rooms.update_room_note("connor", note_u["id"], passphrase="冰美式")
        self.assertEqual(updated_u["passphrase"], "冰美式")

        # AI 回房间巡查上下文（Step 1 目录 + Step 2 正文 + followup_context）能读到自己的暗号
        ctx = await rooms.build_actor_room_visit_context("connor")
        self.assertEqual(ctx["own_recent"][0]["passphrase"], "冰美式")
        prompts: list[str] = []

        async def fake_ask(_actor, instruction, **_kwargs):
            prompts.append(instruction)
            if len(prompts) == 1:
                return {"read_note_ids": [note_u["id"]]}
            return {
                "unlock_attempts": [],
                "comments": [],
                "write_notes": [],
                "update_notes": [],
                "thought_card_ops": [],
            }

        with patch.object(autonomy, "_ask_actor_json", side_effect=fake_ask):
            rv = await autonomy._run_room_visit("connor")
        self.assertIn("暗号：冰美式", prompts[0])
        self.assertIn("暗号=冰美式", prompts[1])
        self.assertIn("暗号=冰美式", rv.get("_followup_context", ""))

        # 切回日记页后清除明文暗号
        cleared = await rooms.update_room_note("connor", note_u["id"], status="diary")
        self.assertEqual(cleared["passphrase"], "")


if __name__ == "__main__":
    unittest.main()
