"""第二批 2C：新居民的私有记忆——显式记下、各自整理、带进房间前的来源核对与故障重放。

复用 2B 的 A/B/C 对照房夹具。每人各放一条私有金丝雀，互查场景召回、原第二槽的召回与主动搜索、
向量冷热、全文检索失败回退、提示词、流事件与广播、同步事件和归巢；整理在查覆盖失败、半批失败、
提交前中断、并发重复、同秒和重启后重跑，最终与无故障基准一致。第四位居民只靠登记数据加入。
"""
import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

import memory_store
import resident_memory
import resident_scenes as scenes
import residents as r
from test_resident_group import GUEST, REGISTERED, TWIN, GroupBase

FOURTH = "5c9d4e2f-1a3b-4c5d-8e6f-7a8b9c0d1e2f"
SAME_SECOND = 1_700_000_000.0


async def fake_digest(route, prompt):
    """确定性的替身整理：每批记两条，分别引用批内前两条与随后两条来源。"""
    ids = re.findall(r"\[id=(chatroom:[^\]]+)\]", prompt)
    owner = re.search(r"你是(.+?)，请以自己的视角", prompt).group(1)
    memories = [{"content": f"2026-01-01，{owner}整理了{chunk[0]}", "type": "daily", "keywords": ["整理"],
                 "importance": 0.4, "unresolved": False, "source_message_ids": chunk}
                for chunk in (ids[:2], ids[2:4]) if chunk]
    return json.dumps({"memories": memories, "discard_summary": ""}, ensure_ascii=False)


class MemoryBase(GroupBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # 加入之后 A 房的共同对话；全部同一秒写入，只能靠序号排队。
        async with self.database.get_db() as db:
            for n in range(6):
                sender = "user" if n % 2 == 0 else r.PRIMARY
                await scenes.check_room(db, "A", sender)
                await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)",
                                 (f"a-shared-{n}", "A", sender, f"A房共同对话第{n}句", SAME_SECOND))
            await db.commit()
        self.vector = AsyncMock(return_value=None)
        self.enterContext(patch.object(resident_memory, "get_embedding", self.vector))
        self.enterContext(patch.object(resident_memory, "_call", fake_digest))

    async def stores(self) -> dict:
        """每个记忆作用域与覆盖登记的内容哈希（不含时间戳），加主记忆库。"""
        async with self.database.get_db() as db:
            rows = await (await db.execute(
                "SELECT scope, id, content, source_msg_id FROM chatroom_memories ORDER BY scope, id")).fetchall()
            main = await (await db.execute("SELECT id, content FROM memories ORDER BY id")).fetchall()
            try:
                coverage = await (await db.execute(
                    "SELECT owner_id, message_id, memory_id FROM memory_message_coverage "
                    "ORDER BY owner_id, message_id")).fetchall()
            except sqlite3.OperationalError:
                coverage = []

        def digest(items):
            return hashlib.sha256(json.dumps(items, ensure_ascii=False).encode()).hexdigest()

        grouped = {"main": [list(row) for row in main]}
        for scope, *rest in rows:
            grouped.setdefault(scope, []).append(rest)
        for owner, *rest in coverage:
            grouped.setdefault("coverage:" + owner, []).append(rest)
        return {key: digest(items) for key, items in grouped.items()}

    async def memories(self, scope):
        async with self.database.get_db() as db:
            return await (await db.execute(
                "SELECT id, content, source_msg_id, room_id FROM chatroom_memories WHERE scope=? ORDER BY id",
                (scope,))).fetchall()

    async def coverage(self, actor):
        async with self.database.get_db() as db:
            rows = await (await db.execute("SELECT message_id FROM memory_message_coverage WHERE owner_id=?",
                                           (memory_store.coverage_key(actor),))).fetchall()
        return {row[0] for row in rows}

    async def version(self, room):
        async with self.database.get_db() as db:
            return (await scenes.roster(db, room)).version

    def changed(self, before, after):
        return {key for key in set(before) | set(after) if before.get(key) != after.get(key)}


