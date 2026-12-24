"""群聊体验升级复审回归：匿名讨论各出口不露真实身份、模型上下文不点出主人代号、整理记忆不遗漏不越界。

每条用例对应一处复审时复现过的缺陷（修复前均失败）：
- SSE 完成帧里嵌套的 message 带真实 sender；WebSocket 与补读日志的消息帧带真实 sender 与提醒署名；
- 开启匿名的系统提示写着主人的代号，并作为系统事件进了每位居民的上下文；
- 匿名期间的回复失败提示写着真实名字与线路报错，进了界面与后面居民的上下文；
- 只重试部分居民时推进了「上次整理以来」锚点，其他居民尚未整理的消息被永久越过；
- 未揭晓的匿名发言被拿去整理并登记覆盖，揭晓后无法再按真实身份沉淀。
"""
import json
import unittest
from unittest.mock import AsyncMock, patch

import group_anonymous
import group_memory_reflect
import group_room_options
import residents as r
from fastapi import HTTPException
from test_group_chat_upgrade import GUEST, GroupUpgradeTestBase

REAL_SENDERS = {r.PRIMARY, r.COMPANION, GUEST}


class _FakeSocket:
    def __init__(self):
        self.frames = []
        self.headers = {"origin": "http://localhost:8080"}

    async def send_text(self, text):
        self.frames.append(json.loads(text))


def _assert_masked_message(case, msg, where):
    sender = str(msg.get("sender") or "")
    if sender in ("user", "system", ""):
        return
    case.assertTrue(sender.startswith("anon:匿名"), f"{where} 露出真实 sender：{sender}")
    for att in msg.get("attachments") or []:
        if isinstance(att, dict) and "sender" in att:
            case.assertNotIn(att["sender"], REAL_SENDERS, f"{where} 附件里露出真实 sender")
    if "sender_name" in msg:
        case.assertTrue(str(msg["sender_name"]).startswith("匿名"), f"{where} 提醒署名露出真实名字")


