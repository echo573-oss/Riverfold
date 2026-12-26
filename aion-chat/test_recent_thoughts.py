import tempfile
import time
import unittest
import scene_migration
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite

import chatroom
import memory
import recent_thoughts
import autonomy
import rooms
from memory import memory_kind_for_type, memory_kind_label


CREATE_MEMORY_TABLE = """
CREATE TABLE memories (
    id TEXT PRIMARY KEY, content TEXT NOT NULL, type TEXT DEFAULT 'event',
    created_at REAL NOT NULL, source_conv TEXT, embedding BLOB,
    keywords TEXT DEFAULT '', importance REAL DEFAULT 0.5,
    source_start_ts REAL, source_end_ts REAL, unresolved INTEGER DEFAULT 0,
    source_msg_id TEXT, evidence_summary TEXT DEFAULT '',
    evidence_detail_level TEXT DEFAULT 'summary',
    archive_state TEXT DEFAULT 'active', archived_at REAL
)
"""

CREATE_CHATROOM_MEMORY_TABLE = """
CREATE TABLE chatroom_memories (
    id TEXT PRIMARY KEY, room_id TEXT, scope TEXT DEFAULT 'connor',
    content TEXT NOT NULL, keywords TEXT DEFAULT '', importance REAL DEFAULT 0.5,
    created_at REAL NOT NULL, embedding BLOB,
    source_start_ts REAL, source_end_ts REAL, unresolved INTEGER DEFAULT 0,
    source_msg_id TEXT, memory_kind TEXT DEFAULT 'long_term',
    evidence_summary TEXT DEFAULT '', evidence_detail_level TEXT DEFAULT 'summary',
    archive_state TEXT DEFAULT 'active', archived_at REAL,
    compression_stage INTEGER DEFAULT 0, period_kind TEXT DEFAULT '',
    compression_batch_id TEXT DEFAULT '', source_memory_ids TEXT
)
"""


class LanThoughtMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "thoughts.db"
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript(CREATE_MEMORY_TABLE + ";" + CREATE_CHATROOM_MEMORY_TABLE + """;
                CREATE TABLE messages (id TEXT, conv_id TEXT, role TEXT, content TEXT, created_at REAL);
                CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT, content TEXT, created_at REAL);
            """)
            await db.commit()
        self.connect = lambda: aiosqlite.connect(self.db_path)
        self.db_patches = [
            patch.object(recent_thoughts, "get_db", side_effect=self.connect),
            patch.object(memory, "get_db", side_effect=self.connect),
            patch.object(chatroom, "get_db", side_effect=self.connect),
        ]
        for p in self.db_patches:
            p.start()
        self.vector_patches = [
            patch("memory.get_embedding", new=AsyncMock(return_value=[0.1, 0.2, 0.3])),
            patch.object(chatroom, "get_embedding", new=AsyncMock(return_value=[0.1, 0.2, 0.3])),
        ]
        self.embedding = self.vector_patches[0].start()
        self.chatroom_embedding = self.vector_patches[1].start()
        self.notify_short_patch = patch.object(
            recent_thoughts, "_broadcast_recent_thoughts_changed", new=AsyncMock()
        )
        self.notify_card_patch = patch.object(
            recent_thoughts, "_broadcast_long_term_card", new=AsyncMock()
        )
        self.notify_short = self.notify_short_patch.start()
        self.notify_card = self.notify_card_patch.start()

    async def asyncTearDown(self):
        self.notify_card_patch.stop()
        self.notify_short_patch.stop()
        for p in reversed(self.vector_patches):
            p.stop()
        for p in reversed(self.db_patches):
            p.stop()
        self.temp.cleanup()

    async def test_thought_card_kinds_are_registered_for_both_actors(self):
        self.assertEqual("lan_thought", memory_kind_for_type("lan_thought"))
        self.assertEqual("岚的想法", memory_kind_label("lan_thought"))
        self.assertEqual("long_term", memory_kind_for_type("important"))

        lumi_id = await chatroom.save_chatroom_memory(
            "connor_unified", "connor", "Lumi 记下的一个长期想法。", memory_kind="lumi_thought"
        )
        other_id = await chatroom.save_chatroom_memory(
            "connor_unified", "connor", "未声明特殊种类的普通长期记忆。", memory_kind="unknown_kind"
        )
        async with aiosqlite.connect(self.db_path) as db:
            lumi_kind = (await (await db.execute(
                "SELECT memory_kind FROM chatroom_memories WHERE id=?", (lumi_id,)
            )).fetchone())[0]
            other_kind = (await (await db.execute(
                "SELECT memory_kind FROM chatroom_memories WHERE id=?", (other_id,)
            )).fetchone())[0]
        self.assertEqual("lumi_thought", lumi_kind)
        self.assertEqual("long_term", other_kind)

    async def test_short_term_thoughts_pool_supports_both_actors_and_chat_injection(self):
        t_aion = await recent_thoughts.save_recent_thought(
            "aion", "我想记住那篇旧日记里提到的湖边风声。",
            source_action="diary_browse", source_ref="di_aion_1",
        )
        t_connor = await recent_thoughts.save_recent_thought(
            "connor", "昨天在相册看到那只橘猫，下次想问问它近况。",
            source_action="album_browse", source_ref="alb_1",
        )
        self.assertIsNotNone(t_aion)
        self.assertIsNotNone(t_connor)
        # 3 天内重复内容去重
        self.assertIsNone(await recent_thoughts.save_recent_thought(
            "aion", "我想记住那篇旧日记里提到的湖边风声。", source_action="diary_browse",
        ))
        # 短期池不再直接写 memories 表
        async with aiosqlite.connect(self.db_path) as db:
            mem_count = (await (await db.execute("SELECT COUNT(*) FROM memories")).fetchone())[0]
        self.assertEqual(0, mem_count)

        aion_prompt = await recent_thoughts.take_recent_thoughts_for_chat("aion", limit=5)
        connor_prompt = await recent_thoughts.take_recent_thoughts_for_chat("connor", limit=5)
        self.assertIn("[你近期留在心里的想法]", aion_prompt)
        self.assertIn("湖边风声", aion_prompt)
        self.assertNotIn("橘猫", aion_prompt)
        self.assertIn("[你近期留在心里的想法]", connor_prompt)
        self.assertIn("橘猫", connor_prompt)
        self.assertIn("不要重复再提", aion_prompt)
        self.assertLess(aion_prompt.index("不要重复再提"), aion_prompt.index("湖边风声"))
        self.assertTrue(aion_prompt.splitlines()[-1].endswith("湖边风声。"))

    async def test_five_way_thought_review_and_fallback_scheduling(self):
        t_keep = await recent_thoughts.save_recent_thought("aion", "刚才只聊了个开头的电影名字，想再看看。", source_action="web_roam")
        t_upd = await recent_thoughts.save_recent_thought("aion", "想研究一下手冲咖啡的水温。", source_action="web_roam")
        t_done = await recent_thoughts.save_recent_thought("aion", "好奇昨晚为什么突然停电了。", source_action="home_dynamics")
        t_fade = await recent_thoughts.save_recent_thought("aion", "三天前随手看到的一条热搜八卦。", source_action="web_roam")
        t_card = await recent_thoughts.save_recent_thought("aion", "以后我们每次周末散步都要带一壶热茶。", source_action="room_visit")
        t_priv = await recent_thoughts.save_recent_thought("aion", "我自己在房间里悄悄记下的一个小执念。", source_action="diary_browse")

        prep = await recent_thoughts.prepare_thought_review("aion")
        self.assertIsNotNone(prep)
        self.assertIn("thought_reviews", prep["prompt"])
        self.assertIn("memory_card", prep["prompt"])
        self.assertIn("private_note", prep["prompt"])

        fake_create_note = AsyncMock(return_value={"id": "rn_private_1", "status": "private"})
        with patch.object(rooms, "create_room_note", new=fake_create_note):
            stats = await recent_thoughts.apply_thought_reviews(
                "aion",
                [
                    {"id": t_keep["id"], "action": "keep", "reason": "只聊了开头"},
                    {"id": t_upd["id"], "action": "update", "updated_content": "想试一下 90 度浅烘手冲咖啡的口感。"},
                    {"id": t_done["id"], "action": "done", "reason": "已经聊透"},
                    {"id": t_fade["id"], "action": "fade", "reason": "过时了"},
                    {"id": t_card["id"], "action": "promote", "promote_target": "memory_card", "promoted_content": "和对方周末散步记得带一壶热茶。", "keywords": ["散步", "热茶"]},
                    {"id": t_priv["id"], "action": "promote", "promote_target": "private_note", "promoted_content": "只写给自己房间私人页的心事反思。", "promoted_title": "私人小记"},
                ],
                reviewed_ids=prep["ids"],
            )

        self.assertEqual(stats, {
            "kept": 1, "updated": 1, "done": 1, "faded": 1, "promoted_cards": 1, "promoted_private": 1,
        })
        fake_create_note.assert_awaited_once()
        self.assertEqual(fake_create_note.await_args.kwargs["status"], "private")
        self.assertEqual(fake_create_note.await_args.kwargs["readers"], [])

        active = await recent_thoughts.list_active_recent_thoughts("aion")
        self.assertEqual({x["id"] for x in active}, {t_keep["id"], t_upd["id"]})
        upd_row = next(x for x in active if x["id"] == t_upd["id"])
        self.assertIn("90 度浅烘", upd_row["content"])

        cards = await recent_thoughts.list_long_term_thought_cards("aion")
        self.assertEqual(1, len(cards))
        self.assertEqual("和对方周末散步记得带一壶热茶。", cards[0]["content"])

        # 刚 review 过 0 秒内不应触发兜底
        self.assertEqual([], await recent_thoughts.list_thoughts_needing_fallback_review("aion"))

        # 拨回 5 小时前且没有新聊天 -> 仍等待；加入新聊天后立刻到期
        old_ts = time.time() - 5 * 3600
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE recent_thoughts SET last_reviewed_at=?, updated_at=? WHERE id=?", (old_ts, old_ts, t_keep["id"]))
            await db.commit()
        self.assertEqual([], await recent_thoughts.list_thoughts_needing_fallback_review("aion"))

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT INTO messages VALUES ('m1','c1','user','聊一下刚才那部电影',?)", (old_ts + 60,))
            await db.commit()
        due = await recent_thoughts.list_thoughts_needing_fallback_review("aion")
        self.assertEqual([t_keep["id"]], [d["id"] for d in due])

        # autonomy 闲时兜底调用能正确消费 JSON 并把条目标记为 done
        with patch.object(autonomy, "_actor_context", new=AsyncMock(return_value=[{"role": "user", "content": "聊电影"}])), \
             patch.object(autonomy, "_call_actor", new=AsyncMock(return_value=f'{{"thought_reviews":[{{"id":"{t_keep["id"]}","action":"done","reason":"聊完了"}}]}}')):
            res = await autonomy._maybe_fallback_review_thoughts("aion")
        self.assertEqual(res["done"], 1)
        self.assertEqual([t_upd["id"]], [x["id"] for x in await recent_thoughts.list_active_recent_thoughts("aion")])

    async def test_study_promotion_retains_reference_without_copying_source(self):
        ref = "cr:" + "a" * 32 + ":text:4.8.20"
        for actor, table in [("aion", "memories"), ("connor", "chatroom_memories")]:
            thought = await recent_thoughts.save_recent_thought(
                actor, "我想去看看旧渡口的树。", source_action="study_visit", source_ref=ref)
            await recent_thoughts.promote_recent_thought(actor, thought["id"], target="memory_card", broadcast=False)
            async with aiosqlite.connect(self.db_path) as db:
                item = await (await db.execute(
                    f"SELECT content, evidence_summary FROM {table} WHERE evidence_summary LIKE ?", ("%" + ref,)
                )).fetchone()
            self.assertEqual(item[0], "我想去看看旧渡口的树。")
            self.assertTrue(item[1].endswith(ref))

    async def test_long_term_cards_crud_vector_recall_and_stage3_exclusion_for_both_actors(self):
        a_card = await recent_thoughts.create_long_term_thought_card(
            "aion", "记忆应当保留理解变化的过程，而不仅是当时的结论。", keywords="记忆,理解",
        )
        c_card = await recent_thoughts.create_long_term_thought_card(
            "connor", "周末想和对方一起去海边听傍晚的潮声。", keywords="海边,散步",
        )
        self.assertTrue(a_card["embedding_ready"])
        self.assertTrue(c_card["embedding_ready"])
        self.assertEqual("main", a_card["store"])
        self.assertEqual("chatroom", c_card["store"])
        self.assertEqual([], a_card["thought_edit_times"])
        self.assertEqual([], c_card["thought_edit_times"])

        # 语义召回可命中，Stage 3 近期条数补足必须跳过 lan_thought / lumi_thought
        a_recalled, _ = await memory.recall_memories("记忆和理解怎样变化", query_keywords=[], threshold=0.45)
        a_recent, _ = await memory.build_surfacing_memories(topic="", keywords=[], max_total=8)
        self.assertIn(a_card["id"], [m["id"] for m in a_recalled])
        self.assertNotIn(a_card["id"], [m["id"] for m in a_recent])

        c_recalled = await chatroom.recall_chatroom_memories("去海边听潮声", "connor_unified", "connor", [], threshold=0.45)
        c_recent, _ = await chatroom.build_surfacing_chatroom_memories(topic="", keywords=[], max_total=8)
        self.assertIn(c_card["id"], [m["id"] for m in c_recalled])
        self.assertNotIn(c_card["id"], [m["id"] for m in c_recent])

        # 原地修改并追加编辑时间点（保留创建时间 source_start_ts），格式化带身份前缀 + 建于/改于
        base_created = c_card["created_at"]
        edit1_ts = base_created + 3600
        edit2_ts = base_created + 7200
        with patch.object(recent_thoughts.time, "time", return_value=edit1_ts):
            updated_c = await recent_thoughts.update_long_term_thought_card(
                "connor", c_card["id"], "挑个晴朗傍晚一起去海边堤坝看日落。", keywords="海边,日落",
            )
        with patch.object(recent_thoughts.time, "time", return_value=edit2_ts):
            updated_c = await recent_thoughts.update_long_term_thought_card(
                "connor", c_card["id"], "挑个晴朗傍晚一起去海边堤坝看日落并听风声。", keywords="海边,日落",
            )
        self.assertEqual("挑个晴朗傍晚一起去海边堤坝看日落并听风声。", updated_c["content"])
        self.assertEqual("海边,日落", updated_c["keywords"])
        self.assertAlmostEqual(base_created, updated_c["source_start_ts"], places=3)
        self.assertEqual(2, len(updated_c["thought_edit_times"]))
        recalled_after = await chatroom.recall_chatroom_memories("海边堤坝看日落", "connor_unified", "connor", [], threshold=0.45)
        c_hit = next(m for m in recalled_after if m["id"] == c_card["id"])
        prompt_line = memory.format_recalled_memories_for_prompt([c_hit])
        self.assertTrue(prompt_line.startswith("- 来自Lumi的长期想法（建于 "))
        self.assertIn("，改于 ", prompt_line)
        self.assertNotIn("至", prompt_line)

        self.assertTrue(await recent_thoughts.archive_long_term_thought_card("aion", a_card["id"]))
        self.assertFalse(await recent_thoughts.archive_long_term_thought_card("aion", a_card["id"]))
        self.assertEqual([], await recent_thoughts.list_long_term_thought_cards("aion"))
        self.assertEqual(1, len(await recent_thoughts.list_long_term_thought_cards("connor")))

    async def test_recalled_thoughts_offer_work_originals_only_to_the_owner(self):
        import agent_delegation as delegation
        import context_builder

        root = Path(self.temp.name)
        mgr = delegation.AgentDelegationManager(base_dir=root / "delegation", uploads_dir=root / "uploads")
        mgr.record_heartbeat(delegation.DEFAULT_EXECUTOR_ID)
        task_ids = {}
        card_ids = {}
        with (
            patch.object(delegation, "_is_enabled", return_value=True),
            patch.object(delegation, "agent_delegation_mgr", mgr),
            patch.object(context_builder, "is_capability_enabled", return_value=True),
            patch.object(mgr, "_deliver_actor_message", AsyncMock()) as send,
        ):
            for actor, title in (("aion", "青色纸舟"), ("connor", "远处的钟")):
                task, err = mgr.create_task(actor=actor, kind="flow_music", title=title, intent="原创器乐")
                self.assertTrue(task, err)
                task_id = task_ids[actor] = task["id"]
                self.assertEqual(mgr.poll_next_dispatch()["task_id"], task_id)
                mgr.mark_dispatched(task_id, ok=True, external_session_id=f"{actor}-fixture")
                mgr.claim_generation(task_id, 1, None)
                path = Path(task["artifact_dir"]) / "track.mp3"
                path.write_bytes(b"ID3" + b"\0" * 24)
                report = mgr.receive_report(
                    task_id, status="done", summary="试听夹具", files=[str(path)], trigger_review=False,
                )
                verdict = {"decision": "keep", "recent_thought": "下次聊到旅行时，可以考虑发给她。"}
                if actor == "aion":
                    verdict["thought_card"] = {"content": "旅途中偶尔的安静很珍贵。", "keywords": "旅途,安静"}
                with patch.object(mgr, "_review_with_actor", AsyncMock(return_value=verdict)):
                    await mgr._review_and_finalize(task_id, report["report_id"])

                self.assertNotIn("考虑发给她", await recent_thoughts.take_recent_thoughts_for_chat(actor))
                refs = set()
                private_note = await recent_thoughts.take_recent_thoughts_for_chat(actor, work_refs=refs)
                self.assertIn("考虑发给她", private_note)
                self.assertEqual(refs, {task_id})
                self.assertIsNone(await recent_thoughts.save_recent_thought(
                    actor, "重试验收不应另起一条近期想法。", source_action=recent_thoughts.WORK_THOUGHT_ACTION,
                    source_ref=task_id,
                ))
                if actor == "aion":
                    card_ids[actor] = (await recent_thoughts.list_long_term_thought_cards(actor))[0]["id"]
                else:
                    notes = await recent_thoughts.list_active_recent_thoughts(actor)
                    self.assertEqual(len(notes), 1)
                    self.assertEqual(await recent_thoughts.list_long_term_thought_cards(actor), [])
                    promoted = await recent_thoughts.promote_recent_thought(
                        actor, notes[0]["id"], target="memory_card", keywords="旅途,分享",
                    )
                    card_ids[actor] = promoted["ref_id"]

            self.assertEqual(mgr.work_context("aion", "海边的风景"), "")
            aion_recalled, _ = await memory.recall_memories("海边的风景", query_keywords=[], threshold=0.45)
            connor_recalled = await chatroom.recall_chatroom_memories(
                "海边的风景", "connor_unified", "connor", [], threshold=0.45,
            )
            for actor, other, recalled in (
                ("aion", "connor", aion_recalled), ("connor", "aion", connor_recalled),
            ):
                self.assertIn(card_ids[actor], {m["id"] for m in recalled})
                hint = await context_builder.recalled_work_hint(actor, recalled)
                self.assertIn(task_ids[actor], hint["content"])
                self.assertIn("不必分享", hint["content"])
                self.assertNotIn(task_ids[other], hint["content"])
                self.assertIsNone(await context_builder.recalled_work_hint(other, recalled))
            send.assert_not_awaited()

    async def test_recent_thought_3day_dedup_blocks_done_faded_promoted_but_allows_archived(self):
        t_done = await recent_thoughts.save_recent_thought(
            "aion", "想去看一场晚风里的露天电影。", source_action="web_roam"
        )
        t_fade = await recent_thoughts.save_recent_thought(
            "aion", "想试试周末凌晨烤全麦吐司。", source_action="web_roam"
        )
        t_prom = await recent_thoughts.save_recent_thought(
            "aion", "以后每次旅行都要寄一张明信片。", source_action="room_visit"
        )
        t_arch = await recent_thoughts.save_recent_thought(
            "aion", "偶尔想在阳台上发呆二十分钟。", source_action="diary_browse"
        )

        await recent_thoughts.apply_thought_reviews(
            "aion",
            [
                {"id": t_done["id"], "action": "done"},
                {"id": t_fade["id"], "action": "fade"},
            ],
            reviewed_ids=[t_done["id"], t_fade["id"]],
        )
        promoted = await recent_thoughts.promote_recent_thought(
            "aion", t_prom["id"], target="memory_card", keywords="明信片", broadcast=False
        )
        self.assertIsNotNone(promoted)
        self.assertTrue(await recent_thoughts.archive_recent_thought("aion", t_arch["id"]))

        self.assertIsNone(await recent_thoughts.save_recent_thought(
            "aion", "想去看一场晚风里的露天电影。", source_action="web_roam"
        ))
        self.assertIsNone(await recent_thoughts.save_recent_thought(
            "aion", "想试试周末凌晨烤全麦吐司。", source_action="web_roam"
        ))
        self.assertIsNone(await recent_thoughts.save_recent_thought(
            "aion", "以后每次旅行都要寄一张明信片。", source_action="room_visit"
        ))
        readded = await recent_thoughts.save_recent_thought(
            "aion", "偶尔想在阳台上发呆二十分钟。", source_action="diary_browse"
        )
        self.assertIsNotNone(readded)
        self.assertNotEqual(t_arch["id"], readded["id"])

    async def test_concurrent_promote_recent_thought_only_promotes_once_and_rolls_back_on_error(self):
        import asyncio

        t_race = await recent_thoughts.save_recent_thought(
            "aion", "同一条想法并发升格时只允许成功一张长期卡。", source_action="web_roam"
        )
        orig_create = recent_thoughts.create_long_term_thought_card

        async def slow_create(*args, **kwargs):
            await asyncio.sleep(0.05)
            return await orig_create(*args, **kwargs)

        with patch.object(recent_thoughts, "create_long_term_thought_card", side_effect=slow_create):
            r1, r2 = await asyncio.gather(
                recent_thoughts.promote_recent_thought("aion", t_race["id"], target="memory_card", broadcast=False),
                recent_thoughts.promote_recent_thought("aion", t_race["id"], target="memory_card", broadcast=False),
            )

        results = [r for r in (r1, r2) if r is not None]
        self.assertEqual(1, len(results))
        async with aiosqlite.connect(self.db_path) as db:
            card_cnt = await (await db.execute("SELECT COUNT(*) FROM memories WHERE type='lan_thought'")).fetchone()
            row_status = await (await db.execute("SELECT status FROM recent_thoughts WHERE id=?", (t_race["id"],))).fetchone()
        self.assertEqual(1, card_cnt[0])
        self.assertEqual("promoted", row_status[0])

        # 创建返回 None 时回滚为 active；抛异常时回滚为原状态 resting
        t_none = await recent_thoughts.save_recent_thought("aion", "升格返回空时应回滚状态。", source_action="web_roam")
        with patch.object(recent_thoughts, "create_long_term_thought_card", new=AsyncMock(return_value=None)):
            self.assertIsNone(await recent_thoughts.promote_recent_thought(
                "aion", t_none["id"], target="memory_card", broadcast=False
            ))
        async with aiosqlite.connect(self.db_path) as db:
            st_none = await (await db.execute("SELECT status FROM recent_thoughts WHERE id=?", (t_none["id"],))).fetchone()
        self.assertEqual("active", st_none[0])

        t_err = await recent_thoughts.save_recent_thought("aion", "升格抛错时应回滚为 resting。", source_action="web_roam")
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE recent_thoughts SET status='resting' WHERE id=?", (t_err["id"],))
            await db.commit()
        with patch.object(recent_thoughts, "create_long_term_thought_card", new=AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await recent_thoughts.promote_recent_thought(
                    "aion", t_err["id"], target="memory_card", broadcast=False
                )
        async with aiosqlite.connect(self.db_path) as db:
            st_err = await (await db.execute("SELECT status FROM recent_thoughts WHERE id=?", (t_err["id"],))).fetchone()
        self.assertEqual("resting", st_err[0])

    async def test_update_long_term_thought_card_preserves_embedding_when_embedding_fails_or_unchanged(self):
        created = await recent_thoughts.create_long_term_thought_card(
            "aion", "保留向量测试卡最初的正文。", keywords="测试"
        )
        self.assertTrue(created["embedding_ready"])
        async with aiosqlite.connect(self.db_path) as db:
            orig_blob = (await (await db.execute("SELECT embedding FROM memories WHERE id=?", (created["id"],))).fetchone())[0]
        self.assertIsNotNone(orig_blob)

        self.embedding.return_value = None
        same_content = await recent_thoughts.update_long_term_thought_card(
            "aion", created["id"], "保留向量测试卡最初的正文。", keywords="更新标签"
        )
        self.assertTrue(same_content["embedding_ready"])
        self.assertFalse(same_content["embedding_stale"])
        async with aiosqlite.connect(self.db_path) as db:
            kept_blob = (await (await db.execute("SELECT embedding FROM memories WHERE id=?", (created["id"],))).fetchone())[0]
        self.assertEqual(orig_blob, kept_blob)

        changed_content = await recent_thoughts.update_long_term_thought_card(
            "aion", created["id"], "正文已改变但向量服务暂时失败。", keywords="新标签"
        )
        self.assertFalse(changed_content["embedding_ready"])
        self.assertTrue(changed_content["embedding_stale"])
        reloaded = [c for c in await recent_thoughts.list_long_term_thought_cards("aion") if c["id"] == created["id"]]
        self.assertEqual(1, len(reloaded))
        self.assertTrue(reloaded[0]["embedding_stale"])
        async with aiosqlite.connect(self.db_path) as db:
            preserved_blob = (await (await db.execute("SELECT embedding FROM memories WHERE id=?", (created["id"],))).fetchone())[0]
        self.assertEqual(orig_blob, preserved_blob)

        # 向量恢复后再次保存应清除持久化 stale 标记
        self.embedding.return_value = [0.25, 0.75]
        healed = await recent_thoughts.update_long_term_thought_card(
            "aion", created["id"], "向量恢复后重新保存的正文。", keywords="恢复"
        )
        self.assertFalse(healed["embedding_stale"])
        reloaded_healed = [c for c in await recent_thoughts.list_long_term_thought_cards("aion") if c["id"] == created["id"]]
        self.assertFalse(reloaded_healed[0]["embedding_stale"])

    async def test_concurrent_thought_updates_conflict_409_and_date_guard(self):
        import asyncio
        from datetime import date
        from fastapi import HTTPException
        import database
        from routes import memory_library

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS sync_events ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL, "
                "entity_type TEXT NOT NULL DEFAULT '', entity_id TEXT NOT NULL DEFAULT '', "
                "payload TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL)"
            )
            await db.commit()

        with patch.object(database, "get_db", side_effect=self.connect), \
             patch.object(memory_library, "get_db", side_effect=self.connect):
            created = await recent_thoughts.create_long_term_thought_card(
                "connor", "最初的想法版本。", keywords="想法"
            )
            base_created = created["created_at"]
            t1 = base_created + 1800
            t2 = base_created + 3600

            entered = asyncio.Event()
            release = asyncio.Event()

            async def slow_first_embedding(text):
                if "并发版本A" in text:
                    entered.set()
                    await release.wait()
                return [0.4, 0.6]

            with patch("recent_thoughts.time.time", return_value=t1), \
                 patch("routes.memory_library.time.time", return_value=t1), \
                 patch("memory.get_embedding", side_effect=slow_first_embedding), \
                 patch("routes.memory_library.get_embedding", side_effect=slow_first_embedding):
                task_first = asyncio.create_task(
                    recent_thoughts.update_long_term_thought_card("connor", created["id"], "并发版本A")
                )
                await entered.wait()
                res_b = await memory_library.update_memory(
                    "chatroom",
                    created["id"],
                    memory_library.MemoryWrite(
                        content="抢先提交版本B",
                        memory_kind="lumi_thought",
                        keywords="新版",
                        importance=0.9,
                        date=date(2025, 1, 2),
                    ),
                )
                self.assertTrue(res_b["ok"])
                release.set()
                with self.assertRaises(recent_thoughts.ThoughtCardConflictError):
                    await task_first

            async with database.get_db() as db:
                row = await (await db.execute(
                    "SELECT content, source_start_ts, source_end_ts, thought_edit_times FROM chatroom_memories WHERE id=?",
                    (created["id"],),
                )).fetchone()
            self.assertEqual("抢先提交版本B", row[0])
            self.assertAlmostEqual(base_created, row[1], places=3)
            self.assertAlmostEqual(t1, row[2], places=3)
            self.assertEqual([t1], memory._parse_thought_edit_times(row[3]))

            # 记忆库入口遇到并发改动也返回 409
            entered2 = asyncio.Event()
            release2 = asyncio.Event()

            async def slow_lib_embedding(text):
                if "版本C-冲突" in text:
                    entered2.set()
                    await release2.wait()
                return [0.5, 0.5]

            with patch("recent_thoughts.time.time", return_value=t2), \
                 patch("routes.memory_library.time.time", return_value=t2), \
                 patch("memory.get_embedding", side_effect=slow_lib_embedding), \
                 patch("routes.memory_library.get_embedding", side_effect=slow_lib_embedding):
                task_lib = asyncio.create_task(
                    memory_library.update_memory(
                        "chatroom",
                        created["id"],
                        memory_library.MemoryWrite(content="版本C-冲突", memory_kind="lumi_thought"),
                    )
                )
                await entered2.wait()
                updated_b2 = await recent_thoughts.update_long_term_thought_card(
                    "connor", created["id"], "再次修订版本B2", keywords="再次"
                )
                self.assertEqual(2, len(updated_b2["thought_edit_times"]))
                release2.set()
                with self.assertRaises(HTTPException) as ctx:
                    await task_lib
                self.assertEqual(409, ctx.exception.status_code)

            # 仅改 keywords 不改正文时，不伪造修订时间点，也不覆盖历史列表与基准
            with patch("routes.memory_library.time.time", return_value=t2 + 900):
                await memory_library.update_memory(
                    "chatroom",
                    created["id"],
                    memory_library.MemoryWrite(
                        content="再次修订版本B2",
                        memory_kind="lumi_thought",
                        keywords="仅改标签",
                        importance=0.95,
                        date=date(2025, 1, 2),
                    ),
                )
            async with database.get_db() as db:
                row2 = await (await db.execute(
                    "SELECT source_start_ts, source_end_ts, thought_edit_times FROM chatroom_memories WHERE id=?",
                    (created["id"],),
                )).fetchone()
            self.assertAlmostEqual(base_created, row2[0], places=3)
            self.assertAlmostEqual(t2, row2[1], places=3)
            self.assertEqual([t1, t2], memory._parse_thought_edit_times(row2[2]))

            # 仅改关键词且正文不变时的并发编辑也应命中整行版本冲突返回 409
            kw_entered = asyncio.Event()
            kw_release = asyncio.Event()
            orig_ensure_rev = memory_library._ensure_review_columns
            ensure_calls = 0

            async def pause_on_second_ensure(db, table=None):
                nonlocal ensure_calls
                ensure_calls += 1
                if ensure_calls == 2:
                    kw_entered.set()
                    await kw_release.wait()
                return await orig_ensure_rev(db, table)

            with patch.object(memory_library, "_ensure_review_columns", side_effect=pause_on_second_ensure):
                task_kw_a = asyncio.create_task(
                    memory_library.update_memory(
                        "chatroom",
                        created["id"],
                        memory_library.MemoryWrite(
                            content="再次修订版本B2",
                            memory_kind="lumi_thought",
                            keywords="并发关键词A",
                        ),
                    )
                )
                await kw_entered.wait()
                res_kw_b = await recent_thoughts.update_long_term_thought_card(
                    "connor", created["id"], "再次修订版本B2", keywords="先提交关键词B"
                )
                self.assertEqual("先提交关键词B", res_kw_b["keywords"])
                kw_release.set()
                with self.assertRaises(HTTPException) as ctx_kw:
                    await task_kw_a
                self.assertEqual(409, ctx_kw.exception.status_code)

            # 想法卡改为普通记忆并带 date 时，也不得用 date 覆写创建基准或抹掉历史修订点
            await memory_library.update_memory(
                "chatroom",
                created["id"],
                memory_library.MemoryWrite(
                    content="再次修订版本B2",
                    memory_kind="long_term",
                    keywords="降为普通记忆",
                    date=date(2020, 1, 1),
                ),
            )
            async with database.get_db() as db:
                row3 = await (await db.execute(
                    "SELECT memory_kind, source_start_ts, source_end_ts, thought_edit_times FROM chatroom_memories WHERE id=?",
                    (created["id"],),
                )).fetchone()
            self.assertEqual("long_term", row3[0])
            self.assertAlmostEqual(base_created, row3[1], places=3)
            self.assertAlmostEqual(t2, row3[2], places=3)
            self.assertEqual([t1, t2], memory._parse_thought_edit_times(row3[3]))

            # 普通记忆在编辑并发窗口内被转成想法卡时，旧普通编辑应返回 409
            async with database.get_db() as db:
                await db.execute(
                    "INSERT INTO chatroom_memories (id, room_id, scope, content, keywords, importance, created_at, memory_kind, archive_state) "
                    "VALUES ('norm_to_thought', 'connor_unified', 'connor', '一条普通日记记忆。', '日常', 0.5, ?, 'daily', 'active')",
                    (base_created,),
                )
                await db.commit()

            promote_entered = asyncio.Event()
            promote_release = asyncio.Event()
            norm_calls = 0

            async def pause_normal_branch(db, table=None):
                nonlocal norm_calls
                norm_calls += 1
                if norm_calls == 2:
                    promote_entered.set()
                    await promote_release.wait()
                return await orig_ensure_rev(db, table)

            with patch.object(memory_library, "_ensure_review_columns", side_effect=pause_normal_branch):
                task_norm = asyncio.create_task(
                    memory_library.update_memory(
                        "chatroom",
                        "norm_to_thought",
                        memory_library.MemoryWrite(
                            content="一条普通日记记忆。",
                            memory_kind="daily",
                            date=date(2021, 5, 1),
                        ),
                    )
                )
                await promote_entered.wait()
                async with database.get_db() as db:
                    await db.execute(
                        "UPDATE chatroom_memories SET memory_kind='lumi_thought' WHERE id='norm_to_thought'"
                    )
                    await db.commit()
                promote_release.set()
                with self.assertRaises(HTTPException) as ctx_norm:
                    await task_norm
                self.assertEqual(409, ctx_norm.exception.status_code)

    async def test_promoting_ordinary_range_does_not_invent_thought_revision(self):
        from routes import memory_library

        base_ts = 1_700_000_000.0
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO chatroom_memories "
                "(id, room_id, scope, content, created_at, source_start_ts, source_end_ts, memory_kind) "
                "VALUES ('ordinary_range', 'connor_unified', 'connor', '原本是普通记忆', ?, ?, ?, 'daily')",
                (base_ts, base_ts, base_ts + 3600),
            )
            await db.commit()
        with patch.object(memory_library, "get_db", side_effect=self.connect), \
             patch.object(memory_library, "_broadcast", new=AsyncMock()):
            await memory_library.update_memory(
                "chatroom", "ordinary_range",
                memory_library.MemoryWrite(content="原本是普通记忆", memory_kind="lumi_thought"),
            )
        item = next(card for card in await recent_thoughts.list_long_term_thought_cards("connor")
                    if card["id"] == "ordinary_range")
        self.assertEqual(item["source_start_ts"], base_ts)
        self.assertEqual(item["source_end_ts"], base_ts)
        self.assertEqual(item["thought_edit_times"], [])
        self.assertNotIn("改于", item["memory_time_label"])

    async def test_apply_thought_reviews_isolates_per_entry_exception(self):
        t_bad = await recent_thoughts.save_recent_thought("aion", "第一条在回看时主动抛异常。", source_action="web_roam")
        t_ok = await recent_thoughts.save_recent_thought("aion", "第二条正常标记完成不受连累。", source_action="web_roam")

        with patch.object(recent_thoughts, "promote_recent_thought", new=AsyncMock(side_effect=RuntimeError("bad entry"))):
            stats = await recent_thoughts.apply_thought_reviews(
                "aion",
                [
                    {"id": t_bad["id"], "action": "promote", "promote_target": "memory_card"},
                    {"id": t_ok["id"], "action": "done", "reason": "聊完了"},
                ],
                reviewed_ids=[t_bad["id"], t_ok["id"]],
            )

        self.assertEqual(1, stats["kept"])
        self.assertEqual(1, stats["done"])
        async with aiosqlite.connect(self.db_path) as db:
            st_ok = await (await db.execute("SELECT status FROM recent_thoughts WHERE id=?", (t_ok["id"],))).fetchone()
        self.assertEqual("done", st_ok[0])

    async def test_stale_promoting_recovers_prev_status_or_existing_card_and_allows_archive(self):
        # 1) 卡在 promoting 超过租约且未建卡时，按 prev_status 回收（resting 回到 resting），并允许手动归档
        t_rest = await recent_thoughts.save_recent_thought("aion", "中途崩溃前原本在 resting 的想法。", source_action="web_roam")
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE recent_thoughts SET status='promoting', prev_status='resting', updated_at=? WHERE id=?",
                (time.time() - 400.0, t_rest["id"]),
            )
            await db.commit()
        active_rows = await recent_thoughts.list_active_recent_thoughts("aion", limit=10)
        matched = [r for r in active_rows if r["id"] == t_rest["id"]]
        self.assertEqual(1, len(matched))
        self.assertEqual("resting", matched[0]["status"])

        t_arch = await recent_thoughts.save_recent_thought("aion", "卡在 promoting 时应支持手动归档清理。", source_action="web_roam")
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE recent_thoughts SET status='promoting', updated_at=? WHERE id=?", (time.time(), t_arch["id"]))
            await db.commit()
        self.assertTrue(await recent_thoughts.archive_recent_thought("aion", t_arch["id"]))

        # 2) 若卡片已落库后进程崩溃于 promoting，租约回收时应直接补完 promoted 而非重新降级建重卡
        t_card = await recent_thoughts.save_recent_thought("aion", "建卡已提交但状态未写回的崩溃场景。", source_action="web_roam")
        card = await recent_thoughts.create_long_term_thought_card(
            "aion", t_card["content"], source_ref=f"thought_promote:{t_card['id']}"
        )
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE recent_thoughts SET status='promoting', prev_status='active', updated_at=? WHERE id=?",
                (time.time() - 400.0, t_card["id"]),
            )
            await db.commit()
        await recent_thoughts.list_active_recent_thoughts("aion", limit=10)
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT status, promoted_ref_id FROM recent_thoughts WHERE id=?",
                (t_card["id"],),
            )).fetchone()
        self.assertEqual(("promoted", card["id"]), row)

    async def test_promote_cleans_up_orphan_card_when_final_status_write_fails(self):
        t_fail = await recent_thoughts.save_recent_thought("aion", "建卡后最后一次回写状态失败应清掉孤儿卡。", source_action="web_roam")
        real_get_db = recent_thoughts.get_db

        class WrappedCtx:
            def __init__(self):
                self._ctx = real_get_db()
                self._db = None

            async def __aenter__(self):
                self._db = await self._ctx.__aenter__()
                orig_execute = self._db.execute

                async def wrapped_execute(sql, params=()):
                    if "SET status='promoted'" in sql:
                        raise RuntimeError("disk I/O error")
                    return await orig_execute(sql, params)

                self._db.execute = wrapped_execute
                return self._db

            async def __aexit__(self, exc_type, exc, tb):
                return await self._ctx.__aexit__(exc_type, exc, tb)

        with patch.object(recent_thoughts, "get_db", side_effect=lambda: WrappedCtx()):
            with self.assertRaises(RuntimeError):
                await recent_thoughts.promote_recent_thought(
                    "aion", t_fail["id"], target="memory_card", broadcast=False
                )

        async with aiosqlite.connect(self.db_path) as db:
            card_cnt = await (await db.execute("SELECT COUNT(*) FROM memories WHERE type='lan_thought'")).fetchone()
            st_fail = await (await db.execute("SELECT status FROM recent_thoughts WHERE id=?", (t_fail["id"],))).fetchone()
        self.assertEqual(0, card_cnt[0])
        self.assertEqual("active", st_fail[0])

    async def test_promote_private_note_cleans_up_orphan_when_post_commit_readback_fails(self):
        import rooms
        t_note = await recent_thoughts.save_recent_thought("aion", "记笔记提交后回读抛错应清掉孤儿笔记。", source_action="web_roam")

        async def insert_then_fail(owner_id, **kwargs):
            async with aiosqlite.connect(self.db_path) as db:
                await rooms.ensure_rooms_schema(db)
                await db.execute(
                    "INSERT INTO room_notes (id, owner_id, status, title, content, source_type, source_ref, created_at, updated_at) "
                    "VALUES (?, ?, 'private', ?, ?, ?, ?, ?, ?)",
                    ("rn_orphan_1", owner_id, kwargs.get("title", ""), kwargs.get("content", ""),
                     kwargs.get("source_type", ""), kwargs.get("source_ref", ""), time.time(), time.time()),
                )
                await db.commit()
            raise RuntimeError("post-commit readback failed")

        with patch.object(rooms, "create_room_note", side_effect=insert_then_fail):
            with self.assertRaises(RuntimeError):
                await recent_thoughts.promote_recent_thought(
                    "aion", t_note["id"], target="private_note", broadcast=False
                )

        async with aiosqlite.connect(self.db_path) as db:
            note_cnt = await (await db.execute("SELECT COUNT(*) FROM room_notes WHERE source_ref=?", (t_note["id"],))).fetchone()
            st_note = await (await db.execute("SELECT status FROM recent_thoughts WHERE id=?", (t_note["id"],))).fetchone()
        self.assertEqual(0, note_cnt[0])
        self.assertEqual("active", st_note[0])

    async def test_autonomy_fallback_review_merges_two_json_objects(self):
        t_fb = await recent_thoughts.save_recent_thought("aion", "闲时兜底双 JSON 输出也应成功重判。", source_action="web_roam")
        two_json = '{"note":"ignored"}\n{"thought_reviews":[{"id":"' + t_fb["id"] + '","action":"done","reason":"聊完"}]}'
        with patch.object(recent_thoughts, "list_thoughts_needing_fallback_review", new=AsyncMock(return_value=[t_fb])), \
             patch.object(autonomy, "_actor_context", new=AsyncMock(return_value=[])), \
             patch.object(autonomy, "_call_actor", new=AsyncMock(return_value=two_json)):
            stats = await autonomy._maybe_fallback_review_thoughts("aion")
        self.assertIsNotNone(stats)
        self.assertEqual(1, stats["done"])

    async def test_digest_applies_thought_reviews_even_when_zero_memories_created(self):
        import json as _json
        import database
        import memory

        await database.init_db()
        t_item = await recent_thoughts.save_recent_thought("aion", "零记忆组也应执行想法重判。", source_action="web_roam")
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript("""
                CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, title TEXT);
                CREATE TABLE IF NOT EXISTS chatroom_rooms (id TEXT PRIMARY KEY, type TEXT, updated_at REAL);
            """)
            await db.commit()
            # 与启动时相同：旧结构聊天室先迁移到成员表，再按成员判定读写。
            await scene_migration.migrate(db)
            for tbl in ("messages", "chatroom_messages"):
                cols = {r[1] for r in await (await db.execute(f"PRAGMA table_info({tbl})")).fetchall()}
                if "attachments" not in cols:
                    await db.execute(f"ALTER TABLE {tbl} ADD COLUMN attachments TEXT")
            await db.execute("INSERT OR IGNORE INTO conversations (id, title) VALUES ('conv_z', '日常')")
            await db.execute("INSERT INTO messages (id, conv_id, role, content, created_at) VALUES ('mz1', 'conv_z', 'user', '随便聊聊今天天气不错', 50)")
            await db.execute("INSERT INTO messages (id, conv_id, role, content, created_at) VALUES ('mz2', 'conv_z', 'assistant', '是呀，阳光很好。', 51)")
            await db.commit()

        async def fake_ai(prompt, model_key, trace_label=""):
            return _json.dumps({
                "memories": [],
                "discard_summary": "纯日常寒暄",
                "thought_reviews": [{"id": t_item["id"], "action": "done", "reason": "已聊完"}],
            }, ensure_ascii=False)

        with patch.object(memory, "load_digest_anchor", return_value=10), \
             patch.object(memory, "_get_active_model_and_conv", AsyncMock(return_value=("test", "conv_z"))), \
             patch.object(memory, "_split_into_groups", return_value=[[
                 {"id": "mz1", "role": "user", "content": "随便聊聊今天天气不错", "created_at": 50, "_source_id": "private:mz1"},
                 {"id": "mz2", "role": "assistant", "content": "是呀，阳光很好。", "created_at": 51, "_source_id": "private:mz2"},
             ]]), \
             patch("ai_providers.simple_ai_call", side_effect=fake_ai):
            await memory._do_digest(min_messages=0)

        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute("SELECT status FROM recent_thoughts WHERE id=?", (t_item["id"],))).fetchone()
        self.assertEqual("done", row[0])

    async def test_expired_thoughts_stay_visible_until_ai_reviews_and_can_renew_or_dispose(self):
        t_keep = await recent_thoughts.save_recent_thought("aion", "我想记住那家巷口旧书店的名字。", source_action="web_roam")
        t_upd = await recent_thoughts.save_recent_thought("aion", "下次逛超市记得看一眼有没有青柠味气泡水。", source_action="home_dynamics")
        t_del = await recent_thoughts.save_recent_thought("aion", "前阵子随手记的一条过期促销信息。", source_action="web_roam")
        t_priv = await recent_thoughts.save_recent_thought("aion", "只属于我自己的那点悄悄话和反思。", source_action="diary_browse")
        t_card = await recent_thoughts.save_recent_thought("aion", "每次下雨天都喜欢一起听爵士乐煮热红酒。", source_action="room_visit")
        t_omit = await recent_thoughts.save_recent_thought("aion", "过阵子想问问对方那本推理小说看完没有。", source_action="river_browse")
        t_fresh = await recent_thoughts.save_recent_thought("aion", "今天新冒出来的一条还没满期的念头。", source_action="web_roam")

        now = time.time()
        old_created = now - 15 * 86400
        expired_at = now - 600
        before_expiry_review = now - 3600  # 1 小时前，但早于 expires_at（到期后尚未问过）
        expired_ids = [t_keep["id"], t_upd["id"], t_del["id"], t_priv["id"], t_card["id"], t_omit["id"]]
        async with aiosqlite.connect(self.db_path) as db:
            for tid in expired_ids:
                await db.execute(
                    "UPDATE recent_thoughts SET created_at=?, updated_at=?, expires_at=?, last_reviewed_at=? WHERE id=?",
                    (old_created, old_created, expired_at, before_expiry_review, tid),
                )
            await db.commit()

        # 满 14 天不再静默变 faded：活跃列表与聊天注入仍照常显示，且标出 needs_expiry_review=True
        active = await recent_thoughts.list_active_recent_thoughts("aion", limit=20)
        active_map = {item["id"]: item for item in active}
        self.assertEqual(set(active_map), {*expired_ids, t_fresh["id"]})
        for tid in expired_ids:
            self.assertEqual("active", active_map[tid]["status"])
            self.assertTrue(active_map[tid]["needs_expiry_review"])
        self.assertFalse(active_map[t_fresh["id"]]["needs_expiry_review"])

        # 聊天注入窗口最多 5 条，若全是到期条目也会照常注入
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE recent_thoughts SET updated_at=? WHERE id=?", (old_created - 10, t_fresh["id"]))
            await db.commit()
        chat_prompt = await recent_thoughts.take_recent_thoughts_for_chat("aion", limit=5)
        self.assertIn("巷口旧书店", chat_prompt)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE recent_thoughts SET updated_at=? WHERE id=?", (now, t_fresh["id"]))
            await db.commit()

        # 无新聊天、且 1 小时前（早于到期时刻）刚查过，也必须立刻进入待确认清单
        due = await recent_thoughts.list_thoughts_needing_fallback_review("aion")
        self.assertEqual(set(expired_ids), {item["id"] for item in due})

        # prepare_thought_review 必须把到期条目排在最前面并标记
        prep = await recent_thoughts.prepare_thought_review("aion", limit=6)
        self.assertIsNotNone(prep)
        self.assertEqual(set(prep["ids"]), set(expired_ids))
        self.assertEqual(set(prep["expired_ids"]), set(expired_ids))
        self.assertNotIn(t_fresh["id"], prep["ids"])
        self.assertIn("[已满14天·请确认去留]", prep["prompt"])
        self.assertIn('"private_note"', prep["prompt"])
        self.assertIn('"memory_card"', prep["prompt"])

        fake_create_note = AsyncMock(return_value={"id": "rn_priv_exp", "status": "private"})
        keep_updated_before = active_map[t_keep["id"]]["updated_at"]
        with patch.object(rooms, "create_room_note", new=fake_create_note):
            stats = await recent_thoughts.apply_thought_reviews(
                "aion",
                [
                    {"id": t_keep["id"], "action": "keep", "reason": "还想留着"},
                    {"id": t_upd["id"], "action": "update", "updated_content": "顺便看看有没有青柠或白桃味气泡水。"},
                    {"id": t_del["id"], "action": "delete", "reason": "促销早结束了"},
                    {"id": t_priv["id"], "action": "promote", "promote_target": "private_note", "promoted_title": "悄悄话"},
                    {"id": t_card["id"], "action": "promote", "promote_target": "memory_card", "keywords": ["雨天", "爵士乐"]},
                ],
                reviewed_ids=prep["ids"],
                now=now,
            )

        self.assertEqual(stats, {
            "kept": 1, "updated": 1, "done": 0, "faded": 1, "promoted_cards": 1, "promoted_private": 1,
        })
        fake_create_note.assert_awaited_once()
        self.assertEqual("private", fake_create_note.await_args.kwargs["status"])

        after_active = {item["id"]: item for item in await recent_thoughts.list_active_recent_thoughts("aion", limit=20)}
        self.assertEqual(set(after_active), {t_keep["id"], t_upd["id"], t_omit["id"], t_fresh["id"]})

        # 1) keep：再续 14 天，updated_at 保持不动
        self.assertFalse(after_active[t_keep["id"]]["needs_expiry_review"])
        self.assertAlmostEqual(now + recent_thoughts.LIFETIME_SECONDS, after_active[t_keep["id"]]["expires_at"], delta=5)
        self.assertAlmostEqual(keep_updated_before, after_active[t_keep["id"]]["updated_at"], places=3)

        # 2) update：改写内容并重新计时 14 天
        self.assertFalse(after_active[t_upd["id"]]["needs_expiry_review"])
        self.assertIn("白桃味气泡水", after_active[t_upd["id"]]["content"])
        self.assertAlmostEqual(now + recent_thoughts.LIFETIME_SECONDS, after_active[t_upd["id"]]["expires_at"], delta=5)

        # 3) delete 别称映射到 faded；5) memory_card 写入长期卡
        async with aiosqlite.connect(self.db_path) as db:
            del_status = (await (await db.execute("SELECT status FROM recent_thoughts WHERE id=?", (t_del["id"],))).fetchone())[0]
        self.assertEqual("faded", del_status)
        cards = await recent_thoughts.list_long_term_thought_cards("aion")
        self.assertEqual(1, len(cards))
        self.assertIn("爵士乐煮热红酒", cards[0]["content"])

        # 6) 模型省略的 t_omit 绝不能偷偷续期，且 4 小时内受冷却保护，过冷却后再提醒
        self.assertTrue(after_active[t_omit["id"]]["needs_expiry_review"])
        self.assertAlmostEqual(expired_at, after_active[t_omit["id"]]["expires_at"], places=3)
        self.assertEqual([], await recent_thoughts.list_thoughts_needing_fallback_review("aion"))

        cooldown_passed = time.time() - 5 * 3600
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE recent_thoughts SET last_reviewed_at=? WHERE id=?", (cooldown_passed, t_omit["id"]))
            await db.commit()
        due_again = await recent_thoughts.list_thoughts_needing_fallback_review("aion")
        self.assertEqual([t_omit["id"]], [item["id"] for item in due_again])

        # autonomy 兜底整理能带上 14 天确认提醒并把 t_omit 续期
        captured_prompts = []

        async def fake_call_actor(_actor, msgs):
            captured_prompts.append(msgs[-1]["content"])
            return f'{{"thought_reviews":[{{"id":"{t_omit["id"]}","action":"keep","reason":"还没问呢"}}]}}'

        with patch.object(autonomy, "_actor_context", new=AsyncMock(return_value=[{"role": "user", "content": "日常"}])), \
             patch.object(autonomy, "_call_actor", side_effect=fake_call_actor):
            fb_stats = await autonomy._maybe_fallback_review_thoughts("aion")
        self.assertEqual(1, fb_stats["kept"])
        self.assertIn("放满 14 天", captured_prompts[0])
        self.assertIn("[已满14天·请确认去留]", captured_prompts[0])
        final_active = {item["id"]: item for item in await recent_thoughts.list_active_recent_thoughts("aion", limit=20)}
        self.assertFalse(final_active[t_omit["id"]]["needs_expiry_review"])

    async def test_thought_review_prompt_and_promote_keywords(self):
        t_kw = await recent_thoughts.save_recent_thought(
            "aion", "以后聊到小王子和书房图纸时，记得延续折页手账的思路。", source_action="web_roam"
        )
        ctx = await recent_thoughts.prepare_thought_review("aion", limit=5)
        self.assertIsNotNone(ctx)
        self.assertIn('"keywords":""', ctx["prompt"])
        self.assertIn("2～4 个逗号分隔的具体主题词", ctx["prompt"])

        stats = await recent_thoughts.apply_thought_reviews(
            "aion",
            [{
                "id": t_kw["id"],
                "action": "promote",
                "promote_target": "memory_card",
                "promoted_content": "聊到《小王子》和书房图纸时，延续折页手账的思路。",
                "keywords": "小王子, 书房图纸, 折页手账",
                "reason": "值得长期记住",
            }],
            reviewed_ids=[t_kw["id"]],
        )
        self.assertEqual(1, stats["promoted_cards"])
        cards = await recent_thoughts.list_long_term_thought_cards("aion")
        self.assertEqual(1, len(cards))
        self.assertEqual("小王子, 书房图纸, 折页手账", cards[0]["keywords"])