class ExplicitNoteTests(MemoryBase):
    async def test_a_note_changes_only_the_speakers_store_and_is_not_announced(self):
        before = await self.stores()
        self.script[GUEST] = "好的，我记下了[MEMORY:小满的金丝雀：喜欢蓝色风车]"
        events = await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 记住我喜欢蓝色风车")))
        after = await self.stores()
        self.assertEqual(self.changed(before, after), {GUEST, "coverage:resident:" + GUEST})
        reply = (await self.replies("A"))[-1]
        self.assertEqual((reply[1], reply[2]), (GUEST, "好的，我记下了"))
        [(memory_id, content, sources, room)] = await self.memories(GUEST)
        self.assertIn("小满的金丝雀", content)
        async with self.database.get_db() as db:
            user_id = (await (await db.execute(
                "SELECT id FROM chatroom_messages WHERE room_id='A' AND sender='user' ORDER BY seq DESC LIMIT 1")).fetchone())[0]
        self.assertEqual((json.loads(sources), room), ([f"chatroom:{user_id}", f"chatroom:{reply[0]}"], "A"))
        self.assertEqual(await self.coverage(GUEST), {f"chatroom:{user_id}", f"chatroom:{reply[0]}"})
        # 记下的内容不在房里公布，也不随对话流事件、广播或同步事件外发。调试事件只回给发起这次
        # 请求的主人页面（管理视图，含原始指令），不广播、不进任何居民的上下文。
        self.assertNotIn("金丝雀", json.dumps([e for e in events if e.get("type") != "debug"], ensure_ascii=False))
        broadcasts = [call.args[0] for call in self.cr.manager.broadcast.await_args_list]
        self.assertNotIn("金丝雀", json.dumps([b for b in broadcasts if b.get("type") != "debug"],
                                             ensure_ascii=False, default=str))
        async with self.database.get_db() as db:
            leaked = await (await db.execute(
                "SELECT COUNT(*) FROM chatroom_messages WHERE content LIKE '%金丝雀%'")).fetchone()
            synced = await (await db.execute("SELECT COUNT(*) FROM sync_events WHERE payload LIKE '%金丝雀%'")).fetchone()
        self.assertEqual((leaked[0], synced[0]), (0, 0))
        # 同一回复重放同一条：不多写。
        async with self.database.get_db() as db:
            kind = (await (await db.execute("SELECT memory_kind FROM chatroom_memories WHERE id=?", (memory_id,))).fetchone())[0]
        again = await resident_memory.write_explicit(GUEST, "A", version=await self.version("A"), reply_msg_id=reply[0],
                                                     trigger_msg_id=user_id, items=[(kind, content)])
        self.assertEqual(again, [memory_id])
        self.assertEqual(await self.stores(), after)

    async def test_a_note_is_refused_when_members_changed_or_sources_are_not_visible(self):
        version = await self.version("A")
        await self.change(scenes.leave, "A", TWIN)
        before = await self.stores()
        with self.assertRaises(scenes.RosterChanged):
            await resident_memory.write_explicit(GUEST, "A", version=version, reply_msg_id="a-shared-1",
                                                 trigger_msg_id="a-shared-0", items=[("daily", "成员变了")])
        with self.assertRaises(r.IdentityError):
            # 加入前的消息本人不可见，不能拿来当来源。
            await resident_memory.write_explicit(GUEST, "A", version=await self.version("A"), reply_msg_id="a-shared-1",
                                                 trigger_msg_id="A房加入前的话", items=[("daily", "越权来源")])
        for actor in r.LEGACY_IDS:
            with self.assertRaises(r.IdentityError):
                await resident_memory.write_explicit(actor, "A", version=await self.version("A"),
                                                     reply_msg_id="a-shared-1", trigger_msg_id=None, items=[("daily", "x")])
        self.assertEqual(await self.stores(), before)


