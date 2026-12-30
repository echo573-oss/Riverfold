"""第二批 2B：A/B/C 对照房的群聊回复全链路。

A 房：主人、原两人和两位新居民（ID 首字母相同、共用一条线路、人格不同）；
B 房：原两人的默认名单；C 房：原第二槽已离开。走真实路由与回复核，只把线路、世界书、
外部资料和感知换成替身；临时库与临时登记文件，不联网、不调用真实模型。
"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import group_turns
import resident_scenes as scenes
import residents as r
from sync_test_db import SyncDbSeed

GUEST = "5b0f4f3e-9d5c-4c4e-8f43-6f4f1c1b2a77"
TWIN = "5b7e2c1a-0f3d-4b8e-9a6c-2d4e6f8a0b1c"
WORLD = dict(ai_name="甲", user_name="读者", ai_persona="甲的人格原文", user_persona="读者的私人资料",
             system_prompt="甲的系统提示", system_prompt_enabled=True)
SETTINGS = dict(connor_name="乙", aion_model="red", connor_model="blue", reply_order="aion")
PERCEPTION = "全家感知标记"
PRIVATE_MEMORY = "私聊记忆标记"
PRIVATE_TEXT = "只在私聊里说过的话"
CUSTOM = "甲的本机自定义指令"
# 原两人的群聊线路 red / blue 也登记为接口线路：扩员房里原两人只走登记过的接口线路，未登记的键会被拒绝。
ROUTES = {"api-red": {"provider": "deepseek", "model": "r"}, "api-blue": {"provider": "minimax", "model": "b"},
          "cli-x": {"provider": "codex_cli", "model": "c"},
          "agy-hidden": {"provider": "antigravity_cli", "model": "h"},
          "coding-x": {"provider": "coding_agent", "model": "dev"},
          "red": {"provider": "deepseek", "model": "legacy-r"}, "blue": {"provider": "minimax", "model": "legacy-b"}}
REGISTERED = [
    {"id": GUEST, "name": "小满", "persona": "小满的人格：爱折纸", "route": "api-red"},
    {"id": TWIN, "name": "小麦", "persona": "小麦的人格：爱看海", "route": "api-red"},
]


class GroupBase(unittest.IsolatedAsyncioTestCase):
    # 派生类共用一份空库底稿：init_db 只读库内状态，与登记文件、线路替身无关；
    # 每例仍写入自己临时目录里的新库文件，走自己的连接。验证建库、迁移的用例勿用此基类。
    _db_seed: SyncDbSeed | None = SyncDbSeed()

    async def asyncSetUp(self):
        # 整条回复核会建上千个任务与未来对象；调试模式给每个都抓调用栈，单条用例要多花数秒。
        asyncio.get_running_loop().set_debug(False)
        import chatroom
        import config
        import context_builder
        import database
        import window_toc
        from context_blocks import CTX_RUNTIME, ContextSegment
        from routes import chatroom as cr
        self.cr, self.database = cr, database
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        db_path = self.root / "chat.db"
        for module, key, value in ((config, "DATA_DIR", self.root), (config, "DB_PATH", db_path),
                                   (database, "DB_PATH", db_path)):
            self.enterContext(patch.object(module, key, value))
        assert all(Path(p).resolve().is_relative_to(self.root)
                   for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))
        # 与启动时相同：新居民只来自数据目录里的登记文件。
        self.register(REGISTERED)
        self.enterContext(patch.object(r, "DIRECTORY", r.DIRECTORY))
        r.reload_directory()
        self.enterContext(patch.dict(config.MODELS, ROUTES))
        group_turns.reset()
        self.addCleanup(group_turns.reset)
        self.frames, self.script = [], {}

        async def provider(messages, model, meta=None, *args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            self.frames.append(dict(actor=actor, model=model, kwargs=dict(kwargs),
                                    prompt="\n".join(str(m.get("content") or "") for m in messages)))
            yield self.script.get(actor) or f"第{len(self.frames)}句回复"

        self.cacl, self.shared = AsyncMock(), AsyncMock()
        self.mcp = AsyncMock(return_value=False)
        for target, name, value in (
            (cr, "stream_ai", provider),
            (cr, "load_chatroom_config", lambda: SETTINGS),
            (chatroom, "load_chatroom_config", lambda: SETTINGS),
            (chatroom, "load_worldbook", lambda: WORLD),
            (context_builder, "load_worldbook", lambda: WORLD),
            (chatroom, "load_codex_custom_instructions", lambda: CUSTOM),
            (chatroom, "_read_connor_persona", lambda: "乙的人格原文"),
            (chatroom, "build_context_segments", AsyncMock(return_value=[ContextSegment(CTX_RUNTIME, PERCEPTION)])),
            (chatroom, "build_memory_blocks", AsyncMock(return_value=dict(runtime_block="", memory_block=PRIVATE_MEMORY))),
            (chatroom, "append_now_playing_state", AsyncMock()),
            (chatroom, "get_embedding", AsyncMock(return_value=None)),
            (cr, "resolve_model_transport_mode", lambda *a, **k: "buffered"),
            (cr.cam, "reset_patrol_timer", lambda *a: None),
            (cr.manager, "broadcast", AsyncMock()),
            (cr, "record_chatroom_active", AsyncMock()),
            (window_toc, "schedule_check", MagicMock()),
            (cr.cacl, "room", self.cacl),
            (cr, "add_shared_post", self.shared),
            (cr, "_maybe_inject_room_mcp_context", self.mcp),
        ):
            self.enterContext(patch.object(target, name, value))
        if self._db_seed is None:
            await database.init_db()
        else:
            await self._db_seed.prepare(db_path)
        self.stamp = time.time() - 600
        async with database.get_db() as db:
            await db.executemany("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,1,1)",
                                 [("A", "A", scenes.GROUP), ("B", "B", scenes.GROUP), ("C", "C", scenes.GROUP)])
            await db.execute("INSERT INTO conversations(id,title,model,created_at,updated_at) VALUES('p','P','red',1,1)")
            await db.execute("INSERT INTO messages(id,conv_id,role,content,created_at) VALUES('pm','p','user',?,?)",
                             (PRIVATE_TEXT, self.stamp))
            await db.commit()
        await self.say("A", "user", "A房加入前的话")
        await self.change(scenes.join, "A", GUEST)
        await self.change(scenes.join, "A", TWIN)
        await self.say("C", "user", "C房原两人都在时")
        await self.change(scenes.leave, "C", r.COMPANION)
        await self.say("C", "user", "C房缺席期间的话")
        await self.say("B", "user", "B房旧话")

    def register(self, entries):
        (self.root / r.DIRECTORY_FILE).write_text(json.dumps({"residents": entries}, ensure_ascii=False),
                                                  encoding="utf-8")

    async def say(self, room, sender, text, message_id=None):
        self.stamp += 1
        async with self.database.get_db() as db:
            await scenes.check_room(db, room, sender)
            await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)",
                             (message_id or text, room, sender, text, self.stamp))
            await db.commit()

    async def change(self, op, room, member, **kwargs):
        async with self.database.get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            await op(db, room, member, **kwargs)
            await db.commit()

    async def set_model(self, room, member, model):
        async with self.database.get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            await scenes.set_override(db, room, member, model=model)
            await db.commit()

    async def drain(self, request):
        response = await request
        if isinstance(response, dict):
            return response
        events = []
        async for chunk in response.body_iterator:
            for line in (chunk.decode() if isinstance(chunk, bytes) else chunk).splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
        await self.settle()
        return events

    async def settle(self):
        """生成任务在送出 done 后才收尾；测试结束前等它们真正结束。"""
        current = asyncio.current_task()
        for _ in range(5):
            pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            if not pending:
                return
            await asyncio.wait(pending, timeout=5)

    async def replies(self, room):
        async with self.database.get_db() as db:
            return await (await db.execute(
                "SELECT id, sender, content FROM chatroom_messages WHERE room_id=? AND sender NOT IN ('user','system') "
                "ORDER BY seq", (room,))).fetchall()

    def frame(self, actor, index=-1):
        return [f for f in self.frames if f["actor"] == actor][index]


class OrchestrationTests(GroupBase):
    async def test_unmentioned_turns_take_two_in_room_order_and_rotate(self):
        for text in ("大家早", "今天吃什么", "晚安"):
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content=text)))
        self.assertEqual([row[1] for row in await self.replies("A")],
                         [r.PRIMARY, r.COMPANION, r.COMPANION, GUEST, GUEST, TWIN])
        # 三条可区分的线路；两位新居民共用一条线路，但各自只带自己的人格。
        self.assertEqual({f["actor"]: f["model"] for f in self.frames},
                         {r.PRIMARY: "red", r.COMPANION: "blue", GUEST: "api-red", TWIN: "api-red"})
        self.assertIn("小满的人格", self.frame(GUEST)["prompt"])
        self.assertNotIn("小麦的人格", self.frame(GUEST)["prompt"])
        self.assertIn("小麦的人格", self.frame(TWIN)["prompt"])
        self.assertNotIn("小满的人格", self.frame(TWIN)["prompt"])
        # 扩员房里每一位（含原两人）的线路调用都不附带本机设备状态。
        self.assertTrue(all(f["kwargs"].get("include_device_context") is False for f in self.frames))

    async def test_mentions_pick_named_members_and_shared_names_answer_together(self):
        await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小麦 @甲 你们先后来")))
        self.assertEqual([row[1] for row in await self.replies("A")], [TWIN, r.PRIMARY])
        same_name = [{**REGISTERED[0]}, {**REGISTERED[1], "name": "小满"}]
        self.register(same_name)
        r.reload_directory()
        await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 你们好")))
        self.assertEqual([row[1] for row in await self.replies("A")][2:], [GUEST, TWIN])
        with patch.object(self.cr, "load_chatroom_config", lambda: {**SETTINGS, "reply_order": "manual"}):
            # 非 legacy_scene 扩员群聊已收起回复顺序与手动按钮，不受全局 manual 阻断。
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="手动模式不点名")))
            # 传统原两人群聊仍保持 manual 模式不自动回复。
            await self.drain(self.cr.send_message("B", self.cr.MsgSend(content="传统群手动模式不点名")))
        self.assertEqual(len(await self.replies("A")), 6)
        self.assertEqual(await self.replies("B"), [])

    async def test_original_pair_room_keeps_original_order_and_shared_scope(self):
        await self.drain(self.cr.send_message("B", self.cr.MsgSend(content="B房一起聊")))
        self.assertEqual([row[1] for row in await self.replies("B")], [r.PRIMARY, r.COMPANION])
        aion = self.frame(r.PRIMARY)["prompt"]
        for kept in (PERCEPTION, PRIVATE_MEMORY, PRIVATE_TEXT, CUSTOM, "A房加入前的话", "C房原两人都在时"):
            self.assertIn(kept, aion)
        # 跨窗只带本房现有成员当时都在场的群聊：第二槽缺席期间 C 房的话不进 B 房。
        self.assertNotIn("C房缺席期间的话", aion)
        self.assertNotIn("include_device_context", self.frame(r.PRIMARY)["kwargs"])
        self.cacl.assert_awaited()
        self.mcp.assert_awaited()

    async def test_room_missing_a_member_lets_only_present_members_reply(self):
        await self.drain(self.cr.send_message("C", self.cr.MsgSend(content="@乙 你在吗")))
        self.assertEqual([row[1] for row in await self.replies("C")], [r.PRIMARY])
        aion = self.frame(r.PRIMARY)["prompt"]
        # 只剩原成员：沿用原获准范围，也看得到第二槽不在时本房的话。
        self.assertIn(PERCEPTION, aion)
        self.assertIn("C房缺席期间的话", aion)

    async def test_ai_chat_is_capped_and_everyone_speaks_once_per_round(self):
        events = await self.drain(self.cr.trigger_ai_chat("A", self.cr.AiChatTrigger(rounds=99)))
        rounds = [(e["round"], e["total"]) for e in events if e.get("type") == "round_start"]
        cap = group_turns.AI_CHAT_MAX_ROUNDS
        self.assertEqual(rounds, [(n, cap) for n in range(1, cap + 1)])
        order = (r.PRIMARY, r.COMPANION, GUEST, TWIN)
        expected = [order[(start + i) % 4] for start in range(cap) for i in range(4)]
        self.assertEqual([row[1] for row in await self.replies("A")], expected)


class SceneScopeTests(GroupBase):
    async def test_new_resident_context_holds_its_persona_and_the_room_since_joining(self):
        await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 介绍一下自己")))
        guest = self.frame(GUEST)["prompt"]
        self.assertIn("小满的人格：爱折纸", guest)
        self.assertIn("小麦", guest)
        for leaked in ("甲的人格原文", "乙的人格原文", "读者的私人资料", "甲的系统提示", CUSTOM, PERCEPTION,
                       PRIVATE_MEMORY, PRIVATE_TEXT, "A房加入前的话", "B房旧话", "C房", "小麦的人格", GUEST, TWIN):
            self.assertNotIn(leaked, guest)
        self.cacl.assert_not_awaited()
        self.shared.assert_not_awaited()
        self.mcp.assert_not_awaited()

    async def test_original_two_in_an_expanded_room_lose_cross_window_and_perception(self):
        await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 先说")))
        await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@甲 你也说说")))
        aion = self.frame(r.PRIMARY)["prompt"]
        self.assertIn("甲的人格原文", aion)
        # 老成员仍记得本房历史，新居民的发言按目录名署名。
        self.assertIn("A房加入前的话", aion)
        self.assertIn("小满", aion)
        for leaked in (PERCEPTION, PRIVATE_MEMORY, PRIVATE_TEXT, "B房旧话", "C房", GUEST):
            self.assertNotIn(leaked, aion)
        self.cacl.assert_not_awaited()
        self.mcp.assert_not_awaited()

    async def test_actions_in_scene_replies_are_stripped_not_executed(self):
        self.script[GUEST] = "好呀[MEMORY:秘密][转账给甲：5元][悄悄话：只给你][HOME:开灯][CAM_CHECK][小组件:天气]"
        self.script[r.PRIMARY] = "我也来[MEMORY:甲在扩员房想记的事][转账：3元]"
        with patch.object(self.cr, "_process_chatroom_commands", AsyncMock(side_effect=AssertionError("不应执行动作"))):
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 @甲 来")))
        self.assertEqual([(row[1], row[2]) for row in await self.replies("A")],
                         [(GUEST, "好呀"), (r.PRIMARY, "我也来")])
        async with self.database.get_db() as db:
            for table in ("memories", "bookkeeping"):
                with self.subTest(table=table):
                    self.assertEqual((0,), await (await db.execute(f"SELECT COUNT(*) FROM {table}")).fetchone())
            notes = await (await db.execute("SELECT scope, content FROM chatroom_memories")).fetchall()
        # 新居民只开放记下自己的事（2C）：小满那条进了她自己的记忆；其他动作、甲在扩员房里的记忆都不执行。
        self.assertEqual([tuple(row) for row in notes], [(GUEST, "秘密")])

    async def test_ambient_voice_does_not_enter_an_expanded_room(self):
        with patch.object(self.cr, "load_chatroom_config", lambda: {**SETTINGS, "ambient_voice_enabled": True}), \
             patch.object(self.cr, "_judge_ambient_voice", AsyncMock(side_effect=AssertionError("不应判断"))):
            result = await self.cr.ambient_voice_evaluate(
                "A", self.cr.AmbientVoiceEvaluate(transcript="客厅里有人在说话", forced=True))
        self.assertEqual(result.get("skipped"), "scene_restricted")
        self.assertEqual(self.frames, [])


class EntryPointTests(GroupBase):
    async def test_single_reply_regenerate_and_edit_resend_accept_current_members(self):
        await self.say("A", "user", "待改写", "edit-me")
        await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=GUEST.upper())))
        first = await self.replies("A")
        self.assertEqual([row[1] for row in first], [GUEST])
        self.assertRegex(first[0][0], r"^cm_\d+_r[0-9a-f]{12}$")
        await self.drain(self.cr.regenerate_chatroom_message(first[0][0], self.cr.MsgRegenerate()))
        second = await self.replies("A")
        self.assertEqual([row[1] for row in second], [GUEST])
        self.assertNotEqual(second[0][0], first[0][0])
        await self.drain(self.cr.edit_resend_chatroom_message("edit-me", self.cr.MsgEditResend(content="@小麦 改写后")))
        self.assertEqual([row[1] for row in await self.replies("A")], [TWIN])
        self.assertIn("error", await self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker="aion-x")))

    async def test_same_instant_replies_get_distinct_ids_and_stable_stream_events(self):
        with patch.object(self.cr.time, "time", return_value=1_800_000_000.0):
            events = await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 @小麦 同时说")))
        rows = await self.replies("A")
        self.assertEqual([row[1] for row in rows], [GUEST, TWIN])
        self.assertEqual(len({row[0] for row in rows}), 2)
        self.assertTrue(all(row[0].startswith("cm_1800000000000_r") for row in rows))
        started = {e["sender"]: e["id"] for e in events if e.get("type") == "resident_start"}
        self.assertEqual(started, {row[1]: row[0] for row in rows})
        chunks = [e for e in events if e.get("type") == "resident_chunk"]
        self.assertTrue(chunks)
        self.assertTrue(all(e["message_id"] == started[e["sender"]] for e in chunks))
        done = {e["sender"]: e["message"]["id"] for e in events if e.get("type") == "resident_done"}
        self.assertEqual(done, started)
        # 旧客户端仍按原事件名接原两人的流，不受新事件影响。
        self.assertFalse([e for e in events if str(e.get("type", "")).startswith(("aion_", "connor_"))])

    async def test_catch_up_after_disconnect_returns_missed_messages_with_stable_senders(self):
        listed = await self.cr.list_messages("A", limit=50, before=None, before_id=None, after=None, after_id=None)
        last = listed[-1]
        events = await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 @小麦 补读测试")))
        missed = await self.cr.list_messages("A", limit=50, before=None, before_id=None,
                                             after=last["created_at"], after_id=last["id"])
        self.assertEqual([m["sender"] for m in missed], ["user", GUEST, TWIN])
        started = {e["sender"]: e["id"] for e in events if e.get("type") == "resident_start"}
        self.assertEqual(started, {m["sender"]: m["id"] for m in missed if m["sender"] != "user"})

    async def test_stop_keeps_partials_only_while_members_are_unchanged(self):
        from generation_control import Generation, GenerationQueue, cancel_generation
        async with self.database.get_db() as db:
            version = (await scenes.roster(db, "A")).version

        async def stop(gen_id, *, before_stop=None):
            async def work():
                queue = GenerationQueue()
                for sender, part in ((GUEST, "g-" + gen_id), (TWIN, "t-" + gen_id)):
                    await queue.put({"type": "resident_start", "id": part, "sender": sender, "roster_version": version})
                for sender, part in ((GUEST, "g-" + gen_id), (TWIN, "t-" + gen_id)):
                    await queue.put({"type": "resident_chunk", "content": f"{sender[:4]}的半截",
                                     "sender": sender, "message_id": part})
                await asyncio.Event().wait()

            Generation("chatroom", "A", gen_id, self.cr._save_cancelled_reply).start(work())
            await asyncio.sleep(0)
            if before_stop:
                await before_stop()
            await cancel_generation("chatroom", "A", gen_id)
            await self.settle()

        await stop("one")
        self.assertEqual([(row[0], row[1]) for row in await self.replies("A")],
                         [("g-one", GUEST), ("t-one", TWIN)])
        await stop("two", before_stop=lambda: self.change(scenes.leave, "A", TWIN))
        # 停止时成员已变：这一轮所有半截都不保存，离开者的更不会以原身份落库。
        self.assertEqual([row[0] for row in await self.replies("A")], ["g-one", "t-one"])


class RouteAndRevocationTests(GroupBase):
    async def test_scene_override_wins_and_invalid_routes_fail_without_fallback(self):
        await self.set_model("A", GUEST, "api-blue")
        await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=GUEST)))
        self.assertEqual(self.frame(GUEST)["model"], "api-blue")
        for bad in ("不存在的线路", "agy-hidden", "coding-x"):
            with self.subTest(route=bad):
                await self.set_model("A", GUEST, bad)
                before = len(self.frames)
                events = await self.drain(self.cr.send_message("A", self.cr.MsgSend(content=f"@小满 @甲 {bad}")))
                # 小满这一轮显式失败，不改用自己的绑定或缺省线路；甲照常回复。
                self.assertEqual([f["actor"] for f in self.frames[before:]], [r.PRIMARY])
                failed = [e for e in events if e.get("type") == "resident_failed"]
                self.assertEqual([e["sender"] for e in failed], [GUEST])
                self.assertIn("线路不可用", failed[0]["content"])

    async def test_leave_restart_and_deactivation_stop_speaking_but_keep_history(self):
        await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=TWIN)))
        twin_reply = (await self.replies("A"))[-1][0]
        await self.change(scenes.leave, "A", TWIN)
        self.assertIn("error", await self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=TWIN)))
        with self.assertRaises(r.IdentityError):
            await self.cr.regenerate_chatroom_message(twin_reply, self.cr.MsgRegenerate())
        # 模拟重启：目录重新从登记文件读取（小麦已停用），进程内的轮换与工作记忆都清空。
        self.register([REGISTERED[0], {**REGISTERED[1], "active": False}])
        r.reload_directory()
        group_turns.reset()
        self.cr.native_working_memory.clear()
        await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="重启后还有谁在")))
        self.assertEqual([row[1] for row in await self.replies("A")][1:], [r.PRIMARY, r.COMPANION])
        await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=GUEST)))
        guest = self.frame(GUEST)["prompt"]
        # 停用者的旧发言仍按原名署名、照常可读；群聊说明里已不再列出她。
        self.assertIn("小麦", guest)
        self.assertNotIn(TWIN, guest)
        self.assertNotIn("小麦", next(line for line in guest.splitlines() if "位参与者" in line))
        listed = await self.cr.list_messages("A", limit=50, before=None, before_id=None, after=None, after_id=None)
        self.assertIn(TWIN, [m["sender"] for m in listed])


if __name__ == "__main__":
    unittest.main()