class AnonymousOutboundTests(GroupUpgradeTestBase):
    async def _anon_room(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="匿名出口房", type="group", members=[r.PRIMARY, r.COMPANION, GUEST], speak_mode="all_turn",
        ))
        return room["id"]

    async def test_sse_ws_and_replay_frames_use_anonymous_projection(self):
        rid = await self._anon_room()
        # 匿名开始前的一轮：这些消息用户早已以真实身份看过，匿名期间对它们的更新也必须保持真实身份，
        # 否则「旧消息被改标成代号」本身就把代号和真实身份对上了。
        self.script = {r.PRIMARY: "匿名前岚", r.COMPANION: "匿名前Lumi", GUEST: "匿名前小满"}
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="匿名前问一句")))
        before = {row[1]: row[0] for row in await self.db_replies(rid)}

        await self.cr.start_room_anonymous(rid)
        self.cr.manager.broadcast.reset_mock()
        self.script = {r.PRIMARY: "匿名中一", r.COMPANION: "匿名中二", GUEST: "匿名中三"}
        events = await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="匿名中问一句")))
        await self.cr.toggle_star_message(before[r.PRIMARY])

        # 1) SSE：顶层与嵌套 message / messages 都是匿名投影
        done = [e for e in events if str(e.get("type", "")).endswith("_done")]
        self.assertEqual(len(done), 3)
        for e in events:
            if str(e.get("sender") or "") not in ("", "user", "system"):
                self.assertTrue(str(e["sender"]).startswith("anon:"), f"SSE {e.get('type')} 顶层 sender 未掩码")
            if isinstance(e.get("message"), dict):
                _assert_masked_message(self, e["message"], f"SSE {e.get('type')}")

        # 2) WebSocket：把路由实际交给 manager.broadcast 的帧送进真正的 ConnectionManager，核对发到套接字上的内容
        import ws as ws_module
        manager = ws_module.ConnectionManager()
        sock = _FakeSocket()
        manager.active.append(sock)
        sent_events = [c.args[0] for c in self.cr.manager.broadcast.call_args_list]
        passthrough = AsyncMock(side_effect=lambda data, **_: (data, False))
        with patch("sync_events.persist_sync_event", AsyncMock(return_value=None)), \
                patch("proactive_companionship.process_visible_message_event", passthrough), \
                patch("autonomy_state.process_persona_message_event", passthrough):
            for ev in sent_events:
                await manager.broadcast(ev)
        msg_frames = [f for f in sock.frames if str(f.get("type", "")).startswith("chatroom_msg_")]
        self.assertTrue(msg_frames)
        anon_ids = set()
        for frame in msg_frames:
            data = frame["data"]
            if data["id"] == before[r.PRIMARY]:
                self.assertEqual(data["sender"], r.PRIMARY, "匿名前的旧消息被改标成代号")
                continue
            _assert_masked_message(self, data, f"WS {frame['type']}")
            if data["sender"] not in ("user", "system"):
                anon_ids.add(data["id"])
        self.assertEqual(len(anon_ids), 3)

        # 3) 断线重连补读：/api/sync/changes 与实时帧同一投影
        from routes import sync as sync_routes
        replay = await sync_routes.sync_changes(after=0, limit=500)
        replayed = [e for e in replay["events"]
                    if str(e["type"]).startswith("chatroom_msg_") and isinstance(e["data"], dict)
                    and e["data"].get("room_id") == rid]
        for e in replayed:
            if e["data"].get("id") in anon_ids:
                _assert_masked_message(self, e["data"], "补读")
            elif e["data"].get("id") == before[r.PRIMARY]:
                self.assertEqual(e["data"]["sender"], r.PRIMARY)

        # 4) 揭晓后补读恢复真实身份；库里始终是真实署名
        await self.cr.reveal_room_anonymous(rid)
        replay_after = await sync_routes.sync_changes(after=0, limit=500)
        senders_after = {e["data"]["sender"] for e in replay_after["events"]
                         if isinstance(e.get("data"), dict) and e["data"].get("id") in anon_ids}
        self.assertEqual(senders_after, REAL_SENDERS)

    async def test_model_context_does_not_single_out_owner_alias_or_failed_names(self):
        rid = await self._anon_room()
        await self.cr.start_room_anonymous(rid)
        aliases = group_room_options.get_room_options(rid)["anonymous"]["aliases"]
        self.script = {r.PRIMARY: RuntimeError("线路 secret-model 503"), r.COMPANION: "二", GUEST: "三"}
        events = await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="匿名提问")))

        later_prompts = [f["prompt"] for f in self.frames if f["actor"] != r.PRIMARY]
        self.assertTrue(later_prompts)
        for prompt in later_prompts:
            # 系统提示只讲规则，不点出哪个代号是主人
            self.assertNotIn(f"你的代号：{aliases['user']}", prompt)
            # 失败提示只写代号，不带真实名字与线路报错
            self.assertNotIn("岚 本次", prompt)
            self.assertNotIn("secret-model", prompt)
        failed = next(e for e in events if str(e.get("type", "")).endswith("_failed"))
        self.assertNotIn("岚", failed["content"])
        self.assertNotIn("secret-model", failed["content"])
        self.assertIn(aliases[r.PRIMARY], failed["content"])

    async def test_start_is_rejected_while_a_reply_is_running_or_already_anonymous(self):
        rid = await self._anon_room()
        with patch.object(self.cr, "has_active_generation", lambda surface, target: target == rid):
            with self.assertRaises(HTTPException) as busy:
                await self.cr.start_room_anonymous(rid)
        self.assertEqual(busy.exception.status_code, 409)
        self.assertIsNone(group_anonymous.get_active_session(rid))
        await self.cr.start_room_anonymous(rid)
        with self.assertRaises(HTTPException) as again:
            await self.cr.start_room_anonymous(rid)
        self.assertEqual(again.exception.status_code, 409)

    def test_unknown_window_messages_fall_back_to_write_time(self):
        anon = {"active": True, "session_id": "s", "started_seq": 50, "started_at": 1000.0,
                "aliases": {"user": "匿名A", r.PRIMARY: "匿名B"}}
        opt = {"anonymous": anon}
        fresh = group_anonymous.mask_message_for_client(
            {"id": "m1", "room_id": "x", "sender": r.PRIMARY, "created_at": 1001.0}, opt)
        old = group_anonymous.mask_message_for_client(
            {"id": "m0", "room_id": "x", "sender": r.PRIMARY, "created_at": 999.0}, opt)
        by_seq = group_anonymous.mask_message_for_client(
            {"id": "m2", "room_id": "x", "sender": r.PRIMARY, "created_at": 1001.0, "seq": 49}, opt)
        self.assertEqual(fresh["sender"], "anon:匿名B")
        self.assertEqual(old["sender"], r.PRIMARY)
        self.assertEqual(by_seq["sender"], r.PRIMARY)


