"""Riverfold 群聊体验升级综合测试：自由组局、发言模式、匿名（含知本人）、篇幅与背景、滚动压缩与各自整理记忆。"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import group_anonymous
import group_memory_reflect
import group_room_options
import group_turns
import resident_scenes as scenes
import residents as r
from fastapi import HTTPException

GUEST = "6c1f4f3e-9d5c-4c4e-8f43-6f4f1c1b2a77"
TWIN = "6c7e2c1a-0f3d-4b8e-9a6c-2d4e6f8a0b1c"
WORLD = dict(
    ai_name="岚", user_name="知", ai_persona="岚的人格：严谨会核查数字",
    user_persona="知喜欢喝热茶", system_prompt="岚的系统提示", system_prompt_enabled=True,
)
SETTINGS = dict(connor_name="Lumi", aion_model="api-aion", connor_model="api-lumi", reply_order="aion")
ROUTES = {
    "api-aion": {"provider": "deepseek", "model": "aion-m"},
    "api-lumi": {"provider": "minimax", "model": "lumi-m"},
    "api-guest": {"provider": "deepseek", "model": "guest-m"},
    "api-twin": {"provider": "minimax", "model": "twin-m"},
}
REGISTERED = [
    {"id": GUEST, "name": "小满", "persona": "小满的人格：爱折纸和观察生活", "route": "api-guest"},
    {"id": TWIN, "name": "小麦", "persona": "小麦的人格：爱看海爱讲冷笑话", "route": "api-twin"},
]


class GroupUpgradeTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        import chatroom
        import config
        import context_builder
        import database
        import window_toc
        from routes import chatroom as cr

        self.cr = cr
        self.chatroom = chatroom
        self.database = database
        self.window_toc = window_toc
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        db_path = self.root / "chat.db"
        for module, key, value in (
            (config, "DATA_DIR", self.root),
            (config, "DB_PATH", db_path),
            (database, "DB_PATH", db_path),
        ):
            self.enterContext(patch.object(module, key, value))
        assert all(Path(p).resolve().is_relative_to(self.root)
                   for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))

        (self.root / r.DIRECTORY_FILE).write_text(
            json.dumps({"residents": REGISTERED}, ensure_ascii=False), encoding="utf-8",
        )
        self.enterContext(patch.object(r, "DIRECTORY", r.DIRECTORY))
        r.reload_directory()
        self.enterContext(patch.dict(config.MODELS, ROUTES))
        group_turns.reset()
        self.addCleanup(group_turns.reset)

        self.frames = []
        self.script = {}

        async def provider(messages, model, meta=None, *args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            self.frames.append({
                "actor": actor,
                "model": model,
                "meta": dict(meta or {}),
                "messages": json.loads(json.dumps(messages)),
                "prompt": "\n".join(str(m.get("content") or "") for m in messages),
            })
            val = self.script.get(actor)
            if callable(val):
                val = val(messages, model, meta)
            if isinstance(val, Exception):
                raise val
            if isinstance(val, list):
                yield val.pop(0)
            else:
                yield val or f"{actor}-reply-{len(self.frames)}"

        for target, name, value in (
            (cr, "stream_ai", provider),
            (cr, "load_chatroom_config", lambda: SETTINGS),
            (chatroom, "load_chatroom_config", lambda: SETTINGS),
            (chatroom, "load_worldbook", lambda: WORLD),
            (context_builder, "load_worldbook", lambda: WORLD),
            (window_toc, "load_worldbook", lambda: WORLD),
            (chatroom, "load_codex_custom_instructions", lambda: ""),
            (chatroom, "_read_connor_persona", lambda: "Lumi的人格：爱吐槽岚又做会议纪要"),
            (chatroom, "build_context_segments", AsyncMock(return_value=[])),
            (chatroom, "build_memory_blocks", AsyncMock(return_value={"runtime_block": "", "memory_block": ""})),
            (chatroom, "append_now_playing_state", AsyncMock()),
            (chatroom, "get_embedding", AsyncMock(return_value=None)),
            (group_memory_reflect, "get_embedding", AsyncMock(return_value=None)),
            (cr, "resolve_model_transport_mode", lambda *a, **k: "buffered"),
            (cr.cam, "reset_patrol_timer", lambda *a: None),
            (cr.manager, "broadcast", AsyncMock()),
            (cr, "record_chatroom_active", AsyncMock()),
            (window_toc, "schedule_check", MagicMock()),
            (cr.cacl, "room", AsyncMock()),
            (cr, "add_shared_post", AsyncMock()),
            (cr, "_maybe_inject_room_mcp_context", AsyncMock(return_value=False)),
        ):
            self.enterContext(patch.object(target, name, value))
        await database.init_db()

    async def drain(self, request):
        response = await request
        if isinstance(response, dict):
            return response
        events = []
        async for chunk in response.body_iterator:
            for line in (chunk.decode() if isinstance(chunk, bytes) else chunk).splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
        current = asyncio.current_task()
        for _ in range(5):
            pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            if not pending:
                break
            await asyncio.wait(pending, timeout=5)
        return events

    async def db_replies(self, room_id: str):
        async with self.database.get_db() as db:
            return await (await db.execute(
                "SELECT id, sender, content, seq FROM chatroom_messages "
                "WHERE room_id=? AND sender NOT IN ('user','system') ORDER BY seq",
                (room_id,),
            )).fetchall()


class FreeGroupingAndMembersTests(GroupUpgradeTestBase):
    async def test_create_custom_group_and_manage_members(self):
        created = await self.cr.create_room(self.cr.RoomCreate(
            title="海边茶话会",
            type="group",
            members=[r.PRIMARY, GUEST],
            speak_mode="all_turn",
            length_preset="chat",
            scene_context="今晚聊聊海边生活",
        ))
        room_id = created["id"]
        self.assertEqual([m["id"] for m in created["members"]], ["user", r.PRIMARY, GUEST])
        self.assertEqual(created["group_options"]["speak_mode"], "all_turn")
        self.assertEqual(created["group_options"]["length_preset"], "chat")
        self.assertEqual(created["group_options"]["scene_context"], "今晚聊聊海边生活")

        # 动态拉入新居民与修改房内线路覆盖
        added = await self.cr.add_room_member(room_id, self.cr.MemberAdd(member_id=TWIN))
        self.assertEqual([m["id"] for m in added["members"]], [r.PRIMARY, GUEST, TWIN])

        patched = await self.cr.update_room_member_override(
            room_id, GUEST, self.cr.MemberOverrideUpdate(model="api-twin"),
        )
        guest_entry = next(m for m in patched["members"] if m["id"] == GUEST)
        self.assertEqual(guest_entry["model"], "api-twin")

        # 动态移除成员；拒绝移除最后一位居民或用户本人
        removed = await self.cr.remove_room_member(room_id, TWIN)
        self.assertEqual([m["id"] for m in removed["members"]], [r.PRIMARY, GUEST])
        await self.cr.remove_room_member(room_id, GUEST)
        with self.assertRaises(HTTPException):
            await self.cr.remove_room_member(room_id, r.PRIMARY)
        with self.assertRaises(HTTPException):
            await self.cr.remove_room_member(room_id, "user")

        # 重启后配置仍从磁盘持久恢复
        loaded = group_room_options.get_room_options(room_id)
        self.assertEqual(loaded["speak_mode"], "all_turn")
        self.assertEqual(loaded["length_preset"], "chat")
        self.assertEqual(loaded["scene_context"], "今晚聊聊海边生活")


class SpeakModesLengthAndBackgroundTests(GroupUpgradeTestBase):
    async def test_all_turn_rotates_start_and_later_speakers_see_earlier_replies(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="四人群", type="group",
            members=[r.PRIMARY, r.COMPANION, GUEST, TWIN],
            speak_mode="all_turn", length_preset="discuss",
            scene_context="讨论 AI 居民未来的生活方式",
        ))
        rid = room["id"]
        self.script = {
            r.PRIMARY: ["岚第一轮观点", "岚第二轮观点"],
            r.COMPANION: ["Lumi第一轮观点", "Lumi第二轮观点"],
            GUEST: ["小满第一轮观点", "小满第二轮观点"],
            TWIN: ["小麦第一轮观点", "小麦第二轮观点"],
        }
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="第一轮聊聊")))
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="第二轮继续")))

        rows = await self.db_replies(rid)
        self.assertEqual(
            [row[1] for row in rows],
            [r.PRIMARY, r.COMPANION, GUEST, TWIN, r.COMPANION, GUEST, TWIN, r.PRIMARY],
        )
        # 第一轮最后一位小麦应看到前面三位刚说的话，同时带入篇幅与背景说明
        twin_r1 = [f for f in self.frames if f["actor"] == TWIN][0]["prompt"]
        self.assertIn("岚第一轮观点", twin_r1)
        self.assertIn("Lumi第一轮观点", twin_r1)
        self.assertIn("小满第一轮观点", twin_r1)
        self.assertIn("讨论 AI 居民未来的生活方式", twin_r1)
        self.assertIn("100–300 字", twin_r1)

    async def test_independent_mode_isolates_context_and_survives_partial_failure(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="独立作答房", type="group",
            members=[r.PRIMARY, r.COMPANION, GUEST],
            speak_mode="independent", length_preset="chat",
        ))
        rid = room["id"]
        self.script = {
            r.PRIMARY: "岚的独立答案-ALPHA",
            r.COMPANION: RuntimeError("模拟 Lumi 线路临时超时"),
            GUEST: "小满的独立答案-GAMMA",
        }
        events = await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="各自独立给个方案")))

        # 两位成功的居民互不可见对方本轮答案
        aion_prompt = next(f["prompt"] for f in self.frames if f["actor"] == r.PRIMARY)
        guest_prompt = next(f["prompt"] for f in self.frames if f["actor"] == GUEST)
        self.assertNotIn("小满的独立答案-GAMMA", aion_prompt)
        self.assertNotIn("岚的独立答案-ALPHA", guest_prompt)
        self.assertIn("独立作答模式", aion_prompt)
        self.assertIn("30–100 字", aion_prompt)
        # 独立作答强制一次性干净会话
        self.assertTrue(all(f["meta"].get("_ephemeral_session") is True for f in self.frames))

        # 事件流包含 independent_start -> independent_progress -> independent_reveal，且中途不泄露可见文本 chunk
        types = [e.get("type") for e in events]
        self.assertIn("independent_start", types)
        self.assertIn("independent_progress", types)
        self.assertIn("independent_reveal", types)
        self.assertFalse(any(t.endswith("_chunk") for t in types))

        reveal = next(e for e in events if e.get("type") == "independent_reveal")
        self.assertEqual(reveal["count"], 2)
        self.assertEqual(reveal["failed"], 1)

        # Lumi 失败不影响岚与小满已成功保存的答案
        saved = await self.db_replies(rid)
        saved_texts = {row[1]: row[2] for row in saved}
        self.assertEqual(saved_texts.get(r.PRIMARY), "岚的独立答案-ALPHA")
        self.assertEqual(saved_texts.get(GUEST), "小满的独立答案-GAMMA")

    async def test_pass_reply_skips_saving_without_error(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="闲聊略过测试", type="group",
            members=[r.PRIMARY, GUEST],
            speak_mode="all_turn", length_preset="chat",
        ))
        rid = room["id"]
        self.script = {r.PRIMARY: "我来说两句", GUEST: "[PASS]"}
        events = await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="随便聊聊")))
        saved = await self.db_replies(rid)
        self.assertEqual([(row[1], row[2]) for row in saved], [(r.PRIMARY, "我来说两句")])
        self.assertTrue(any(e.get("type") == "resident_skipped" and e.get("reason") == "pass" for e in events))


class AnonymousModeTests(GroupUpgradeTestBase):
    async def test_anonymous_includes_user_prevents_metadata_leaks_and_reveals(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="匿名盲测房", type="group",
            members=[r.PRIMARY, r.COMPANION, GUEST],
            speak_mode="all_turn",
        ))
        rid = room["id"]

        started = await self.cr.start_room_anonymous(rid)
        self.assertTrue(started["ok"])
        self.assertTrue(started["anonymous"]["active"])
        self.assertTrue(started["anonymous"]["self_alias"].startswith("匿名"))
        self.assertEqual(len(started["anonymous"]["participant_aliases"]), 4)
        # 前端公共状态不暴露真实成员到代号的映射表
        self.assertNotIn("aliases", started["anonymous"])

        # 匿名中途拉入第四位成员，应自动分配未用代号且不打乱已有代号
        raw_before = group_room_options.get_room_options(rid)["anonymous"]["aliases"]
        await self.cr.add_room_member(rid, self.cr.MemberAdd(member_id=TWIN))
        raw_after = group_room_options.get_room_options(rid)["anonymous"]["aliases"]
        for k, v in raw_before.items():
            self.assertEqual(raw_after[k], v)
        self.assertIn(TWIN, raw_after)
        self.assertEqual(len(set(raw_after.values())), 5)

        self.script = {
            r.PRIMARY: "匿名观点一",
            r.COMPANION: "匿名观点二",
            GUEST: "匿名观点三",
            TWIN: "匿名观点四",
        }
        events = await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="我觉得匿名讨论挺有意思")))

        # 1) 检查模型实际收到的上下文：严禁出现“当前用户消息”或把知标成用户，且其他参与者全部匿名
        user_alias = raw_after["user"]
        for frame in self.frames:
            prompt = frame["prompt"]
            self.assertIn("[群聊说明 - 匿名讨论]", prompt)
            self.assertNotIn("当前用户消息", prompt)
            self.assertIn(f"匿名发言 - {user_alias}：我觉得匿名讨论挺有意思", prompt)
            self.assertNotIn(f"历史消息 - 知：", prompt)
            self.assertNotIn("参与者：用户（知）", prompt)
            self.assertTrue(frame["meta"].get("_ephemeral_session") is True)
            # 每位居民仍保留自身人格
            if frame["actor"] == r.PRIMARY:
                self.assertIn("岚的人格：严谨会核查数字", prompt)
            elif frame["actor"] == r.COMPANION:
                self.assertIn("Lumi的人格", prompt)
            elif frame["actor"] == GUEST:
                self.assertIn("小满的人格", prompt)

        # 2) 检查前端 SSE 与 /messages 投影均已掩码，但数据库底层保留真实 sender
        self.assertFalse(any(e.get("type", "").startswith(("aion_", "connor_")) for e in events))
        for e in events:
            if e.get("type") == "debug":
                self.assertNotIn("model_key", e.get("debug") or {})
        listed = await self.cr.list_messages(rid, limit=50, before=None, before_id=None, after=None, after_id=None)
        ai_listed = [m for m in listed if m["sender"] not in ("user", "system")]
        self.assertEqual(len(ai_listed), 4)
        self.assertTrue(all(m["sender"].startswith("anon:匿名") and m.get("anonymous_masked") for m in ai_listed))
        user_listed = next(m for m in listed if m["sender"] == "user")
        self.assertEqual(user_listed.get("anonymous_alias"), user_alias)

        db_rows = await self.db_replies(rid)
        self.assertEqual({row[1] for row in db_rows}, {r.PRIMARY, r.COMPANION, GUEST, TWIN})

        # 3) 揭晓真实身份后，/messages 恢复真实 sender 且带历史曾匿名标记
        revealed = await self.cr.reveal_room_anonymous(rid)
        self.assertTrue(revealed["ok"])
        self.assertIn("匿名讨论已揭晓", revealed["summary"])
        listed_after = await self.cr.list_messages(rid, limit=50, before=None, before_id=None, after=None, after_id=None)
        ai_after = [m for m in listed_after if m["sender"] not in ("user", "system")]
        self.assertEqual({m["sender"] for m in ai_after}, {r.PRIMARY, r.COMPANION, GUEST, TWIN})
        self.assertTrue(all(m.get("revealed_anonymous_alias", "").startswith("匿名") for m in ai_after))


class RollingCompressionAndReflectionTests(GroupUpgradeTestBase):
    async def test_expanded_room_chapter_reaches_provider_except_in_anonymous_mode(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="章节测试", type="group", members=[r.PRIMARY, r.COMPANION, GUEST], speak_mode="all_turn",
        ))
        rid = room["id"]
        async with self.database.get_db() as db:
            await db.execute("UPDATE chatroom_rooms SET context_minutes=1 WHERE id=?", (rid,))
            await db.commit()
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="出行计划")))
        chapter = dict(start_idx=1, end_idx=3, title="约定", summary="集合点代号白桦")
        with patch.object(self.window_toc, "_call_toc_model", AsyncMock(return_value=json.dumps({"chapters": [chapter]}))):
            result = await self.window_toc.process_scope_incremental("chatroom", rid, keep_recent=1, force=True)
        self.assertEqual(result.get("processed_messages"), 3, result)
        for anonymous in (False, True):
            if anonymous:
                await self.cr.start_room_anonymous(rid)
            self.frames.clear()
            await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="匿名提问" if anonymous else "集合地点")))
            self.assertEqual({f["actor"] for f in self.frames}, {r.PRIMARY, r.COMPANION, GUEST})
            for frame in self.frames:
                self.assertEqual(frame["prompt"].count("集合点代号白桦"), 0 if anonymous else 1)
                self.assertTrue(frame["meta"]["_ephemeral_session"])

    async def test_toc_speaker_names_anonymous_pause_and_per_resident_reflection(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="威尼斯悬疑夜", type="group",
            members=[r.PRIMARY, r.COMPANION],
            scene_context="今晚是一场发生在十九世纪威尼斯的悬疑故事",
        ))
        rid = room["id"]

        # 1) window_toc 说话人映射应包含新居民名字
        name_map = self.window_toc._speaker_name_map()
        self.assertEqual(name_map.get(GUEST), "小满")

        # 2) 先由原两人聊一轮（早于小满加入）
        self.script = {r.PRIMARY: "岚在早期的密谈", r.COMPANION: "Lumi在早期的密谈"}
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="先聊点只有我们在的事")))

        # 拉入小满后，再聊一轮角色扮演
        await self.cr.add_room_member(rid, self.cr.MemberAdd(member_id=GUEST))
        self.script = {
            r.PRIMARY: "岚扮演侦探核对了码头账本",
            r.COMPANION: "Lumi吐槽岚在威尼斯还要写纪要",
            GUEST: "小满在运河边折了纸船当线索",
        }
        group_room_options.update_room_options(rid, speak_mode="all_turn")
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="案发当晚大家都在哪")))

        # 3) 各自整理记忆：
        # - 岚生成自己的记忆进 memories 表
        # - Lumi 判断不用记下（空数组），但登记覆盖
        # - 小满第一遍模拟线路失败，不应影响岚与 Lumi 成功提交；第二遍仅重试小满成功进 chatroom_memories(scope=GUEST)
        captured_prompts = {}
        fail_guest_once = {"flag": True}

        async def mock_reflect_model(route, prompt):
            if "你是岚" in prompt:
                captured_prompts[r.PRIMARY] = prompt
                mids = [line.split("[id=")[1].split("]")[0] for line in prompt.splitlines() if "[id=chatroom:" in line]
                return json.dumps({
                    "memories": [{
                        "content": "2026-12-24，在威尼斯悬疑角色扮演游戏中，岚扮演侦探核对了码头账本。",
                        "type": "daily",
                        "keywords": ["2026-12-24", "威尼斯", "角色扮演"],
                        "importance": 0.45,
                        "unresolved": False,
                        "source_message_ids": mids[-2:],
                    }]
                }, ensure_ascii=False)
            if "你是Lumi" in prompt:
                captured_prompts[r.COMPANION] = prompt
                return json.dumps({"memories": []}, ensure_ascii=False)
            if "你是小满" in prompt:
                captured_prompts[GUEST] = prompt
                if fail_guest_once["flag"]:
                    fail_guest_once["flag"] = False
                    raise RuntimeError("小满线路临时超时")
                mids = [line.split("[id=")[1].split("]")[0] for line in prompt.splitlines() if "[id=chatroom:" in line]
                return json.dumps({
                    "memories": [{
                        "content": "2026-12-24，在威尼斯角色扮演里，小满用纸船线索和大家互动得很开心。",
                        "type": "daily",
                        "keywords": ["2026-12-24", "威尼斯", "纸船"],
                        "importance": 0.5,
                        "unresolved": False,
                        "source_message_ids": mids[-2:],
                    }]
                }, ensure_ascii=False)
            raise AssertionError(f"unexpected prompt: {prompt[:80]}")

        res1 = await group_memory_reflect.reflect_room_memories(rid, call_model=mock_reflect_model)
        self.assertFalse(res1["ok"])
        self.assertTrue(res1["partial_failure"])
        self.assertEqual(res1["failed_actors"], [GUEST])
        self.assertEqual(res1["results"][r.PRIMARY]["status"], "saved")
        self.assertEqual(res1["results"][r.PRIMARY]["created"], 1)
        self.assertEqual(res1["results"][r.COMPANION]["status"], "none_worth_keeping")
        self.assertEqual(res1["results"][GUEST]["status"], "failed")

        # 小满的提示词严格不能包含加入前的消息，且应包含角色扮演语境提醒
        self.assertNotIn("岚在早期的密谈", captured_prompts[GUEST])
        self.assertNotIn("先聊点只有我们在的事", captured_prompts[GUEST])
        self.assertIn("小满在运河边折了纸船当线索", captured_prompts[GUEST])
        self.assertIn("角色扮演", captured_prompts[GUEST])

        # 仅重试失败者（或再次全量触发都不会重复生成岚与 Lumi 的记忆）
        res2 = await group_memory_reflect.reflect_room_memories(rid, call_model=mock_reflect_model)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["results"][r.PRIMARY]["status"], "skipped")
        self.assertEqual(res2["results"][r.COMPANION]["status"], "skipped")
        self.assertEqual(res2["results"][GUEST]["status"], "saved")
        self.assertEqual(res2["results"][GUEST]["created"], 1)

        # 验证三方记忆库归属准确无串库
        async with self.database.get_db() as db:
            aion_mems = await (await db.execute("SELECT content FROM memories")).fetchall()
            lumi_mems = await (await db.execute(
                "SELECT content FROM chatroom_memories WHERE scope=?", (r.COMPANION,)
            )).fetchall()
            guest_mems = await (await db.execute(
                "SELECT content FROM chatroom_memories WHERE scope=?", (GUEST,)
            )).fetchall()
        self.assertEqual(len(aion_mems), 1)
        self.assertIn("威尼斯悬疑角色扮演", aion_mems[0][0])
        self.assertEqual(len(lumi_mems), 0)
        self.assertEqual(len(guest_mems), 1)
        self.assertIn("纸船线索", guest_mems[0][0])

        # 4) 匿名期间 window_toc 暂停抓取匿名新消息，且未揭晓时整理记忆保持匿名代号不泄密
        await self.cr.start_room_anonymous(rid)
        anon_aliases = group_room_options.get_room_options(rid)["anonymous"]["aliases"]
        self.script = {r.PRIMARY: "匿名测试话", r.COMPANION: "匿名测试二", GUEST: "匿名测试三"}
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="匿名下说一句")))
        async with self.database.get_db() as db:
            toc_msgs = await self.window_toc._fetch_scope_messages(db, "chatroom", rid)
        self.assertFalse(any("匿名下说一句" in m["content"] for m in toc_msgs))

        anon_prompts = {}

        async def mock_anon_reflect(route, prompt):
            anon_prompts[route] = prompt
            return json.dumps({"memories": []}, ensure_ascii=False)

        # 未揭晓的匿名发言先不整理（不调用模型、不登记覆盖），揭晓后按真实身份整理
        anon_res = await group_memory_reflect.reflect_room_memories(rid, actors=[GUEST], call_model=mock_anon_reflect)
        self.assertTrue(anon_res["ok"])
        self.assertEqual(anon_prompts, {})
        await self.cr.reveal_room_anonymous(rid)
        await group_memory_reflect.reflect_room_memories(rid, actors=[GUEST], call_model=mock_anon_reflect)
        guest_prompt = next(iter(anon_prompts.values()))
        self.assertIn("知: 匿名下说一句", guest_prompt)
        self.assertNotIn(f"{anon_aliases['user']}: 匿名下说一句", guest_prompt)


class GroupPermissionsSettingsAndManualModeTests(GroupUpgradeTestBase):
    async def test_legacy_scene_projection_and_settings_isolation_for_non_legacy_rooms(self):
        import config
        extra_routes = {
            "native-302": {"provider": "302.ai", "model": "claude-native"},
            "agy-hidden": {"provider": "antigravity_cli", "model": "hidden"},
        }
        self.enterContext(patch.dict(config.MODELS, extra_routes))

        legacy_group = await self.cr.create_room(self.cr.RoomCreate(
            title="原两人群", type="group", members=[r.PRIMARY, r.COMPANION],
        ))
        expanded_group = await self.cr.create_room(self.cr.RoomCreate(
            title="扩员群", type="group", members=[r.PRIMARY, r.COMPANION, GUEST],
        ))
        pure_new_group = await self.cr.create_room(self.cr.RoomCreate(
            title="纯新居民群", type="group", members=[GUEST, TWIN],
        ))
        direct_new = await self.cr.create_room(self.cr.RoomCreate(
            title="小满单聊", type=scenes.DIRECT, resident=GUEST,
        ))
        direct_lumi = await self.cr.create_room(self.cr.RoomCreate(
            title="Lumi 单聊", type=scenes.DIRECT,
        ))

        self.assertTrue(legacy_group["legacy_scene"])
        self.assertEqual(legacy_group["resident_effort_routes"], [])
        self.assertFalse(expanded_group["legacy_scene"])
        self.assertEqual(expanded_group["resident_effort_routes"], ["api-aion", "api-lumi", "api-guest"])
        self.assertFalse(pure_new_group["legacy_scene"])
        self.assertEqual(pure_new_group["resident_effort_routes"], ["api-guest", "api-twin"])
        self.assertFalse(direct_new["legacy_scene"])
        self.assertEqual(direct_new["resident_effort_routes"], ["api-guest"])
        self.assertTrue(direct_lumi["legacy_scene"])
        self.assertEqual(direct_lumi["resident_effort_routes"], [])

        listed = {item["id"]: item for item in await self.cr.list_rooms()}
        self.assertTrue(listed[legacy_group["id"]]["legacy_scene"])
        self.assertFalse(listed[expanded_group["id"]]["legacy_scene"])
        self.assertFalse(listed[pure_new_group["id"]]["legacy_scene"])
        self.assertFalse(listed[direct_new["id"]]["legacy_scene"])

        # 非 legacy_scene 房间调用 PATCH /settings：禁写全局配置、忽略旧 aion_model/connor_model 与跨窗开关，仅保存房间基础设置。
        global_cfg = {
            **SETTINGS,
            "tts_enabled": True,
            "tts_aion_voice": "voice-a",
            "tts_connor_voice": "voice-c",
            "reply_order": "manual",
            "ambient_voice_enabled": False,
        }
        save_cfg = MagicMock()
        with (
            patch.object(self.cr, "load_chatroom_config", lambda: dict(global_cfg)),
            patch.object(self.cr, "save_chatroom_config", save_cfg),
            patch.object(self.cr, "spawn_generation_task", lambda coro: coro.close()),
        ):
            for target_id in (expanded_group["id"], pure_new_group["id"], direct_new["id"]):
                res = await self.cr.patch_room_settings(
                    target_id,
                    self.cr.ChatroomSettingsUpdate(
                        context_limit=45,
                        ai_chat_rounds=3,
                        speak_mode="all_turn",
                        length_preset="discuss",
                        scene_context="保持隔离",
                        aion_model="agy-hidden",
                        connor_model="agy-hidden",
                        include_cross_messages=False,
                        include_peer_dm=False,
                        tts_enabled=False,
                        tts_aion_voice="tampered",
                        tts_connor_voice="tampered",
                        reply_order="connor",
                        ambient_voice_enabled=True,
                    ),
                )
                self.assertEqual(res["room"]["context_limit"], 45)
                self.assertEqual(res["room"]["ai_chat_rounds"], 3)
                self.assertEqual(res["config"]["tts_enabled"], True)
                self.assertEqual(res["config"]["tts_aion_voice"], "voice-a")
                self.assertEqual(res["config"]["reply_order"], "manual")
                self.assertEqual(res["config"]["ambient_voice_enabled"], False)
            save_cfg.assert_not_called()

            # 扩员群里岚与 Lumi 的成员线路覆写未被旧表单的 agy-hidden 污染。
            async with self.database.get_db() as db:
                exp_roster = await scenes.roster(db, expanded_group["id"])
                self.assertEqual(exp_roster.stint(r.PRIMARY).model, "api-aion")
                self.assertEqual(exp_roster.stint(r.COMPANION).model, "api-lumi")
                exp_row = await (await db.execute(
                    "SELECT include_cross_messages, include_peer_dm FROM chatroom_rooms WHERE id=?",
                    (expanded_group["id"],),
                )).fetchone()
                self.assertEqual((exp_row[0], exp_row[1]), (1, 1))

            # 扩员群经成员接口修改岚/Lumi 线路时仍执行隔离准入校验（拒绝 agy-hidden）。
            with self.assertRaises(HTTPException) as ctx_err:
                await self.cr.update_room_member_override(
                    expanded_group["id"], r.PRIMARY, self.cr.MemberOverrideUpdate(model="agy-hidden"),
                )
            self.assertEqual(ctx_err.exception.status_code, 400)

            # 传统原两人群聊仍可正常修改全局配置与成对模型覆盖。
            legacy_res = await self.cr.patch_room_settings(
                legacy_group["id"],
                self.cr.ChatroomSettingsUpdate(
                    context_limit=60,
                    reply_order="connor",
                    tts_enabled=False,
                    aion_model="native-302",
                ),
            )
            self.assertEqual(legacy_res["config"]["reply_order"], "connor")
            self.assertEqual(legacy_res["config"]["tts_enabled"], False)
            save_cfg.assert_called_once()
            async with self.database.get_db() as db:
                leg_roster = await scenes.roster(db, legacy_group["id"])
                self.assertEqual(leg_roster.stint(r.PRIMARY).model, "native-302")

    async def test_manual_reply_order_does_not_block_non_legacy_groups_across_all_speak_modes(self):
        legacy = await self.cr.create_room(self.cr.RoomCreate(
            title="传统群", type="group", members=[r.PRIMARY, r.COMPANION],
        ))
        expanded = await self.cr.create_room(self.cr.RoomCreate(
            title="扩员群", type="group", members=[r.PRIMARY, r.COMPANION, GUEST],
        ))
        pure_new = await self.cr.create_room(self.cr.RoomCreate(
            title="纯新群", type="group", members=[GUEST, TWIN],
        ))
        manual_cfg = {**SETTINGS, "reply_order": "manual"}

        with (
            patch.object(self.cr, "load_chatroom_config", lambda: manual_cfg),
            patch.object(self.chatroom, "load_chatroom_config", lambda: manual_cfg),
        ):
            for mode in ("free", "all_turn", "independent"):
                with self.subTest(speak_mode=mode):
                    group_room_options.update_room_options(legacy["id"], speak_mode=mode)
                    group_room_options.update_room_options(expanded["id"], speak_mode=mode)
                    group_room_options.update_room_options(pure_new["id"], speak_mode=mode)

                    before_leg = len(await self.db_replies(legacy["id"]))
                    before_exp = len(await self.db_replies(expanded["id"]))
                    before_new = len(await self.db_replies(pure_new["id"]))

                    await self.drain(self.cr.send_message(legacy["id"], self.cr.MsgSend(content=f"传统群-{mode}")))
                    await self.drain(self.cr.send_message(expanded["id"], self.cr.MsgSend(content=f"扩员群-{mode}")))
                    await self.drain(self.cr.send_message(pure_new["id"], self.cr.MsgSend(content=f"纯新群-{mode}")))

                    # 传统原两人群在三种发言模式下均保持 manual 不自动回复。
                    self.assertEqual(len(await self.db_replies(legacy["id"])), before_leg)
                    # 扩员群与纯新居民群均正常回复（free 轮换最多 2 位，all_turn/independent 全员回复）。
                    expected_exp = 2 if mode == "free" else 3
                    expected_new = 2
                    self.assertEqual(len(await self.db_replies(expanded["id"])) - before_exp, expected_exp)
                    self.assertEqual(len(await self.db_replies(pure_new["id"])) - before_new, expected_new)

            # 传统群在 manual 模式下显式 @ 仍然可点名回复。
            group_room_options.update_room_options(legacy["id"], speak_mode="free")
            await self.drain(self.cr.send_message(legacy["id"], self.cr.MsgSend(content="@岚 你来说一句")))
            self.assertEqual([row[1] for row in await self.db_replies(legacy["id"])], [r.PRIMARY])

    async def test_effort_routes_refresh_on_member_changes_route_switches_and_reopen(self):
        import config
        self.enterContext(patch.dict(config.MODELS, {
            "native-302": {"provider": "302.ai", "model": "claude-native"},
        }))

        # 1) 传统原两人群 -> 邀请小满变为扩员混合群（岚用 302.AI，小满用普通线路）-> 移出小满回到传统群。
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="动态成员群", type="group", members=[r.PRIMARY, r.COMPANION],
        ))
        rid = room["id"]
        self.assertTrue((await self.cr.get_room_settings(rid))["room"]["legacy_scene"])
        self.assertEqual((await self.cr.get_room_settings(rid))["room"]["resident_effort_routes"], [])

        # 给岚设 302.AI 原生线路
        await self.cr.update_room_member_override(rid, r.PRIMARY, self.cr.MemberOverrideUpdate(model="native-302"))
        # 拉入小满后变为非 legacy_scene，岚的 302.AI 线路与 Lumi/小满的普通线路都进入 resident_effort_routes。
        added = await self.cr.add_room_member(rid, self.cr.MemberAdd(member_id=GUEST))
        self.assertFalse(added["legacy_scene"])
        self.assertEqual(added["resident_effort_routes"], ["native-302", "api-lumi", "api-guest"])
        reopened = await self.cr.get_room_settings(rid)
        self.assertFalse(reopened["room"]["legacy_scene"])
        self.assertEqual(reopened["room"]["resident_effort_routes"], ["native-302", "api-lumi", "api-guest"])

        # 把岚切回普通线路，仅剩普通线路。
        switched = await self.cr.update_room_member_override(rid, r.PRIMARY, self.cr.MemberOverrideUpdate(model="api-aion"))
        self.assertEqual(switched["resident_effort_routes"], ["api-aion", "api-lumi", "api-guest"])
        self.assertEqual(
            (await self.cr.get_room_settings(rid))["room"]["resident_effort_routes"],
            ["api-aion", "api-lumi", "api-guest"],
        )

        # 把小满切到 302.AI 原生线路，重新出现混合线路。
        switched_guest = await self.cr.update_room_member_override(rid, GUEST, self.cr.MemberOverrideUpdate(model="native-302"))
        self.assertEqual(switched_guest["resident_effort_routes"], ["api-aion", "api-lumi", "native-302"])

        # 移出小满回到原两人群：legacy_scene 恢复 True，resident_effort_routes 恢复空列表。
        removed = await self.cr.remove_room_member(rid, GUEST)
        self.assertTrue(removed["legacy_scene"])
        self.assertEqual(removed["resident_effort_routes"], [])
        self.assertTrue((await self.cr.get_room_settings(rid))["room"]["legacy_scene"])

        # 2) 纯新居民群：切换成员与线路均实时刷新。
        pure = await self.cr.create_room(self.cr.RoomCreate(
            title="纯新推理群", type="group", members=[GUEST],
        ))
        pid = pure["id"]
        self.assertEqual((await self.cr.get_room_settings(pid))["room"]["resident_effort_routes"], ["api-guest"])
        add_twin = await self.cr.add_room_member(pid, self.cr.MemberAdd(member_id=TWIN, model="native-302"))
        self.assertEqual(add_twin["resident_effort_routes"], ["api-guest", "native-302"])
        rm_guest = await self.cr.remove_room_member(pid, GUEST)
        self.assertEqual(rm_guest["resident_effort_routes"], ["native-302"])
        self.assertEqual((await self.cr.get_room_settings(pid))["room"]["resident_effort_routes"], ["native-302"])

    async def test_expanding_legacy_group_releases_ambient_listener_and_blocks_reclaim_or_evaluate(self):
        legacy = await self.cr.create_room(self.cr.RoomCreate(
            title="客厅原两人群", type="group", members=[r.PRIMARY, r.COMPANION],
        ))
        rid = legacy["id"]
        self.assertEqual(legacy["member_version"], 0)
        self.cr._AMBIENT_ACTIVE_LISTENER.clear()
        self.addCleanup(self.cr._AMBIENT_ACTIVE_LISTENER.clear)

        ambient_cfg = {**SETTINGS, "ambient_voice_enabled": True}
        with patch.object(self.cr, "load_chatroom_config", lambda: ambient_cfg):
            # 1) 扩员前传统群聊可以正常认领环境侦听。
            claimed = await self.cr.ambient_voice_listener_claim(
                self.cr.AmbientVoiceListenerClaim(client_id="dev-1", room_id=rid, source="browser", label="本机"),
            )
            self.assertTrue(claimed["claimed"])
            self.assertEqual(self.cr._AMBIENT_ACTIVE_LISTENER.get("room_id"), rid)

            # 2) 运行期间邀请新居民扩员：立即清空该房环境侦听占坑并推进 member_version。
            added = await self.cr.add_room_member(rid, self.cr.MemberAdd(member_id=GUEST))
            self.assertFalse(added["legacy_scene"])
            self.assertEqual(added["member_version"], 1)
            self.assertEqual(self.cr._AMBIENT_ACTIVE_LISTENER, {})

            # 3) 扩员后再次心跳认领或提交音频评估均被 scene_restricted 拦截。
            reclaim = await self.cr.ambient_voice_listener_claim(
                self.cr.AmbientVoiceListenerClaim(client_id="dev-1", room_id=rid, source="browser", label="本机"),
            )
            self.assertFalse(reclaim["claimed"])
            self.assertEqual(reclaim["reason"], "scene_restricted")
            evaluated = await self.cr.ambient_voice_evaluate(
                rid, self.cr.AmbientVoiceEvaluate(transcript="客厅有人说话了", forced=True),
            )
            self.assertFalse(evaluated["triggered"])
            self.assertEqual(evaluated["skipped"], "scene_restricted")


if __name__ == "__main__":
    unittest.main()