class DiaryBrowseTests(unittest.IsolatedAsyncioTestCase):
    async def test_home_dynamics_can_choose_silence(self):
        with patch.object(autonomy, "_home_dynamics_snapshot", new=AsyncMock(return_value=("今天很安静", []))), \
             patch.object(autonomy, "_ask_actor_json", new=AsyncMock(return_value={
                 "after_read_action": "none", "reason": "暂时没有想说的",
             })), \
             patch.object(autonomy, "append_idle_event", new=AsyncMock(return_value={"id": "quiet_event"})), \
             patch("diary.save_diary_entry", new=AsyncMock()) as save:
            result = await autonomy._run_home_dynamics("aion")

        self.assertEqual("quiet_event", result["event"]["id"])
        save.assert_not_awaited()

    async def test_blank_home_dynamics_diary_is_not_filled_with_boilerplate(self):
        with patch("diary.save_diary_entry", new=AsyncMock()) as save:
            result = await autonomy._write_home_dynamics_diary(
                "aion", {"diary_title": "", "diary_content": ""}, "家庭时间轴"
            )
        self.assertIsNone(result)
        save.assert_not_awaited()

    async def test_actor_may_read_full_personal_diary_without_sharing(self):
        class Cursor:
            async def fetchone(self):
                return {
                    "id": "di_aion_1", "title": "旧日子", "mood": "平静",
                    "content": "这是我写给自己的一篇旧日记，里面有真正的正文。",
                    "created_at": 100000,
                }

        class Db:
            row_factory = None

            async def execute(self, sql, params):
                self_params = params
                assert self_params == ("aion",)
                assert "WHERE author=?" in sql
                return Cursor()

        class Context:
            async def __aenter__(self):
                return Db()

            async def __aexit__(self, *_args):
                return False

        with patch.object(autonomy, "get_db", return_value=Context()), \
             patch.object(autonomy, "_ask_actor_json", new=AsyncMock(return_value={
                 "reflection": "还记得这个时刻。", "recent_thought": "",
             })) as read, \
             patch.object(autonomy, "append_idle_event", new=AsyncMock(return_value={"id": "event_1"})):
            result = await autonomy._run_diary_browse("aion")

        self.assertEqual(result["read_diary_id"], "di_aion_1")
        self.assertEqual("", result["recent_thought"])
        prompt = read.await_args.args[1]
        self.assertIn("真正的正文", prompt)
        self.assertIn("不必把读后感发给用户", prompt)


if __name__ == "__main__":
    unittest.main()
