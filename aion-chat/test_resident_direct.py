"""B6a：新居民独立私聊（房间单聊）的定向保护。

两位新居民（小满、阿澈，人格与线路各不相同）各开自己的单聊房，与 Lumi 单聊、原两人群聊并存。
- 单聊对象只看成员表：建房时按居民登记换掉触发器写入的默认对象，房型照旧是单聊。
- 回复核只有一个：新居民单聊走 _reply_resident 的单聊场景，用本人人格、本人线路、本房记录与单聊说明，
  线路无效显式失败，不回退默认线路；动作标签不执行。
- 完整生命周期：发送、停止（半截可补读）、重新生成、编辑重发、实时帧等于补读、历史分页。
- Lumi 的专属能力（互动玩法、记忆管理、评价、改 AI 回复）在新居民单聊里显式拒绝。

沿用 test_room_sync 的合成库夹具：落库、补读登记与广播走真实管线；模型、世界书与感知是替身，
不联网、不调用模型。
"""
import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI, HTTPException

import ai_providers
import chatroom
import config
import context_builder
import resident_scenes as scenes
import residents
import schema_meta
import ws
from context_blocks import CTX_RUNTIME, ContextSegment
from routes import chatroom as room_routes
from sync_test_db import SyncDbSeed
from test_room_sync import _RoomSyncCase

MAN = "6f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d"
CHE = "7a2b3c4d-5e6f-4a1b-8c2d-3e4f5a6b7c8d"
GONE = "8b3c4d5e-6f70-4b2c-9d3e-4f5a6b7c8d9e"
REGISTERED = [
    {"id": MAN, "name": "小满", "persona": "小满的人格：爱折纸", "route": "api-man"},
    {"id": CHE, "name": "阿澈", "persona": "阿澈的人格：爱看海", "route": "api-che"},
    {"id": GONE, "name": "旧邻居", "active": False, "persona": "搬走了", "route": "api-man"},
]
ROUTES = {"api-man": {"provider": "deepseek", "model": "man-test"},
          "api-che": {"provider": "minimax", "model": "che-test"},
          "cli-x": {"provider": "codex_cli", "model": "cli-test"},
          "agy-hidden": {"provider": "antigravity_cli", "model": "hidden-test"},
          "coding-x": {"provider": "coding_agent", "model": "dev-test"},
          "red": {"provider": "deepseek", "model": "red-test"},
          "blue": {"provider": "minimax", "model": "blue-test"}}
SETTINGS = {"connor_name": "乙", "connor_model": "blue", "aion_model": "red", "reply_order": "aion"}
WORLD = dict(ai_name="甲", user_name="读者", ai_persona="甲的人格原文", user_persona="读者的私人资料",
             system_prompt="甲的系统提示", system_prompt_enabled=True)
PERCEPTION = "全家感知标记"