class DigestTests(MemoryBase):
    async def test_each_resident_digests_only_its_own_view_and_replays_add_nothing(self):
        before = await self.stores()
        first = await resident_memory.digest(GUEST, minimum=1)
        after_guest = await self.stores()
        self.assertEqual((first["processed"], first["created"]), (6, 2))
        self.assertEqual(self.changed(before, after_guest), {GUEST, "coverage:resident:" + GUEST})
        await resident_memory.digest(TWIN, minimum=1)
        after_twin = await self.stores()
        self.assertEqual(self.changed(after_guest, after_twin), {TWIN, "coverage:resident:" + TWIN})
        shared = {f"chatroom:a-shared-{n}" for n in range(6)}
        self.assertEqual(await self.coverage(GUEST), shared)
        self.assertEqual(await self.coverage(TWIN), shared)
        self.assertNotIn("chatroom:A房加入前的话", await self.coverage(GUEST))
        self.assertTrue(all("小满整理了" in row[1] for row in await self.memories(GUEST)))
        # 重放（含模拟重启后重新读登记文件）：不再整理、不多写。
        r.reload_directory()
        self.assertEqual((await resident_memory.digest(GUEST, minimum=1))["processed"], 0)
        self.assertEqual(await self.stores(), after_twin)

    async def test_room_digest_button_runs_every_newcomer_separately(self):
        result = await self.cr.trigger_digest("A")
        self.assertEqual(set(result["residents"]), {GUEST, TWIN})
        self.assertTrue(all(outcome["ok"] and outcome["created"] == 2 for outcome in result["residents"].values()))
        # 原第二槽的整理照旧（消息不够时不动笔），结果里仍有原字段。
        self.assertIn("message", result)

    async def test_empty_or_broken_output_is_not_success(self):
        before = await self.stores()
        for raw in ("", "不是 JSON", json.dumps({"summary": "旧格式"})):
            with self.subTest(raw=raw), patch.object(resident_memory, "_call", AsyncMock(return_value=raw)):
                with self.assertRaises(resident_memory.DigestError):
                    await resident_memory.digest(GUEST, minimum=1)
        self.assertEqual(await self.stores(), before)
        # 合法但确实没什么可记：整批登记为已整理，不写记忆。
        with patch.object(resident_memory, "_call", AsyncMock(return_value='{"memories": []}')):
            outcome = await resident_memory.digest(GUEST, minimum=1)
        self.assertEqual((outcome["processed"], outcome["created"]), (6, 0))
        self.assertEqual(await self.memories(GUEST), [])

    async def test_memories_keep_event_times_and_unsourced_items_leave_the_batch_retryable(self):
        await resident_memory.digest(GUEST, minimum=1)
        async with self.database.get_db() as db:
            spans = await (await db.execute(
                "SELECT source_start_ts, source_end_ts FROM chatroom_memories WHERE scope=?", (GUEST,))).fetchall()
        self.assertEqual([tuple(s) for s in spans], [(SAME_SECOND, SAME_SECOND)] * 2, "记的是事情发生的时间")
        # 模型写出了要记的事却漏了来源：不写、不登记，这批留着下次重来。
        unsourced = json.dumps({"memories": [{"content": "2026-01-01，读者对花生严重过敏", "type": "important",
                                               "importance": 0.9, "source_message_ids": []}]}, ensure_ascii=False)
        before = await self.stores()
        with patch.object(resident_memory, "_call", AsyncMock(return_value=unsourced)):
            with self.assertRaisesRegex(resident_memory.DigestError, "没有写明来自哪几条消息"):
                await resident_memory.digest(TWIN, minimum=1)
            outcome = (await self.cr.trigger_digest("A"))["residents"][TWIN]
        self.assertFalse(outcome["ok"])
        self.assertIn("没有写明来自哪几条消息", outcome["message"])
        self.assertEqual(await self.stores(), before)
        self.assertEqual(await self.coverage(TWIN), set())
        self.assertEqual((await resident_memory.digest(TWIN, minimum=1))["created"], 2, "重试照常整理")

    async def test_missing_vectors_are_backfilled_under_each_rows_own_scope(self):
        import memory_vectors
        await resident_memory.digest(GUEST, minimum=1)
        guest_ids = {row[0] for row in await self.memories(GUEST)}
        async with self.database.get_db() as db:
            pending = {row[0] for row in await (await db.execute(
                "SELECT memory_id FROM memory_pending_vectors WHERE store='chatroom'")).fetchall()}
            self.assertEqual(pending & guest_ids, guest_ids, "写入时没拿到向量的记下待补")
            await db.execute("UPDATE memory_pending_vectors SET last_attempt_at = last_attempt_at - 3600")
            await db.commit()
        outcome = await memory_vectors.backfill_missing_vectors(
            self.database.get_db, "chatroom", embed_fn=AsyncMock(return_value=[0.6, 0.8]), max_items=8, time_budget_s=5)
        self.assertGreaterEqual(outcome["filled"], len(guest_ids))
        async with self.database.get_db() as db:
            rows = await (await db.execute(
                "SELECT id, scope, embedding IS NOT NULL FROM chatroom_memories WHERE scope=?", (GUEST,))).fetchall()
            left = await (await db.execute("SELECT COUNT(*) FROM memory_pending_vectors WHERE memory_id IN "
                                           "(SELECT value FROM json_each(?))", (json.dumps(sorted(guest_ids)),))).fetchone()
        self.assertEqual({(row[0], row[1], row[2]) for row in rows}, {(i, GUEST, 1) for i in guest_ids})
        self.assertEqual(left[0], 0)

    async def test_faults_leave_nothing_half_written_and_retries_match_the_clean_run(self):
        import config
        db_path = config.DB_PATH
        snapshot = self.root / "before-faults.db"
        shutil.copyfile(db_path, snapshot)
        for actor in (GUEST, TWIN):
            await resident_memory.digest(actor, minimum=1)
        baseline = await self.stores()
        shutil.copyfile(snapshot, db_path)
        start = await self.stores()

        real_insert, real_mark = memory_store.insert_room_memory, resident_memory.mark_covered
        calls = {"insert": 0}

        async def second_insert_fails(*args, **kwargs):
            calls["insert"] += 1
            if calls["insert"] == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return await real_insert(*args, **kwargs)

        async def batch_mark_fails(db, owner, ids, **kwargs):
            if kwargs.get("memory_id", "") == "":
                raise RuntimeError("进程在提交前中断")
            return await real_mark(db, owner, ids, **kwargs)

        faults = (
            ("查覆盖失败", patch.object(resident_memory, "covered_message_ids",
                                    AsyncMock(side_effect=sqlite3.OperationalError("database disk image is malformed")))),
            ("半批失败", patch.object(memory_store, "insert_room_memory", second_insert_fails)),
            ("提交前中断", patch.object(resident_memory, "mark_covered", batch_mark_fails)),
        )
        for label, fault in faults:
            with self.subTest(fault=label):
                with fault, self.assertRaises(Exception):
                    await resident_memory.digest(GUEST, minimum=1)
                self.assertEqual(await self.stores(), start, f"{label}后不能留下半套结果")

        # 故障后重试；再模拟重启（重新读登记文件）重跑一遍，结果与无故障基准一致。
        for actor in (GUEST, TWIN):
            await resident_memory.digest(actor, minimum=1)
        r.reload_directory()
        for actor in (GUEST, TWIN):
            await resident_memory.digest(actor, minimum=1)
        self.assertEqual(await self.stores(), baseline, "故障与重试之后应与无故障基准一致")

    async def test_concurrent_digests_never_record_a_source_twice(self):
        # 第一次读到 6 条后停在模型调用；期间来了新消息，第二次读到 7 条。先提交的生效，后者丢弃结果、按剩余来源重算。
        first_waiting, release_first, release_second = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []

        async def staged(route, prompt):
            calls.append(prompt)
            if len(calls) == 1:
                first_waiting.set()
                await asyncio.wait_for(release_first.wait(), 5)
            elif len(calls) == 2:
                await asyncio.wait_for(release_second.wait(), 5)
            return await fake_digest(route, prompt)

        with patch.object(resident_memory, "_call", staged):
            first = asyncio.create_task(resident_memory.digest(GUEST, minimum=1))
            await asyncio.wait_for(first_waiting.wait(), 5)
            await self.say("A", "user", "排队期间的新消息", "a-late")
            second = asyncio.create_task(resident_memory.digest(GUEST, minimum=1))
            for _ in range(500):
                if len(calls) >= 2:
                    break
                await asyncio.sleep(0.01)
            release_first.set()
            first_result = await first
            release_second.set()
            second_result = await second
        sources = [source for row in await self.memories(GUEST) for source in json.loads(row[2])]
        self.assertEqual(len(sources), len(set(sources)), "同一条来源不能被两条记忆重复记下")
        self.assertEqual(await self.coverage(GUEST),
                         {f"chatroom:a-shared-{n}" for n in range(6)} | {"chatroom:a-late"})
        self.assertEqual((first_result["created"], second_result["created"]), (2, 1))
        self.assertEqual(len(calls), 3, "后提交的一次丢弃结果，只按剩余来源重算")


