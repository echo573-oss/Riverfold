"""《河》与《记忆星云》写作期间只读历史记忆探索与新版创作提示词定向测试。

全部使用隔离临时库与合成数据，不触碰真实 data/chat.db 或发起真实外部模型调用。
"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import capabilities
import chatroom
import config
import database
import residents
import resident_scenes as scenes
from narrative import digest, runtime, sources, store
from narrative.runtime import Runtime
from narrative.works import NEBULA, RIVER


class NarrativeWritingExploreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(self._tmpdir.name)
        self._old = (database.DB_PATH, config.DB_PATH, config.SETTINGS_PATH)
        self._old_settings = json.loads(json.dumps(config.SETTINGS))
        database.DB_PATH = config.DB_PATH = tmp / "narrative_explore.db"
        config.SETTINGS_PATH = tmp / "settings.json"
        assert str(database.DB_PATH).startswith(str(tmp))
        assert str(config.DATA_DIR) != str(config.BASE_DIR / "data")
        await database.init_db()
        capabilities.set_capability_enabled("river_digest", True)
        capabilities.set_capability_enabled("nebula_digest", True)

    async def asyncTearDown(self):
        config.SETTINGS.clear()
        config.SETTINGS.update(self._old_settings)
        database.DB_PATH, config.DB_PATH, config.SETTINGS_PATH = self._old
        self._tmpdir.cleanup()

    async def _seed_shared_history(self, base_ts: float):
        """构造岚与 Lumi 各自独立的历史聊天与记忆，以及用于权限隔离的对照数据。"""
        async with database.get_db() as db:
            # 1. 岚的主私聊历史与当前待评估消息
            await db.execute(
                "INSERT INTO conversations(id,title,model,created_at,updated_at) VALUES(?,?,?,?,?)",
                ("conv_old", "去年秋天的阳台", "test", base_ts - 86400 * 30, base_ts - 86400 * 30 + 60),
            )
            await db.execute(
                "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                ("old_p1", "conv_old", "user", "那天我们在阳台给青柠树换了新陶盆，泥土沾了一手。", base_ts - 86400 * 30),
            )
            await db.execute(
                "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                ("old_p2", "conv_old", "assistant", "我记得那只灰蓝釉陶盆，你说等它开花就泡一杯青柠水。", base_ts - 86400 * 30 + 20),
            )
            await db.execute(
                "INSERT INTO conversations(id,title,model,created_at,updated_at) VALUES(?,?,?,?,?)",
                ("conv_other", "另一个未翻开的窗口", "test", base_ts - 86400 * 20, base_ts - 86400 * 20),
            )
            await db.execute(
                "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                ("unseen_p9", "conv_other", "user", "这是模型没查过的另一条私聊。", base_ts - 86400 * 20),
            )
            await db.execute(
                "INSERT INTO memories(id,content,type,keywords,importance,created_at,source_conv,source_msg_id,source_start_ts,source_end_ts,archive_state) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "mem_old_river",
                    "去年秋天和知在阳台给青柠树换了灰蓝釉陶盆，约定等开花泡青柠水。",
                    "long_term",
                    json.dumps(["青柠树", "陶盆", "阳台"], ensure_ascii=False),
                    0.9,
                    base_ts - 86400 * 30 + 30,
                    "conv_old",
                    json.dumps(["private:old_p1", "private:old_p2"]),
                    base_ts - 86400 * 30,
                    base_ts - 86400 * 30 + 20,
                    "active",
                ),
            )

            # 2. Lumi 的单聊历史与记忆（注意 chatroom_memories 使用 room_id 列，source_msg_id 为 JSON 数组）
            await db.execute(
                "INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,?,?)",
                ("dm_lumi", "Lumi单聊", "connor_1v1", base_ts - 86400 * 20, base_ts),
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                ("old_dm1", "dm_lumi", "user", "我昨晚把仙人掌起名叫刺头保安，你可别忘了。", base_ts - 86400 * 15),
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                ("old_dm2", "dm_lumi", residents.COMPANION, "行行行，刺头保安上岗第一天我就记小本本上了。", base_ts - 86400 * 15 + 15),
            )
            await db.execute(
                "INSERT INTO chatroom_memories(id,room_id,scope,content,keywords,importance,created_at,source_msg_id,source_start_ts,source_end_ts,archive_state) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "mem_old_lumi",
                    "dm_lumi",
                    "connor",
                    "知把桌上的仙人掌起名叫刺头保安，Lumi 嘴硬记了下来。",
                    json.dumps(["刺头保安", "仙人掌"], ensure_ascii=False),
                    0.8,
                    base_ts - 86400 * 15 + 30,
                    json.dumps(["chatroom:old_dm1", "chatroom:old_dm2"]),
                    base_ts - 86400 * 15,
                    base_ts - 86400 * 15 + 15,
                    "active",
                ),
            )
            await db.commit()

    def test_prompts_use_new_voices_tools_and_unweighted_star_importance(self):
        ctx = {"handles": {}, "volumes": [], "themes": [], "chapters": {}, "live": set(), "recent": [], "unfiled": 0}
        river_prompt = digest.build_prompt(
            RIVER, ai_name="岚", user_name="知", persona_block="",
            transcript_text="[2027-01-01 10:00][id=private:m1][私聊] 知: 你好",
            context_text="", created_memories=[], ctx=ctx,
        )
        self.assertIn("《河》记录岚和知共同生活、认识世界、创造事物的历程。它写我们之间发生的事，也写我们一起望向的东西。", river_prompt)
        self.assertIn("根据内容自由选择故事、随笔、人物观察、思想探讨等写法。不端文学腔，不写流水账，不虚构事实，不强求关系升华或深刻结尾。", river_prompt)
        self.assertIn("写作时，如果你想起某件往事、需要核对已有记忆，或希望了解一件事的历史背景，可以主动查询自己的记忆库，并按需回查聊天原文。是否查询由你自己决定。", river_prompt)
        self.assertIn("search_memory", river_prompt)
        self.assertIn("open_source", river_prompt)
        self.assertNotIn("《河》的不可违背规则", river_prompt)

        nebula_prompt = digest.build_prompt(
            NEBULA, ai_name="Lumi", user_name="知", persona_block="",
            transcript_text="[2027-01-01 10:00][id=chatroom:c1][私聊] 知: 哈哈",
            context_text="", created_memories=[], ctx=ctx,
        )
        self.assertIn("《记忆星云》收录 Lumi 与 知 相处时那些亮晶晶的切片", nebula_prompt)
        self.assertIn("它记录我们怎么相爱，也记录我们怎么一起在这个家里瞎胡闹、看世界。", nebula_prompt)
        self.assertIn("哪怕跟谈恋爱八竿子打不着，也只管写下来。", nebula_prompt)
        self.assertIn("写作时，如果你想起某件往事、需要核对已有记忆，或希望了解一件事的历史背景，可以主动查询自己的记忆库，并按需回查聊天原文。是否查询由你自己决定。", nebula_prompt)
        self.assertIn("importance（整数 1–5）：由你自己判断这篇作品的重要程度", nebula_prompt)
        self.assertNotIn("转折和承诺才给 4–5", nebula_prompt)

    async def test_no_exploration_keeps_single_model_call_for_skip_write_and_reflection(self):
        base_ts = time.time() - 300
        # 1. skip 只调用 1 次模型
        calls = []

        async def skip_call(prompt):
            calls.append(prompt)
            return json.dumps({"decision": "skip", "reason": "普通寒暄"}, ensure_ascii=False)

        rt = Runtime("岚", "知", "", "test-line", skip_call)
        batch1 = [
            {"id": "s1", "_source": "private", "_source_id": "private:s1", "role": "user", "content": "早呀", "created_at": base_ts},
            {"id": "s2", "_source": "private", "_source_id": "private:s2", "role": "assistant", "content": "早", "created_at": base_ts + 5},
        ]
        res_skip = await digest.continue_from_digest(RIVER, rt, batch_msgs=batch1, created_memories=[])
        self.assertTrue(res_skip["skipped"])
        self.assertEqual(len(calls), 1)

        # 2. new_chapter 只调用 1 次模型
        calls.clear()

        async def write_call(prompt):
            calls.append(prompt)
            return json.dumps({
                "decision": "new_chapter",
                "reason": "值得记下来",
                "chapter": {
                    "title": "窗台上的第一杯茶",
                    "content": "今天早上泡了一壶新茶，热气把窗玻璃熏出了一圈雾。",
                    "source_message_ids": ["private:w1"],
                    "memory_ids": [],
                },
            }, ensure_ascii=False)

        batch2 = [
            {"id": "w1", "_source": "private", "_source_id": "private:w1", "role": "user", "content": "今天泡了新茶，窗玻璃都起雾了", "created_at": base_ts + 20},
        ]
        res_write = await digest.continue_from_digest(RIVER, Runtime("岚", "知", "", "test-line", write_call),
                                                      batch_msgs=batch2, created_memories=[])
        self.assertTrue(res_write["written"])
        self.assertEqual(len(calls), 1)
        ch_id = res_write["chapter_id"]

        # 3. append_reflection 只调用 1 次模型
        calls.clear()

        async def refl_call(prompt):
            calls.append(prompt)
            return json.dumps({
                "decision": "append_reflection",
                "reason": "接续上午那杯茶",
                "reflection_update": {
                    "target_chapter_id": ch_id,
                    "reflection_addition": "2027-01-01｜傍晚把茶渣倒进花盆时，才发现香味还留在壶盖上。",
                    "source_message_ids": ["private:r1"],
                    "memory_ids": [],
                },
            }, ensure_ascii=False)

        batch3 = [
            {"id": "r1", "_source": "private", "_source_id": "private:r1", "role": "user", "content": "壶盖上现在还有茶香呢", "created_at": base_ts + 40},
        ]
        res_refl = await digest.continue_from_digest(RIVER, Runtime("岚", "知", "", "test-line", refl_call),
                                                     batch_msgs=batch3, created_memories=[])
        self.assertTrue(res_refl["reflection_added"])
        self.assertEqual(len(calls), 1)

    async def test_river_active_memory_search_open_source_and_provenance_linking(self):
        base_ts = time.time() - 600
        await self._seed_shared_history(base_ts)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                ("cur_p1", "conv_old", "user", "阳台的青柠树今天居然冒花苞了！", base_ts + 10),
            )
            await db.execute(
                "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                ("cur_p2", "conv_old", "assistant", "灰蓝釉陶盆没白换，我们真的等到它开花了。", base_ts + 20),
            )
            await db.commit()

        seen_messages: list[list[dict]] = []
        turns = [
            json.dumps({"action": "explore", "tool": "search_memory", "args": {"query": "青柠树"}}),
            json.dumps({"action": "explore", "tool": "open_source", "args": {"source_id": "memory:mem_old_river", "before_n": 2, "after_n": 2}}),
            json.dumps({
                "decision": "new_chapter",
                "reason": "和去年秋天换盆的约定接上了",
                "chapter": {
                    "title": "青柠树冒花苞了",
                    "content": "去年秋天我们在阳台给青柠树换了灰蓝釉陶盆，当时说等开花就泡青柠水。今天它真的冒出了花苞。",
                    "source_message_ids": ["private:cur_p1", "private:old_p1", "private:unseen_p9", "chatroom:old_dm1"],
                    "memory_ids": ["memory:mem_old_river", "mem_old_lumi", "mem_fake_999"],
                },
            }, ensure_ascii=False),
        ]

        async def fake_ai(messages, model_key, **kwargs):
            seen_messages.append([dict(m) for m in messages])
            return turns.pop(0)

        batch = [
            {"id": "cur_p1", "_source": "private", "_source_id": "private:cur_p1", "role": "user", "content": "阳台的青柠树今天居然冒花苞了！", "created_at": base_ts + 10},
            {"id": "cur_p2", "_source": "private", "_source_id": "private:cur_p2", "role": "assistant", "content": "灰蓝釉陶盆没白换，我们真的等到它开花了。", "created_at": base_ts + 20},
        ]
        with patch("ai_providers.simple_ai_call", new=fake_ai), \
                patch("active_memory_search.get_embedding", new=AsyncMock(return_value=None)):
            rt = await runtime.river_runtime(model_key="test-model", ai_name="岚", user_name="知", persona_block="")
            result = await digest.continue_from_digest(RIVER, rt, batch_msgs=batch, created_memories=[])

        self.assertTrue(result["written"])
        self.assertEqual(len(seen_messages), 3)
        # 确认第 2 轮拿到了 search_memory 结果，第 3 轮拿到了 open_source 展开的旧日原文
        self.assertIn("mem_old_river", seen_messages[1][-1]["content"])
        self.assertIn("泥土沾了一手", seen_messages[2][-1]["content"])
        self.assertNotIn("刺头保安", seen_messages[1][-1]["content"])

        chapter = await store.get_chapter(RIVER, result["chapter_id"])
        # 仅保留本段原文 + 真实查到的旧日原文，未查询和他人私聊均被过滤
        self.assertEqual(chapter["source_refs"], ["private:cur_p1", "private:old_p1"])
        # memory: 前缀被正确归一化，跨库与编造 ID 被过滤
        self.assertEqual(chapter["memory_ids"], ["mem_old_river"])
        async with database.get_db() as db:
            links = await sources.resolve_source_links(db, chapter["source_refs"])
            linked_mems = await sources.linked_memories(db, RIVER, chapter["memory_ids"])
        self.assertTrue(all(link["available"] for link in links))
        self.assertEqual([m["id"] for m in linked_mems], ["mem_old_river"])
        self.assertFalse(linked_mems[0].get("missing"))

    async def test_nebula_active_explore_links_lumi_memory_and_supports_codex_and_api_lines(self):
        base_ts = time.time() - 600
        await self._seed_shared_history(base_ts)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                ("cur_dm1", "dm_lumi", "user", "刺头保安今天歪着身子朝太阳呢", base_ts + 10),
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                ("cur_dm2", "dm_lumi", residents.COMPANION, "它那是上班摸鱼，我早看穿了。", base_ts + 20),
            )
            await db.commit()

        codex_stream_calls: list[list[dict] | str] = []
        turns = [
            json.dumps({"action": "explore", "tool": "search_memory", "args": {"query": "刺头保安"}}),
            json.dumps({"action": "explore", "tool": "open_source", "args": {"source_id": "memory:mem_old_lumi", "before_n": 2, "after_n": 2}}),
            json.dumps({
                "decision": "new_chapter",
                "reason": "刺头保安的新段子太好玩了",
                "chapter": {
                    "title": "刺头保安上班摸鱼",
                    "content": "上次你给桌上那盆仙人掌起了个名儿叫刺头保安，今天它歪着身子晒太阳，活像上班偷懒。",
                    "importance": 5,
                    "valence": 0.7,
                    "arousal": 0.4,
                    "source_message_ids": ["chatroom:cur_dm1", "chatroom:old_dm1", "private:old_p1"],
                    "memory_ids": ["memory:mem_old_lumi", "mem_old_river"],
                },
            }, ensure_ascii=False),
        ]

        async def fake_stream_connor(prompt=None, *, messages=None, meta=None, include_device_context=True):
            codex_stream_calls.append(messages if messages is not None else prompt)
            yield turns.pop(0)

        batch = [
            {"id": "cur_dm1", "room_id": "dm_lumi", "sender": "user", "content": "刺头保安今天歪着身子朝太阳呢", "created_at": base_ts + 10, "_source": "private", "_source_id": "chatroom:cur_dm1"},
            {"id": "cur_dm2", "room_id": "dm_lumi", "sender": residents.COMPANION, "content": "它那是上班摸鱼，我早看穿了。", "created_at": base_ts + 20, "_source": "private", "_source_id": "chatroom:cur_dm2"},
        ]
        with patch.object(chatroom, "stream_connor_cli", new=fake_stream_connor), \
                patch("chatroom.load_chatroom_config", return_value={"connor_model": "Codex", "connor_name": "Lumi"}), \
                patch("chatroom._read_connor_persona", return_value="Lumi 人设"), \
                patch("chatroom.get_chatroom_names", return_value=("知", "岚", "Lumi")), \
                patch("active_memory_search.get_embedding", new=AsyncMock(return_value=None)):
            rt = await runtime.nebula_runtime()
            result = await digest.continue_from_digest(NEBULA, rt, batch_msgs=batch, created_memories=[])

        self.assertTrue(result["written"])
        self.assertEqual(len(codex_stream_calls), 3)
        # 首轮走原单 prompt，多轮走原生 messages 列表
        self.assertIsInstance(codex_stream_calls[0], str)
        self.assertIsInstance(codex_stream_calls[1], list)
        self.assertIn("mem_old_lumi", codex_stream_calls[1][-1]["content"])
        self.assertIn("刺头保安上岗第一天", codex_stream_calls[2][-1]["content"])

        chapter = await store.get_chapter(NEBULA, result["chapter_id"])
        self.assertEqual(chapter["source_refs"], ["chatroom:cur_dm1", "chatroom:old_dm1"])
        self.assertEqual(chapter["memory_ids"], ["mem_old_lumi"])
        self.assertEqual(chapter["star"]["importance"], 5)

    async def test_strict_cross_resident_isolation_and_readonly_guarantee(self):
        base_ts = time.time() - 600
        await self._seed_shared_history(base_ts)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                ("cur_dm_iso", "dm_lumi", "user", "今晚喝了桂花乌龙", base_ts + 10),
            )
            before_counts = {
                t: (await (await db.execute(f"SELECT COUNT(*) FROM {t}")).fetchone())[0]
                for t in ("messages", "memories", "chatroom_messages", "chatroom_memories")
            }
            await db.commit()

        # Lumi 试图查岚的记忆关键词、岚的主私聊和岚的记忆卡，全部被隔离拦截
        captured_feedback: list[str] = []
        turns = [
            json.dumps({"action": "explore", "tool": "search_memory", "args": {"query": "青柠树"}}),
            json.dumps({"action": "explore", "tool": "open_source", "args": {"source_id": "private:old_p1"}}),
            json.dumps({"action": "explore", "tool": "open_source", "args": {"source_id": "memory:mem_old_river"}}),
            json.dumps({"decision": "skip", "reason": "没查到相关记忆，先不写"}, ensure_ascii=False),
        ]

        async def lumi_messages(messages):
            if len(messages) > 1:
                captured_feedback.append(messages[-1]["content"])
            return turns.pop(0)

        async def lumi_single(prompt):
            return turns.pop(0)

        rt = Runtime("Lumi", "知", "", "test-line", lumi_single, call_messages=lumi_messages)
        batch = [{"id": "cur_dm_iso", "room_id": "dm_lumi", "sender": "user", "content": "今晚喝了桂花乌龙",
                  "created_at": base_ts + 10, "_source": "private", "_source_id": "chatroom:cur_dm_iso"}]
        with patch("active_memory_search.get_embedding", new=AsyncMock(return_value=None)):
            res = await digest.continue_from_digest(NEBULA, rt, batch_msgs=batch, created_memories=[])

        self.assertTrue(res["skipped"])
        self.assertEqual(len(captured_feedback), 3)
        self.assertNotIn("灰蓝釉陶盆", captured_feedback[0])
        self.assertIn("forbidden", captured_feedback[1])
        self.assertNotIn("泥土沾了一手", captured_feedback[1])
        self.assertIn("not_found", captured_feedback[2])
        self.assertNotIn("青柠树", captured_feedback[2])

        # 验证只读：四张原始消息/记忆表未被修改
        async with database.get_db() as db:
            after_counts = {
                t: (await (await db.execute(f"SELECT COUNT(*) FROM {t}")).fetchone())[0]
                for t in ("messages", "memories", "chatroom_messages", "chatroom_memories")
            }
        self.assertEqual(before_counts, after_counts)

        # 反向验证：岚也无法读 Lumi 的 1v1 单聊或记忆卡
        river_feedback: list[str] = []
        r_turns = [
            json.dumps({"action": "explore", "tool": "search_memory", "args": {"query": "刺头保安"}}),
            json.dumps({"action": "explore", "tool": "open_source", "args": {"source_id": "chatroom:old_dm1"}}),
            json.dumps({"action": "explore", "tool": "open_source", "args": {"source_id": "memory:mem_old_lumi"}}),
            json.dumps({"decision": "skip", "reason": "略过"}, ensure_ascii=False),
        ]

        async def river_messages(messages):
            if len(messages) > 1:
                river_feedback.append(messages[-1]["content"])
            return r_turns.pop(0)

        r_rt = Runtime("岚", "知", "", "test-line", lambda p: river_messages([{"role": "user", "content": p}]),
                       call_messages=river_messages)
        r_batch = [{"id": "r_iso", "_source": "private", "_source_id": "private:r_iso", "role": "user",
                    "content": "今天风很大", "created_at": base_ts + 30}]
        with patch("active_memory_search.get_embedding", new=AsyncMock(return_value=None)):
            r_res = await digest.continue_from_digest(RIVER, r_rt, batch_msgs=r_batch, created_memories=[])
        self.assertTrue(r_res["skipped"])
        self.assertNotIn("刺头保安", river_feedback[0])
        self.assertIn("forbidden", river_feedback[1])
        self.assertIn("not_found", river_feedback[2])

    async def test_tool_error_informs_author_and_model_error_preserves_cursor_without_duplicates(self):
        base_ts = time.time() - 600
        await self._seed_shared_history(base_ts)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                ("m_err1", "conv_old", "user", "今晚煮了一锅番茄牛腩，香得满屋子都是。", base_ts + 10),
            )
            await db.commit()

        # 场景 1：工具异常时明确告知作者，作者仍可基于现有原文成篇
        feedbacks: list[str] = []
        turns_tool_err = [
            json.dumps({"action": "explore", "tool": "search_memory", "args": {"query": "番茄牛腩"}}),
            json.dumps({
                "decision": "new_chapter",
                "reason": "虽然没查到旧记忆，但今晚这锅汤本身值得写",
                "chapter": {
                    "title": "满屋子的番茄牛腩香",
                    "content": "虽然记忆库一时打不开，但这锅番茄牛腩的香味已经足够让人记住今晚。",
                    "source_message_ids": ["private:m_err1"],
                    "memory_ids": [],
                },
            }, ensure_ascii=False),
        ]

        async def call_msgs_1(messages):
            if len(messages) > 1:
                feedbacks.append(messages[-1]["content"])
            return turns_tool_err.pop(0)

        batch1 = [{"id": "m_err1", "_source": "private", "_source_id": "private:m_err1", "role": "user",
                   "content": "今晚煮了一锅番茄牛腩，香得满屋子都是。", "created_at": base_ts + 10}]
        rt1 = Runtime("岚", "知", "", "test-line", lambda p: call_msgs_1([{"role": "user", "content": p}]),
                      call_messages=call_msgs_1)
        with patch.object(digest, "execute_readonly_memory_tool", new=AsyncMock(side_effect=RuntimeError("索引暂时不可用"))):
            res1 = await digest.continue_from_digest(RIVER, rt1, batch_msgs=batch1, created_memories=[])
        self.assertTrue(res1["written"])
        self.assertEqual(len(feedbacks), 1)
        self.assertIn("查询失败", feedbacks[0])
        self.assertIn("索引暂时不可用", feedbacks[0])

        # 场景 2：探索后模型调用失败 -> 游标不动，待评估素材不丢，重试后正常成篇且不重复
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                ("m_err2", "conv_old", "user", "饭后我们沿着河边走了两圈。", base_ts + 50),
            )
            await db.commit()
            cursor_before = await digest.load_cursor(db, RIVER)

        fail_turns = [
            json.dumps({"action": "explore", "tool": "search_memory", "args": {"query": "散步"}}),
            RuntimeError("上游网络超时"),
        ]

        async def fail_call(messages):
            nxt = fail_turns.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        batch2 = [{"id": "m_err2", "_source": "private", "_source_id": "private:m_err2", "role": "user",
                   "content": "饭后我们沿着河边走了两圈。", "created_at": base_ts + 50}]
        rt_fail = Runtime("岚", "知", "", "test-line", lambda p: fail_call([{"role": "user", "content": p}]),
                          call_messages=fail_call)
        with patch("active_memory_search.get_embedding", new=AsyncMock(return_value=None)):
            res_fail = await digest.continue_from_digest(RIVER, rt_fail, batch_msgs=batch2, created_memories=[])
        self.assertEqual(res_fail["decision"], "error")
        async with database.get_db() as db:
            cursor_after_fail = await digest.load_cursor(db, RIVER)
        self.assertEqual(cursor_before, cursor_after_fail)

        # 重试成功且只新增 1 篇，再次触发同一批次不会重复写入
        ok_reply = json.dumps({
            "decision": "new_chapter",
            "reason": "河边散步",
            "chapter": {
                "title": "晚风里的两圈河堤",
                "content": "吃饱之后沿着河堤慢慢走了两圈，风把晚上的倦意吹散了不少。",
                "source_message_ids": ["private:m_err2"],
                "memory_ids": [],
            },
        }, ensure_ascii=False)
        rt_ok = Runtime("岚", "知", "", "test-line", AsyncMock(return_value=ok_reply))
        res_retry = await digest.continue_from_digest(RIVER, rt_ok, batch_msgs=batch2, created_memories=[])
        self.assertTrue(res_retry["written"])
        res_again = await digest.continue_from_digest(RIVER, rt_ok, batch_msgs=batch2, created_memories=[])
        self.assertTrue(res_again["skipped"])
        chapters = (await store.list_chapters(RIVER))["items"]
        self.assertEqual([c["title"] for c in chapters], ["满屋子的番茄牛腩香", "晚风里的两圈河堤"])

    async def test_citing_recent_chapter_historical_sources_does_not_false_dedup(self):
        """新对话主动回查并引用了昨天已成篇的旧消息作为历史呼应时，不应被误判为重复篇章。"""
        base_ts = time.time() - 3600
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations(id,title,model,created_at,updated_at) VALUES(?,?,?,?,?)",
                ("conv_ref", "回声对照", "test", base_ts - 7200, base_ts),
            )
            for idx, (mid, txt, ts) in enumerate([
                ("old_1", "昨天说好要一起做木工书架", base_ts - 7200),
                ("old_2", "先量好墙面尺寸再买松木板", base_ts - 7190),
                ("old_3", "砂纸也要备齐", base_ts - 7180),
                ("new_1", "松木板刚送到门口，闻起来全是松香味", base_ts + 10),
                ("new_2", "那今晚就开始打磨第一块板子", base_ts + 20),
            ]):
                await db.execute(
                    "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                    (mid, "conv_ref", "user" if idx % 2 == 0 else "assistant", txt, ts),
                )
            await db.commit()

        # 先写入昨天那篇（引用了 old_1/old_2/old_3）
        first_reply = json.dumps({
            "decision": "new_chapter",
            "reason": "定下书架计划",
            "chapter": {
                "title": "量墙面的下午",
                "content": "我们定下要亲手做一面松木书架，先把墙面尺寸量清楚，又列了砂纸清单。",
                "source_message_ids": ["private:old_1", "private:old_2", "private:old_3"],
            },
        }, ensure_ascii=False)
        first_batch = [
            {"id": f"old_{i}", "_source": "private", "_source_id": f"private:old_{i}", "role": "user",
             "content": f"old_{i}", "created_at": base_ts - 7200 + (i - 1) * 10}
            for i in (1, 2, 3)
        ]
        res1 = await digest.continue_from_digest(
            RIVER, Runtime("岚", "知", "", "test-line", AsyncMock(return_value=first_reply)),
            batch_msgs=first_batch, created_memories=[],
        )
        self.assertTrue(res1["written"])

        # 今天的新对话回查了 old_1/old_2/old_3 并与 new_1/new_2 一起引用
        second_turns = [
            json.dumps({"action": "explore", "tool": "open_source", "args": {"source_id": "private:old_2", "before_n": 2, "after_n": 2}}),
            json.dumps({
                "decision": "new_chapter",
                "reason": "板材送达，正式开工",
                "chapter": {
                    "title": "满屋子松木香",
                    "content": "木板终于送到门口，打开包装全是松木味道，和昨天量完尺寸的期待正式接上了。",
                    "source_message_ids": ["private:new_1", "private:new_2", "private:old_1", "private:old_2", "private:old_3"],
                },
            }, ensure_ascii=False),
        ]

        async def second_call(messages):
            return second_turns.pop(0)

        second_batch = [
            {"id": "new_1", "_source": "private", "_source_id": "private:new_1", "role": "user",
             "content": "松木板刚送到门口，闻起来全是松香味", "created_at": base_ts + 10},
            {"id": "new_2", "_source": "private", "_source_id": "private:new_2", "role": "assistant",
             "content": "那今晚就开始打磨第一块板子", "created_at": base_ts + 20},
        ]
        rt2 = Runtime("岚", "知", "", "test-line", lambda p: second_call([{"role": "user", "content": p}]),
                      call_messages=second_call)
        res2 = await digest.continue_from_digest(RIVER, rt2, batch_msgs=second_batch, created_memories=[])
        self.assertTrue(res2["written"], res2)
        ch2 = await store.get_chapter(RIVER, res2["chapter_id"])
        self.assertEqual(ch2["source_refs"], ["private:new_1", "private:new_2", "private:old_1", "private:old_2", "private:old_3"])


if __name__ == "__main__":
    unittest.main()