class _DirectCase(_RoomSyncCase):
    """合成库：d 是 Lumi 单聊，g 是原两人群聊；man、che 是两位新居民各自的单聊。"""
    # 派生类（含管家）共用一份空库底稿，每例仍是自己的新库文件；验证建库、迁移的用例勿用此基类。
    _db_seed = SyncDbSeed()

    async def asyncSetUp(self):
        # 整条回复核会建很多任务；调试模式给每个都抓调用栈，用例要多花数秒。
        asyncio.get_running_loop().set_debug(False)
        await super().asyncSetUp()
        (self.tmp_root / residents.DIRECTORY_FILE).write_text(
            json.dumps({"residents": REGISTERED}, ensure_ascii=False), encoding="utf-8")
        self.enterContext(patch.object(residents, "DIRECTORY", residents.DIRECTORY))
        residents.reload_directory()
        self.calls, self.script = [], {}
        self.first_chunk = asyncio.Event()

        async def provider(messages, key, meta=None, *_args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            self.calls.append({"actor": actor, "key": key, "meta": meta, "kwargs": dict(kwargs),
                               "prompt": "\n".join(str(m.get("content") or "") for m in messages)})
            step = self.script.pop(actor, None)
            if isinstance(step, dict):
                # 说出第一段后停住，等客户端发停止（与 B0 金样的停止场景同一写法）。
                yield step["gate"]
                for _ in range(50):
                    await asyncio.sleep(0)
                self.first_chunk.set()
                await asyncio.sleep(3600)
            text = step or f"{residents.display_name(actor)}的第{len(self.calls)}句回复"
            half = max(1, len(text) // 2)
            yield text[:half]
            yield text[half:]

        self.enterContext(patch.dict(config.MODELS, ROUTES))
        for target, name, value in (
            (room_routes, "stream_ai", provider),
            (room_routes, "load_chatroom_config", lambda: SETTINGS),
            (chatroom, "load_chatroom_config", lambda: SETTINGS),
            (chatroom, "load_worldbook", lambda: WORLD),
            (context_builder, "load_worldbook", lambda: WORLD),
            (chatroom, "load_codex_custom_instructions", lambda: "甲的本机自定义指令"),
            (chatroom, "_read_connor_persona", lambda: "乙的人格原文"),
            (chatroom, "build_context_segments", AsyncMock(return_value=[ContextSegment(CTX_RUNTIME, PERCEPTION)])),
            (chatroom, "build_memory_blocks", AsyncMock(return_value=dict(runtime_block="", memory_block=""))),
            (chatroom, "append_now_playing_state", AsyncMock()),
            (chatroom, "get_embedding", AsyncMock(return_value=None)),
            (room_routes, "resolve_model_transport_mode", lambda *a, **k: "buffered"),
            (room_routes.cam, "reset_patrol_timer", lambda *a: None),
            (room_routes.cacl, "room", AsyncMock()),
            (room_routes, "add_shared_post", AsyncMock()),
            (room_routes, "_maybe_inject_room_mcp_context", AsyncMock(return_value=False)),
            (room_routes, "_emit_chatroom_debug", AsyncMock()),
            (room_routes, "_fire_chatroom_followups", MagicMock()),
            (room_routes, "with_band_vibration_attachment", AsyncMock(side_effect=lambda _id, atts: atts)),
            (room_routes, "synthesize_message_tts_later", MagicMock()),
            (ws.manager, "_connor_last_active", None),
        ):
            self.enterContext(patch.object(target, name, value))
        self.enterContext(patch("kitchen.enabled", return_value=False))
        self.enterContext(patch("connor_browser_chat.maybe_handle_connor_browser_intent", AsyncMock()))
        self.enterContext(patch("resident_memory.get_embedding", AsyncMock(return_value=None)))
        self.man = (await self.open_dm(MAN))["id"]
        self.che = (await self.open_dm(CHE))["id"]
        self.addAsyncCleanup(self.settle)

    async def open_dm(self, resident):
        return await room_routes.create_room(room_routes.RoomCreate(
            title=f"和 {residents.display_name(resident)} 私聊", type=scenes.DIRECT, resident=resident))

    async def settle(self):
        """生成任务在送出 done 后才收尾；测试结束前等它们真正结束。"""
        current = asyncio.current_task()
        for _ in range(5):
            pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            if not pending:
                return
            await asyncio.wait(pending, timeout=5)

    @staticmethod
    async def events(response):
        out = []
        async for chunk in response.body_iterator:
            for line in str(chunk if isinstance(chunk, str) else chunk.decode()).splitlines():
                if line.startswith("data: "):
                    out.append(json.loads(line[6:]))
        return out

    async def send(self, room_id, content, **fields):
        events = await self.events(await room_routes.send_message(
            room_id, room_routes.MsgSend(content=content, **fields)))
        await self.settle()
        return events

    async def messages(self, room_id):
        rows = await self.rows("SELECT id, sender, content FROM chatroom_messages WHERE room_id=? ORDER BY seq",
                               (room_id,))
        return [tuple(row) for row in rows]

    def call(self, actor):
        found = [c for c in self.calls if c["actor"] == actor]
        self.assertTrue(found, actor)
        return found[-1]


class DirectRoomTests(_DirectCase):
    async def test_direct_rooms_follow_registration_and_roster(self):
        async with self.connect() as db:
            for room_id, partner in ((self.man, MAN), (self.che, CHE), ("d", residents.COMPANION)):
                current = await scenes.roster(db, room_id)
                self.assertEqual((current.kind, scenes.direct_partner(current)), (scenes.DIRECT, partner))
            # 第一次写出偏离旧房型默认名单的单聊房：旧版本代码不得再打开这份库。
            self.assertEqual(await schema_meta.min_reader(db), scenes.MEMBER_CHANGE_READER)
        listed = {room["id"]: room for room in await room_routes.list_rooms()}
        self.assertEqual(listed[self.man]["members"], [{"id": "user", "name": "读者"}, {"id": MAN, "name": "小满"}])
        self.assertEqual(listed["d"]["members"], [{"id": "user", "name": "读者"}, {"id": residents.COMPANION, "name": "乙"}])
        self.assertEqual([m["id"] for m in listed["g"]["members"]], ["user", *residents.LEGACY_IDS])
        self.assertEqual((await room_routes.get_room(self.che))["members"][1], {"id": CHE, "name": "阿澈"})
        # 可以开单聊的在住居民：原第二槽在前，原主槽与停用的居民不在里面。
        self.assertEqual(await room_routes.list_direct_residents(),
                         [{"id": residents.COMPANION, "name": "乙"}, {"id": MAN, "name": "小满"},
                          {"id": CHE, "name": "阿澈"}])

    async def test_invalid_direct_rooms_are_refused_without_leftovers(self):
        before = await self.rows("SELECT id FROM chatroom_rooms ORDER BY id")
        for body in (dict(type=scenes.DIRECT, resident=residents.PRIMARY),
                     dict(type=scenes.DIRECT, resident=GONE),
                     dict(type=scenes.DIRECT, resident="5b0f4f3e-9d5c-4c4e-8f43-6f4f1c1b2a77"),
                     dict(type=scenes.GROUP, resident=MAN)):
            with self.subTest(**body), self.assertRaises(residents.IdentityError):
                await room_routes.create_room(room_routes.RoomCreate(title="x", **body))
        self.assertEqual(await self.rows("SELECT id FROM chatroom_rooms ORDER BY id"), before)
        async with self.connect() as db:
            # 单聊房成员建房后不变：不能加人、不能把已有消息的房换对象，也不能出现第二位居民。
            await db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(residents.IdentityError):
                await scenes.join(db, self.man, CHE)
            await db.rollback()
            await scenes.check_room(db, self.man, "user")
            await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) "
                             "VALUES('m0',?,'user','先说一句',1)", (self.man,))
            with self.assertRaises(residents.IdentityError):
                await scenes.open_direct(db, self.man, CHE)
            await db.rollback()
            await db.execute("INSERT INTO chatroom_members(room_id,member_id,position,joined_seq,created_at,updated_at) "
                             "VALUES(?,?,2,0,1,1)", (self.man, CHE))
            with self.assertRaises(residents.IdentityError):
                await scenes.roster(db, self.man)
            await db.rollback()
            # 原主槽的私聊在主私聊里：成员表里出现她的单聊房也一律拒绝。
            await db.execute("UPDATE chatroom_members SET member_id=? WHERE room_id=? AND member_id=?",
                             (residents.PRIMARY, self.man, MAN))
            with self.assertRaises(residents.IdentityError):
                await scenes.roster(db, self.man)
            await db.rollback()