class RecallIsolationTests(MemoryBase):
    async def plant(self):
        """每人一条私有金丝雀，都引用 A 房里四位都在场时的消息。"""
        self.vector.return_value = [1.0, 0.0]
        for actor, text in ((GUEST, "小满的私有金丝雀"), (TWIN, "小麦的私有金丝雀")):
            await resident_memory.write_explicit(actor, "A", version=await self.version("A"), reply_msg_id="a-shared-3",
                                                 trigger_msg_id="a-shared-2", items=[("daily", text)])
        import chatroom
        with patch.object(chatroom, "get_embedding", AsyncMock(return_value=[1.0, 0.0])):
            await chatroom.save_chatroom_memory(room_id="B", scope=r.COMPANION, content="乙的私有金丝雀",
                                                source_msg_id=json.dumps(["chatroom:B房旧话"]))
        async with self.database.get_db() as db:
            await db.execute("INSERT INTO memories(id,content,type,created_at) VALUES('aion-canary','甲的私有金丝雀','daily',1)")
            await db.commit()

    async def scene(self, actor, room="A", query="金丝雀", vector=(1.0, 0.0)):
        import chatroom
        with patch.object(chatroom, "get_embedding", AsyncMock(return_value=list(vector) if vector else None)):
            return [m["content"] for m in await resident_memory.scene_memories(actor, room, query)]

    async def test_each_canary_is_recalled_only_by_its_owner_on_every_path(self):
        import chatroom
        from active_memory_search import MemorySearchRequest, search_actor_memories
        await self.plant()
        query_vec = AsyncMock(return_value=[1.0, 0.0])
        with patch.object(chatroom, "get_embedding", query_vec):
            # 先让原第二槽的共享向量快照热起来，再查新居民；新居民的作用域按自己直算。
            for _ in range(2):
                connor = await chatroom.recall_chatroom_memories("金丝雀", "B", r.COMPANION, top_k=10, min_results=10)
                self.assertEqual([m["content"] for m in connor], ["乙的私有金丝雀"])
            self.assertEqual(await self.scene(GUEST), ["小满的私有金丝雀"])
            self.assertEqual(await self.scene(TWIN), ["小麦的私有金丝雀"])
            with patch.object(chatroom, "search_records_fts_readonly",
                              AsyncMock(side_effect=sqlite3.OperationalError("fts down"))):
                self.assertEqual(await self.scene(GUEST), ["小满的私有金丝雀"])
        self.assertEqual(await self.scene(GUEST, vector=None), ["小满的私有金丝雀"], "向量不可用时按词法召回，仍只取本人")
        found = await search_actor_memories(r.COMPANION, [MemorySearchRequest(query="金丝雀")])
        self.assertNotIn("小满", json.dumps([vars(x) for x in found], ensure_ascii=False, default=str))
        # 来源展开与管理列表只认原第二槽的作用域：新居民的记忆既查不到来源，也不出现在列表里。
        [(canary_id, *_)] = await self.memories(GUEST)
        self.assertFalse((await self.cr.get_memory_source(canary_id))["ok"])
        self.assertNotIn(canary_id, {m["id"] for m in await self.cr.list_room_memories("A")})
        with self.assertRaises((ValueError, r.IdentityError)):
            await search_actor_memories(GUEST, [MemorySearchRequest(query="金丝雀")])
        # 提示词：小麦回复时只带自己的金丝雀。
        with patch.object(chatroom, "get_embedding", query_vec):
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小麦 说说金丝雀")))
        twin = self.frame(TWIN)["prompt"]
        self.assertIn("小麦的私有金丝雀", twin)
        for other in ("小满的私有金丝雀", "乙的私有金丝雀", "甲的私有金丝雀"):
            self.assertNotIn(other, twin)

    async def test_memories_only_enter_rooms_whose_members_all_witnessed_the_sources(self):
        await self.plant()
        async with self.database.get_db() as db:
            await db.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES('D','D','group',1,1)")
            await db.commit()
        await self.change(scenes.join, "D", GUEST)
        # D 房的原两人当时都在 A 房：小满的记忆可以带进 D 房。
        self.assertEqual(await self.scene(GUEST, "D"), ["小满的私有金丝雀"])
        await self.change(scenes.leave, "D", r.COMPANION)
        self.assertEqual(await self.scene(GUEST, "D"), ["小满的私有金丝雀"])
        # 小麦当时也在 A 房：她进 D 房后仍可带。
        await self.change(scenes.join, "D", TWIN)
        self.assertEqual(await self.scene(GUEST, "D"), ["小满的私有金丝雀"])
        self.register([*REGISTERED, {"id": FOURTH, "name": "后来者", "route": "api-red"}])
        r.reload_directory()
        await self.change(scenes.join, "D", FOURTH)
        self.assertEqual(await self.scene(GUEST, "D"), [], "后来者没见过来源，记忆不能带进有他的房间")
        self.assertEqual(await self.scene(GUEST, "A"), ["小满的私有金丝雀"], "本房历史按读者规则，不受影响")

    async def test_homecoming_refuses_a_snapshot_with_member_changes(self):
        await self.plant()
        from homecoming.snapshot import build_snapshot_sections
        async with self.database.get_db() as db:
            with self.assertRaises(r.IdentityError):
                await build_snapshot_sections(db, now=10_000, supervision_snapshot={}, worldbook={}, chatroom_config={},
                                              settings={}, location_config={}, location_status={}, camera_config={},
                                              digest_anchor={})

    async def test_homecoming_refuses_resident_memories_even_without_member_changes(self):
        """记忆侧防线单独核对：清掉成员偏离的房间后只剩新居民的记忆仍拒绝；去掉这些记忆后照常生成。"""
        await self.plant()
        import scene_migration
        from homecoming.snapshot import build_snapshot_sections
        args = dict(now=10_000, supervision_snapshot={}, worldbook={}, chatroom_config={}, settings={},
                    location_config={}, location_status={}, camera_config={}, digest_anchor={})
        async with self.database.get_db() as db:
            for room in await scene_migration.deviating_rooms(db):
                await db.execute("DELETE FROM chatroom_messages WHERE room_id=?", (room,))
                await db.execute("DELETE FROM chatroom_rooms WHERE id=?", (room,))
            await db.commit()
            self.assertEqual(await scene_migration.deviating_rooms(db), [])
            with self.assertRaises(r.IdentityError):
                await build_snapshot_sections(db, **args)
            await db.execute("DELETE FROM chatroom_memories WHERE scope != ?", (r.COMPANION,))
            await db.commit()
            await build_snapshot_sections(db, **args)