class ReflectionScopeTests(GroupUpgradeTestBase):
    async def test_subset_retry_and_recent_scope_do_not_skip_other_residents(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="整理锚点", type="group", members=[r.PRIMARY, GUEST], speak_mode="all_turn",
        ))
        rid = room["id"]
        self.script = {r.PRIMARY: "岚第一段", GUEST: "小满第一段"}
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="第一段")))
        guest_down = {"on": True}
        seen: dict[str, list[str]] = {}

        async def model(route, prompt):
            who = "aion" if "你是岚" in prompt else "guest"
            seen.setdefault(who, []).append(prompt)
            if who == "guest" and guest_down["on"]:
                raise RuntimeError("小满线路暂时不可用")
            return json.dumps({"memories": []})

        first = await group_memory_reflect.reflect_room_memories(rid, call_model=model)
        self.assertEqual(first["failed_actors"], [GUEST])
        self.script = {r.PRIMARY: "岚第二段", GUEST: "小满第二段"}
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="第二段")))

        guest_down["on"] = False
        await group_memory_reflect.reflect_room_memories(rid, actors=[GUEST], call_model=model)
        await group_memory_reflect.reflect_room_memories(rid, scope_mode="recent", recent_count=2, call_model=model)
        seen.clear()
        third = await group_memory_reflect.reflect_room_memories(rid, call_model=model)
        # 岚第一段已整理过，第二段还没有：这次必须看到第二段，且不再重复第一段
        self.assertEqual(third["results"][r.PRIMARY]["status"], "none_worth_keeping")
        self.assertIn("第二段", seen["aion"][0])
        self.assertNotIn("岚第一段", seen["aion"][0])
        self.assertEqual(third["results"][GUEST]["status"], "skipped")

    async def test_unrevealed_anonymous_messages_wait_until_reveal(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="匿名整理", type="group", members=[r.PRIMARY, GUEST], speak_mode="all_turn",
        ))
        rid = room["id"]
        await self.cr.start_room_anonymous(rid)
        self.script = {r.PRIMARY: "匿名里岚的观点", GUEST: RuntimeError("小满线路超时")}
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="匿名里的问题")))
        calls = []

        async def model(route, prompt):
            calls.append(prompt)
            return json.dumps({"memories": []})

        preview = await group_memory_reflect.preview_reflection(rid)
        self.assertTrue(preview["anonymous_active"])
        self.assertEqual(preview["since_last_messages"], 0)
        self.assertGreaterEqual(preview["anonymous_pending"], 2)
        during = await group_memory_reflect.reflect_room_memories(rid, call_model=model)
        self.assertEqual(calls, [])
        self.assertEqual(during["results"], {})

        await self.cr.reveal_room_anonymous(rid)
        after = await group_memory_reflect.reflect_room_memories(rid, call_model=model)
        self.assertTrue(after["ok"])
        joined = "\n".join(calls)
        self.assertIn("知: 匿名里的问题", joined)
        self.assertIn("岚: 匿名里岚的观点", joined)
        self.assertNotIn("匿名B:", joined)
        # 回复失败提示不是对话内容，不送去整理
        self.assertNotIn("本次没有成功返回回复", joined)