class DirectReplyTests(_DirectCase):
    async def test_each_resident_answers_in_its_own_window(self):
        for room_id, actor, key, persona, other in ((self.man, MAN, "api-man", "小满的人格：爱折纸", "阿澈的人格"),
                                                    (self.che, CHE, "api-che", "阿澈的人格：爱看海", "小满的人格")):
            with self.subTest(actor=actor):
                events = await self.send(room_id, f"你好呀{actor[:4]}")
                call = self.call(actor)
                self.assertEqual(call["key"], key)
                self.assertEqual(call["kwargs"].get("include_device_context"), False)
                self.assertIn(persona, call["prompt"])
                self.assertNotIn(other, call["prompt"])
                self.assertIn("[私聊说明]", call["prompt"])
                self.assertNotIn("[群聊说明]", call["prompt"])
                for leaked in (PERCEPTION, "读者的私人资料", "甲的系统提示", "乙的人格原文"):
                    self.assertNotIn(leaked, call["prompt"])
                (_, user, _), (msg_id, sender, content) = await self.messages(room_id)
                self.assertEqual((user, sender), ("user", actor))
                self.assertRegex(msg_id, r"^cm_\d+_r[0-9a-f]{12}$")
                self.assertEqual(call["meta"]["_room_log"], {"room_id": room_id, "msg_id": msg_id, "actor": actor})
                # 会话与工作记忆的键都带房间和居民；接口线路不起本机命令行热会话。
                self.assertEqual(ai_providers._codex_session_scope_key(call["meta"]), f"{room_id}:{actor}")
                self.assertNotEqual(config.MODELS[key]["provider"], "codex_cli")
                streamed = [e for e in events if e["type"].startswith("resident_")]
                self.assertEqual({e.get("sender") for e in streamed}, {actor})
                kinds = [e["type"] for e in streamed]
                self.assertEqual((kinds[0], kinds[-1]), ("resident_start", "resident_done"))
                self.assertIn("resident_chunk", kinds)
                self.assertFalse([e for e in events if e["type"].startswith(("aion_", "connor_"))])
                done = next(e for e in events if e["type"] == "resident_done")
                self.assertEqual((done["message"]["id"], done["message"]["content"]), (msg_id, content))
        # 两位居民各说各的，谁也没进别人的窗口；Lumi 单聊没有被叫醒。
        self.assertEqual({c["actor"] for c in self.calls}, {MAN, CHE})
        self.assertEqual(await self.messages("d"), [])

    async def test_lumi_direct_chat_still_uses_its_own_path(self):
        spy = AsyncMock()
        with patch.object(room_routes, "_generate_connor_reply", spy):
            await self.send("d", "Lumi 在吗")
        spy.assert_awaited_once()
        self.assertEqual(spy.await_args.args[0], "d")
        # 真实路径：Lumi 单聊仍用原第二槽的单聊构造器（人格、私聊说明、全家感知）。
        await self.send("d", "再问一次")
        call = self.call(residents.COMPANION)
        self.assertEqual(call["key"], "blue")
        for expected in ("乙的人格原文", "[私聊说明]", PERCEPTION):
            self.assertIn(expected, call["prompt"])

    async def test_window_only_reads_its_own_records(self):
        await self.send(self.man, "只跟小满说的事")
        await self.send(self.che, "阿澈这边的事")
        await self.send("d", "Lumi 这边的事")
        await self.send(self.man, "再说一句")
        prompt = self.call(MAN)["prompt"]
        self.assertIn("只跟小满说的事", prompt)
        for other in ("阿澈这边的事", "Lumi 这边的事"):
            self.assertNotIn(other, prompt)