class FourthResidentTests(MemoryBase):
    async def test_a_fourth_resident_needs_only_registration_and_membership(self):
        # 与已有居民同名、入房更晚、换一条线路；不改任何代码或测试分支。
        self.register([*REGISTERED, {"id": FOURTH, "name": "小满", "persona": "第四位的人格：爱下棋", "route": "api-blue"}])
        r.reload_directory()
        await self.change(scenes.join, "A", FOURTH)
        guest_before = (await self.stores()).get(GUEST)
        self.script[FOURTH] = "我是新来的[MEMORY:第四位的私有金丝雀]"
        await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 你们俩谁先说")))
        self.assertEqual([row[1] for row in await self.replies("A")][-2:], [GUEST, FOURTH])
        fourth = self.frame(FOURTH)
        self.assertEqual(fourth["model"], "api-blue")
        self.assertIn("第四位的人格", fourth["prompt"])
        self.assertNotIn("小满的人格", fourth["prompt"])
        [(_, content, _, _)] = await self.memories(FOURTH)
        self.assertIn("第四位的私有金丝雀", content)
        self.assertEqual((await self.stores()).get(GUEST), guest_before)
        outcome = await resident_memory.digest(FOURTH, minimum=1)
        self.assertNotIn("chatroom:a-shared-0", await self.coverage(FOURTH), "加入前的共同对话不归第四位整理")
        self.assertGreaterEqual(outcome["processed"], 1)
        self.assertEqual([m["content"] for m in await resident_memory.scene_memories(GUEST, "A", "金丝雀")], [])


if __name__ == "__main__":
    unittest.main()