class ReflectionProgressConsistencyTests(GroupUpgradeTestBase):
    async def _room_with_two_segments(self):
        room = await self.cr.create_room(self.cr.RoomCreate(
            title="整理一致性", type="group", members=[r.PRIMARY, GUEST], speak_mode="all_turn",
        ))
        rid = room["id"]
        self.script = {r.PRIMARY: "岚第一段", GUEST: "小满第一段"}
        await self.drain(self.cr.send_message(rid, self.cr.MsgSend(content="第一段")))
        return rid

    async def test_each_resident_keeps_own_progress_through_failure_retry_and_none_worth_keeping(self):
        rid = await self._room_with_two_segments()
        calls: list[tuple[str, str]] = []
        guest_down = {"on": True}

        async def model(route, prompt):
            who = "aion" if "你是岚" in prompt else "guest"
            calls.append((who, prompt))
            if who == "guest" and guest_down["on"]:
                raise RuntimeError("小满线路暂时不可用")
            return json.dumps({"memories": []})

        await group_memory_reflect.reflect_room_memories(rid, call_model=model)
        opt = group_room_options.get_room_options(rid)
        self.assertGreater(group_room_options.actor_reflect_anchor(opt, r.PRIMARY), 0)
        self.assertEqual(group_room_options.actor_reflect_anchor(opt, GUEST), 0)

        # 岚「没有值得记的」也算整理过：再次整理不再调用岚的模型，只补小满
        calls.clear()
        guest_down["on"] = False
        await group_memory_reflect.reflect_room_memories(rid, call_model=model)
        self.assertEqual([who for who, _ in calls], ["guest"])
        self.assertIn("小满第一段", calls[0][1])

        calls.clear()
        again = await group_memory_reflect.reflect_room_memories(rid, call_model=model)
        self.assertEqual(calls, [])
        self.assertEqual(again["results"], {})

    async def test_sources_covered_while_waiting_for_model_are_not_written_twice_or_skipped(self):
        rid = await self._room_with_two_segments()
        import memory_store
        from memory_coverage import mark_covered

        rows = {row[1]: row[0] for row in await self.db_replies(rid)}
        taken = f"chatroom:{rows[r.PRIMARY]}"
        async with self.database.get_db() as db:
            user_id = (await (await db.execute(
                "SELECT id FROM chatroom_messages WHERE room_id=? AND sender='user'", (rid,))).fetchone())[0]
        other = f"chatroom:{user_id}"

        async def model(route, prompt):
            if "你是岚" not in prompt:
                return json.dumps({"memories": []})
            # 模拟等模型期间，另一条写入通道（对话里主动记下）已登记了岚那条发言的覆盖
            async with self.database.get_db() as db:
                await mark_covered(db, memory_store.coverage_key(r.PRIMARY), [taken], origin="explicit")
                await db.commit()
            return json.dumps({"memories": [
                {"content": "2026-12-24，岚记得第一段里自己说过的话。", "type": "daily",
                 "keywords": ["2026-12-24"], "importance": 0.4, "unresolved": False,
                 "source_message_ids": [taken]},
                {"content": "2026-12-24，知在群里开了第一段话题。", "type": "daily",
                 "keywords": ["2026-12-24"], "importance": 0.4, "unresolved": False,
                 "source_message_ids": [other]},
            ]}, ensure_ascii=False)

        res = await group_memory_reflect.reflect_room_memories(rid, call_model=model)
        self.assertEqual(res["results"][r.PRIMARY]["status"], "saved")
        async with self.database.get_db() as db:
            contents = [row[0] for row in await (await db.execute("SELECT content FROM memories")).fetchall()]
        self.assertEqual(contents, ["2026-12-24，知在群里开了第一段话题。"])
        opt = group_room_options.get_room_options(rid)
        self.assertGreater(group_room_options.actor_reflect_anchor(opt, r.PRIMARY), 0)


class RoomOptionsStoreTests(GroupUpgradeTestBase):
    async def test_unreadable_store_is_preserved_before_next_write(self):
        path = self.root / group_room_options.OPTIONS_FILE
        path.write_text('{"rooms": {"cr_old": {"speak_mode": "all_turn"', encoding="utf-8")
        self.assertEqual(group_room_options.get_room_options("cr_old")["speak_mode"], "free")
        group_room_options.update_room_options("cr_new", speak_mode="independent")
        kept = list(self.root.glob(group_room_options.OPTIONS_FILE + ".unreadable-*"))
        self.assertEqual(len(kept), 1)
        self.assertIn("cr_old", kept[0].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