class DirectLifecycleTests(_DirectCase):
    async def test_stop_regenerate_edit_resend_and_replay(self):
        app = FastAPI()
        app.include_router(room_routes.router)
        base = f"/api/chatroom/rooms/{self.man}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # 覆盖长中文、非 BMP emoji、多段原文的发送、落库与历史回读。
            long_text = "长消息开始\n\n" + "纸船🚢折好了\n" * 1001 + "长消息收尾"
            revised = long_text + "\n\n补上一段🌙"
            # 停止：已经说出的半截按本人署名留下，只补读不广播，补读能看到。
            self.script[MAN] = {"gate": "纸船漂远了，风很轻。" * 3}
            task = asyncio.create_task(client.post(f"{base}/send", json={"content": long_text},
                                                   headers={"X-Generation-Id": "gen-man-1"}))
            await asyncio.wait_for(self.first_chunk.wait(), 10)
            stop = await client.post(f"{base}/abort?generation_id=gen-man-1")
            await asyncio.wait_for(task, 20)
            await self.settle()
            self.assertTrue(stop.json()["stopped"])
            (user_id, _, saved_text), (partial_id, sender, content) = await self.messages(self.man)
            self.assertEqual(saved_text, long_text)
            self.assertEqual(sender, MAN)
            self.assertTrue(content.startswith("纸船漂远了"), content)
            stopped = next(f for f in self.socket.frames if f.get("type") == "generation_stopped")
            self.assertEqual(stopped["data"]["messages"][0]["id"], partial_id)
            self.assertIn(partial_id, [e["data"].get("id") for e in await self.replay()
                                       if e["type"] == "chatroom_msg_created"])

            # 重新生成：删掉半截，同一位居民重答。
            response = await client.post(f"/api/chatroom/messages/{partial_id}/regenerate", json={},
                                         headers={"X-Generation-Id": "gen-man-2"})
            await self.settle()
            self.assertIn("resident_done", response.text)
            (_, _, _), (regen_id, sender, _) = await self.messages(self.man)
            self.assertEqual(sender, MAN)
            self.assertNotEqual(regen_id, partial_id)

            # 编辑重发：改主人那条，删掉后续，再由这位居民回复。
            response = await client.post(f"/api/chatroom/messages/{user_id}/edit-resend",
                                         json={"content": revised}, headers={"X-Generation-Id": "gen-man-3"})
            await self.settle()
            self.assertIn("resident_done", response.text)
            (edited_id, _, edited), (reply_id, sender, _) = await self.messages(self.man)
            self.assertEqual((edited_id, edited, sender), (user_id, revised, MAN))
            self.assertNotIn(reply_id, (partial_id, regen_id))
            self.assertIn("补上一段🌙", self.call(MAN)["prompt"])

            # 历史补读：分页从旧往新取。
            page = (await client.get(f"{base}/messages", params={"limit": 1})).json()
            self.assertEqual([m["id"] for m in page], [reply_id])
            older = (await client.get(f"{base}/messages", params={
                "limit": 5, "before": page[0]["created_at"], "before_id": reply_id})).json()
            self.assertEqual([m["id"] for m in older], [user_id])
            self.assertEqual(older[0]["content"], revised)

        # 实时帧都带游标，且与补读里同号的一条逐项相同（提醒用的展示字段除外）。
        replay = {e["sync_seq"]: e for e in await self.replay()}
        frames = [f for f in self.room_frames() if f["data"].get("room_id") == self.man or f["type"] == "chatroom_msg_deleted"]
        self.assertTrue(frames)
        for frame in frames:
            event = replay[frame["sync_seq"]]
            self.assertEqual(frame["type"], event["type"])
            self.assertEqual({k: v for k, v in frame["data"].items() if k not in ("sender_name", "room_type")},
                             event["data"])
        # 新居民的提醒带登记的名字与房型，不露稳定 ID。
        created = [f for f in frames if f["type"] == "chatroom_msg_created" and f["data"]["sender"] == MAN]
        self.assertTrue(created)
        self.assertEqual({(f["data"].get("sender_name"), f["data"].get("room_type")) for f in created},
                         {("小满", scenes.DIRECT)})


