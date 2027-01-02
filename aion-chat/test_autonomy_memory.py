"""独立唤醒入口、只读记忆链路与家庭动态的隔离回归。"""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import autonomy
import autonomy_memory
import autonomy_state
import config
import database
import family_timeline
import memory_vectors
import recent_thoughts
import resident_scenes as scenes
from readonly_memory_tools import open_source, search_memory
from sync_test_db import SyncDbSeed
from system_logs import is_private_model_call


SEED = SyncDbSeed()
ACTOR_CASES = (
    ("aion", "岚", "青柠树", "private:lan_msg", "lan_card"),
    ("connor", "Lumi", "刺头保安", "chatroom:lumi_msg", "lumi_card"),
)
LONG_LINE = "试验用的青柠长信。" * 240 + "青柠原文的最后一行"


async def seed_memories():
    ts = 1760000000
    async with database.get_db() as db:
        await db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES('p','合成私聊',?,?)", (ts, ts))
        await db.execute("INSERT INTO messages(id,conv_id,role,content,created_at) VALUES('lan_msg','p','user',?,?)",
                         (LONG_LINE, ts))
        await db.execute("INSERT INTO chatroom_rooms(id,type,title,created_at,updated_at) VALUES('lumi-dm',?,'合成单聊',?,?)",
                         (scenes.DIRECT, ts, ts))
        await scenes.open_direct(db, "lumi-dm", "connor")
        await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) "
                         "VALUES('lumi_msg','lumi-dm','user','我给仙人掌起名叫刺头保安，值夜班。',?)", (ts,))
        await db.execute("INSERT INTO chatroom_memories(id,room_id,scope,content,created_at,source_msg_id) "
                         "VALUES('lumi_card','lumi-dm','connor','知给仙人掌起了名字：刺头保安。',?,'[\"chatroom:lumi_msg\"]')", (ts,))
        await db.executemany(
            "INSERT INTO memories(id,type,content,created_at,source_conv,source_msg_id,archive_state,superseded_by) "
            "VALUES(?,'daily',?,?,?,?,?,?)",
            [
                ("lan_card", "阳台青柠树换了灰蓝釉陶盆。", ts, "p", '["private:lan_msg"]', "active", ""),
                ("cold_card", "黑曜玻璃杯来自旧市集。", ts, "", "[]", "cold", ""),
                ("old_card", "被替代卡。", ts, "", "[]", "active", "lan_card"),
                ("denied", "错归档：刺头保安。", ts, "chatroom:lumi-dm", '["chatroom:lumi_msg"]', "active", ""),
                ("random_card", "另一个月，捡到一枚有裂纹的贝壳。", ts - 60 * 86400, "", "[]", "active", ""),
            ],
        )
        await db.execute("INSERT INTO memories(id,type,content,created_at,source_memory_ids) "
                         "VALUES('denied_parent','daily','错归档汇总：刺头保安。',?,'[\"denied\"]')", (ts,))
        await db.execute("UPDATE memories SET period_kind='month', period_start_ts=?, period_end_ts=? WHERE id='lan_card'",
                         (ts - 86400, ts + 86400))
        await db.execute("INSERT INTO memories(id,type,content,created_at,period_kind) "
                         "VALUES('same_period','daily','同一历史段的日卡。',?,'day')", (ts,))
        await db.commit()


class IdleMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = Path(config.DATA_DIR)
        self.assertNotEqual(self.data, config.LIVE_DATA_DIR)
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=self.data))
        path = Path(folder) / "memory_test.db"
        self.enterContext(patch.object(config, "DB_PATH", path))
        self.enterContext(patch.object(database, "DB_PATH", path))
        self.enterContext(patch.object(autonomy_state, "DB_PATH", path))
        assert all(p.is_relative_to(self.data) for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))
        await SEED.prepare(path)
        await seed_memories()
        self.enterContext(patch("active_memory_search.get_embedding", new=AsyncMock(return_value=None)))
        self.enterContext(patch.object(autonomy, "append_wake_trace"))
        self.enterContext(patch.object(autonomy, "_maybe_fallback_review_thoughts", new=AsyncMock()))

    async def test_each_actor_explores_through_wake_and_keeps_thought_private(self):
        for actor, name, theme, ref, card in ACTOR_CASES:
            other = "connor" if actor == "aion" else "aion"
            thought = f"下次给{name}自己的念头"
            replies = iter([
                {"action": "search_memory", "query": theme},
                {"action": "random"},
                {"action": "open_source", "source_id": f"memory:{card}", "before_n": 0, "after_n": 0},
                {"action": "open_source", "source_id": ref, "page": 2 if actor == "aion" else 1,
                 "before_n": 0, "after_n": 0},
                {"action": "finish", "recent_thought": thought},
            ])
            await autonomy_state.update_actor_config(actor, enabled=True, actions={"memory_browse": True})
            selected = {"action": "memory_browse", "reason": "不能公开的探索动机"}
            seen = []

            async def respond(who, messages):
                self.assertEqual(actor, who)
                self.assertTrue(is_private_model_call())
                seen.append(messages[-1]["content"])
                return json.dumps(next(replies), ensure_ascii=False)

            with patch.object(autonomy, "_select_action", new=AsyncMock(return_value=selected)), \
                 patch.object(autonomy, "_call_actor", side_effect=respond), \
                 autonomy_state.wake_delivery_scope(actor, time.time()):
                wake = await autonomy._run_actor_once(actor)
            self.assertEqual(wake["outcome"], "finished")
            self.assertEqual(wake["result"]["read_count"], 2)
            self.assertEqual(wake["event"]["metadata"]["memory_reads"], [card])
            self.assertIn(ref, seen[-1])
            self.assertIn(f"memory:{card}", seen[-1])
            self.assertIn("青柠原文的最后一行" if actor == "aion" else "值夜班", seen[-1])
            self.assertEqual((await recent_thoughts.list_recent_thoughts(actor))[0]["content"], thought)
            other_context = await family_timeline.format_timeline_for_autonomy(other)
            for secret in (theme, ref, thought, selected["reason"]):
                self.assertNotIn(secret, other_context)
            self.assertIn("翻看了记忆库", other_context)

    async def test_random_uses_visible_active_cards_and_avoids_recent_overlap(self):
        await autonomy.append_idle_event("aion", "wake_summary", "已读", metadata={"memory_reads": ["lan_card"]})
        offered = set()
        cards = await autonomy_memory.random_candidates("aion", offered, set())
        self.assertEqual({item["source_id"] for item in cards}, {"memory:random_card", "memory:same_period"})
        self.assertEqual(offered, {"random_card", "same_period"})
        self.assertTrue((await open_source("aion", {"source_id": "memory:lan_card"}))["ok"])
        for ref in ("memory:lumi_card", "memory:denied", "memory:denied_parent", "chatroom:lumi_msg"):
            self.assertFalse((await open_source("aion", {"source_id": ref}))["ok"], ref)
        self.assertFalse((await open_source("connor", {"source_id": "private:lan_msg"}))["ok"])
        self.assertEqual((await search_memory("aion", {"query": "刺头保安"}))["items"], [])
        cold = await search_memory("aion", {"query": "黑曜玻璃杯"})
        self.assertEqual(cold["items"][0]["id"], "memory:cold_card")
        historical = await search_memory("connor", {"date": "2025-10", "history": True})
        self.assertEqual([x["id"] for x in historical["items"]], ["chatroom:lumi_msg"])

    async def test_search_empty_duplicate_failure_and_interruption_are_distinct(self):
        async with database.get_db() as db:
            await db.execute("INSERT INTO messages(id,conv_id,role,content,created_at) VALUES('blank','p','user',' ',1)")
            await db.commit()
        search = {"action": "search_memory", "query": "找不到的月球滑雪场"}
        for steps, outcome in (
            ([search, {**search, "query": f" {search['query']} "}, {"action": "finish"}], "no_results"),
            ([search, RuntimeError("私密服务信息")], "failed"),
            ([{"action": "open_source", "source_id": "private:missing"}, {"action": "finish"}], "tool_failed"),
            ([{"action": "open_source", "source_id": "private:blank", "before_n": 0, "after_n": 0},
              {"action": "finish"}], "finished"),
            ([{"action": "random"}, {"action": "finish"}], "finished"),
            ([{"action": "random"}] * 5, "interrupted"),
        ):
            with self.subTest(outcome=outcome):
                ask = AsyncMock(side_effect=steps)
                result = await autonomy_memory.explore("aion", ask)
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(result["read_count"], 0)
                if outcome == "no_results":
                    self.assertEqual(result["empty_searches"], 1)
                    self.assertEqual(result["searches"], 1)
        await autonomy_state.update_actor_config("aion", enabled=True, actions={"memory_browse": False})
        ask = AsyncMock()
        with autonomy_state.wake_delivery_scope("aion", time.time()):
            stopped = await autonomy_memory.explore("aion", ask)
        self.assertEqual(stopped["outcome"], "cancelled")
        self.assertEqual(stopped["skipped"], "action_disabled")
        ask.assert_not_awaited()

    async def test_semantic_query_matches_without_shared_keywords(self):
        async with database.get_db() as db:
            await memory_vectors.update_memory_embedding(db, "memories", "lan_card", [1.0, 0.0])
            await db.commit()
        with patch("active_memory_search.get_embedding", new=AsyncMock(return_value=[1.0, 0.0])):
            result = await search_memory("aion", {"query": "种果子的容器"})
        self.assertEqual([item["id"] for item in result["items"]], ["memory:lan_card"])

    async def test_publications_and_missing_delivery_have_truthful_receipts(self):
        for decision, channel, outcome in (
            ({"after_read_action": "post_moment", "moment_content": "今天适合种一点绿色。"}, ["moment"], "finished"),
            ({"after_read_action": "write_diary", "diary_title": "旧陶盆", "diary_content": "这是自己的旧事。"}, [], "finished"),
            ({"after_read_action": "private_message", "private_message": "想起那盆青柠了。"}, [], "partial"),
        ):
            replies = [
                {"action": "open_source", "source_id": "memory:lan_card", "before_n": 0, "after_n": 0},
                {"action": "finish", **decision},
            ]
            with patch.object(autonomy, "_select_action", new=AsyncMock(return_value={"action": "memory_browse"})), \
                 patch.object(autonomy, "_call_actor", new=AsyncMock(side_effect=[json.dumps(r) for r in replies])), \
                 patch.object(autonomy, "_send_wake_private_chat", new=AsyncMock(
                     side_effect=autonomy_state.WakeDeliverySkipped("action_disabled"))) as send:
                wake = await autonomy._run_actor_once("aion")
            self.assertEqual(wake["event"]["metadata"]["deliveries"], channel)
            self.assertEqual(wake["outcome"], outcome)
            if outcome == "partial":
                send.assert_awaited_once_with("aion", decision["private_message"])
                self.assertEqual(wake["skipped"], "action_disabled")
        other_context = await family_timeline.format_timeline_for_autonomy("connor")
        self.assertIn("今天适合种一点绿色", other_context)
        self.assertNotIn("这是自己的旧事", other_context)
        self.assertNotIn("想起那盆青柠", other_context)