class DirectBoundaryTests(_DirectCase):
    async def test_window_route_override_reaches_next_reply_and_restores_default(self):
        async def override(model):
            return await room_routes.update_room_member_override(
                self.man, MAN, room_routes.MemberOverrideUpdate(model=model))

        await self.send(self.man, "默认线路")
        changed = await override("api-che")
        self.assertEqual(changed["resident_direct"]["model"], "api-che")
        self.assertEqual(changed["resident_effort_routes"], ["api-che"])
        self.assertEqual(self.socket.frames[-1]["data"]["resident_direct"], changed["resident_direct"])
        self.assertEqual((await room_routes.get_room_settings(self.man))["room"]["resident_direct"],
                         changed["resident_direct"])
        self.assertEqual((await room_routes.get_room_settings(self.che))["room"]["resident_direct"]["model"], "")
        await room_routes.patch_room_settings(self.man, room_routes.ChatroomSettingsUpdate(context_limit=25))
        await self.settle()
        update = next(f["data"] for f in reversed(self.socket.frames) if f["type"] == "chatroom_room_updated")
        self.assertEqual(update["resident_direct"], changed["resident_direct"])
        self.assertEqual(update["resident_effort_routes"], changed["resident_effort_routes"])
        self.assertEqual(residents.DIRECTORY.history(MAN).route, "api-man")
        with self.assertRaises(HTTPException):
            await override("not-a-route")
        await self.send(self.man, "覆盖线路")
        restored = await override("")
        self.assertEqual(restored["resident_direct"]["model"], "")
        self.assertGreater(restored["resident_direct"]["updated_at"], changed["resident_direct"]["updated_at"])
        await self.send(self.man, "恢复默认")
        self.assertEqual([c["key"] for c in self.calls], ["api-man", "api-che", "api-man"])

    async def test_unusable_route_fails_without_falling_back(self):
        for override in ("agy-hidden", "coding-x", "没登记的线路"):
            with self.subTest(override=override):
                async with self.connect() as db:
                    await db.execute("BEGIN IMMEDIATE")
                    await scenes.set_override(db, self.man, MAN, model=override)
                    await db.commit()
                self.calls.clear()
                events = await self.send(self.man, f"你好，走{override}")
                # 没有改用任何别的线路：一次模型调用都没有，这位居民这次显式失败、留下可重试的提示。
                self.assertEqual(self.calls, [])
                failed, = [e for e in events if e["type"] == "resident_failed"]
                self.assertEqual(failed["sender"], MAN)
                self.assertIn("线路不可用", failed["content"])
                row, = await self.rows("SELECT sender, attachments FROM chatroom_messages WHERE id=?",
                                       (failed["message"]["id"],))
                self.assertEqual((row[0], json.loads(row[1])[0]["type"]), (MAN, "chatroom_reply_failure"))

    async def test_action_tags_are_not_executed(self):
        self.script[MAN] = "好呀。[TOY:3][转账：5元][CAM_CHECK]"
        await self.send(self.man, "陪我玩")
        (_, _, _), (_, sender, content) = await self.messages(self.man)
        self.assertEqual((sender, content), (MAN, "好呀。"))
        self.assertFalse([f for f in self.socket.frames if f.get("type") in ("toy_command", "wallet_update",
                                                                              "connor_wallet_update")])
        self.assertEqual(await self.rows("SELECT COUNT(*) FROM bookkeeping"), [(0,)])

    async def test_lumi_only_entries_refuse_resident_rooms(self):
        await self.send(self.man, "你好")
        (_, _, _), (reply_id, _, _) = await self.messages(self.man)
        for call in (
            lambda: room_routes.update_room_intimacy(self.man, room_routes.IntimacyToggle(enabled=True)),
            lambda: room_routes.start_room_intimacy(self.man),
            lambda: room_routes.list_room_memories(self.man),
            lambda: room_routes.create_memory(self.man, room_routes.MemoryCreate(content="记一下")),
            lambda: room_routes.trigger_ai_chat.__wrapped__(self.man, room_routes.AiChatTrigger()),
        ):
            with self.assertRaises(residents.IdentityError):
                await call()
        for call in (
            lambda: room_routes.update_message_feedback(reply_id, room_routes.MessageFeedbackUpdate(
                rating="like", reason="好")),
        ):
            with self.assertRaises(HTTPException):
                await call()
        self.assertEqual((await room_routes.reply_once.__wrapped__(
            self.man, room_routes.ReplyOnceTrigger(speaker=MAN)))["error"], "仅群聊支持指定回复")
        # 关掉互动玩法照常可以；Lumi 单聊照旧能开。
        await room_routes.update_room_intimacy(self.man, room_routes.IntimacyToggle(enabled=False))
        await room_routes.update_room_intimacy("d", room_routes.IntimacyToggle(enabled=True))
        await room_routes.update_room_intimacy("d", room_routes.IntimacyToggle(enabled=False))

    async def test_resident_window_is_not_lumis_window(self):
        await self.send(self.man, "你好")
        self.assertIsNone(ws.manager.get_connor_last_active())
        # 别的居民的单聊不给 Lumi 的自动整理计时。
        room_routes.connor_1v1_on_message.assert_not_called()
        await self.send("d", "你好")
        self.assertEqual(ws.manager.get_connor_last_active(), "d")
        room_routes.connor_1v1_on_message.assert_called()
        # 群聊里的悄悄话照旧投递到 Lumi 自己的单聊，不落到新居民的单聊里。
        self.assertEqual(await room_routes._get_or_create_connor_private_room(), "d")

    async def test_floating_chat_skips_resident_direct_rooms(self):
        from routes import floating_chat
        await self.send("d", "先在 Lumi 单聊说一句")
        await self.send(self.man, "再在新居民单聊说一句")
        with patch.object(floating_chat, "get_chatroom_names", return_value=("读者", "甲", "乙")), \
                patch.object(floating_chat, "get_chatroom_config", return_value={"aion_model": "red", "connor_model": "blue"}):
            ctx = await floating_chat.get_context()
        self.assertEqual(ctx["target"], {"type": "chatroom", "id": "d"})

    async def test_cacl_and_working_memory_reject_resident_direct_for_connor(self):
        import cacl
        import cacl_material
        import native_working_memory
        await self.send("d", "Lumi 单聊原文")
        await self.send(self.man, "小满单聊原文")
        (lumi_user, _, _), _ = await self.messages("d")
        (man_user, _, _), _ = await self.messages(self.man)
        self.assertTrue(cacl.private_open(("room", "d", "connor")))
        self.assertFalse(cacl.private_open(("room", self.man, "connor")))
        self.assertEqual(cacl.local_sources(("room", self.man, "connor"), [f"u{man_user}"]), ({}, ""))
        self.assertIn(f"u{lumi_user}", cacl.local_sources(("room", "d", "connor"), [f"u{lumi_user}"])[0])
        self.assertEqual(cacl_material.history(("room", self.man, "connor"), 10), [])
        self.assertTrue(cacl_material.history(("room", "d", "connor"), 10))
        self.assertEqual(await native_working_memory._snapshot(("room", self.man, "connor"), ()), ((), {}))
        self.assertEqual((await native_working_memory._snapshot(("room", "d", "connor"), ()))[0][0], scenes.DIRECT)


if __name__ == "__main__":
    unittest.main()
