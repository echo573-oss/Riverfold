"""NumPy 向量化余弦召回与主动搜索批量计算回归测试。"""

import math
import os
from pathlib import Path
import random
import struct
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import chatroom
import config
import database
import memory
from database import get_db, init_db


def _make_vec(rng: random.Random, dims: int) -> list[float]:
    return [rng.uniform(-1.0, 1.0) for _ in range(dims)]


class MemoryVectorMathTests(unittest.TestCase):
    def test_numpy_and_pure_python_fallback_match_on_single_and_batch(self):
        rng = random.Random(20261122)
        dims = 64
        q1 = _make_vec(rng, dims)
        q2 = _make_vec(rng, dims)
        q_zero = [0.0] * dims
        q_other_dim = _make_vec(rng, 16)

        row_vecs = [_make_vec(rng, dims) for _ in range(8)]
        blobs = [memory._pack_embedding(v) for v in row_vecs]
        blobs[3] = memory._pack_embedding([0.0] * dims)
        blobs.append(memoryview(memory._pack_embedding(row_vecs[0])))
        blobs.append(None)
        blobs.append(b"")
        blobs.append(b"short")
        blobs.append(memory._pack_embedding(_make_vec(rng, 16)))

        np_sims = memory.batch_cosine_similarities(q1, blobs)
        np_mat = memory.batch_cosine_matrix([q1, q_zero, q2, None, q_other_dim], blobs)

        with patch.object(memory, "_np", None):
            py_sims = memory.batch_cosine_similarities(q1, blobs)
            py_mat = memory.batch_cosine_matrix([q1, q_zero, q2, None, q_other_dim], blobs)
            py_scalar = memory.cosine_similarity(q1, row_vecs[0])

        np_scalar = memory.cosine_similarity(q1, row_vecs[0])
        self.assertAlmostEqual(np_scalar, py_scalar, places=6)
        self.assertEqual(len(np_sims), len(blobs))
        for np_val, py_val in zip(np_sims, py_sims):
            self.assertTrue(math.isfinite(np_val))
            self.assertAlmostEqual(np_val, py_val, places=5)

        # memoryview 行（索引 8）应与第 0 行给出一致分值
        self.assertAlmostEqual(np_sims[8], np_sims[0], places=6)
        # 零向量、空字节、截断字节、None、维度不匹配行均安全返回 0.0
        for bad_idx in (3, 9, 10, 11, 12):
            self.assertEqual(np_sims[bad_idx], 0.0)

        # 检查多查询矩阵模式与混合维度/零向量查询
        self.assertEqual(set(np_mat.keys()), set(py_mat.keys()))
        for key, np_val in np_mat.items():
            self.assertTrue(math.isfinite(np_val))
            self.assertAlmostEqual(np_val, py_mat[key], places=5)
        # q_other_dim (query_idx=4) 应只命中第 12 行（同为 16 维）
        self.assertIn((12, 4), np_mat)
        self.assertNotIn((0, 4), np_mat)

    def test_nan_or_inf_vectors_never_leak_nan(self):
        bad_q = [float("nan"), 1.0, 2.0, 3.0]
        good_q = [1.0, 0.0, 0.0, 0.0]
        nan_blob = struct.pack("4f", float("nan"), 1.0, 2.0, 3.0)
        good_blob = struct.pack("4f", 1.0, 0.0, 0.0, 0.0)

        self.assertEqual(memory.cosine_similarity(bad_q, good_q), 0.0)
        self.assertEqual(memory.batch_cosine_similarities(bad_q, [good_blob]), [0.0])
        sims = memory.batch_cosine_similarities(good_q, [nan_blob, good_blob])
        self.assertEqual(sims[0], 0.0)
        self.assertAlmostEqual(sims[1], 1.0, places=5)


class MemoryVectorRecallIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._prev_data_dir = os.environ.get("AIONSHOME_DATA_DIR")
        self._tmp = tempfile.TemporaryDirectory(prefix="aion_vec_accel_")
        self._tmp_dir = self._tmp.name
        self._db_path = Path(self._tmp_dir) / "vec_accel.db"
        os.environ["AIONSHOME_DATA_DIR"] = self._tmp_dir
        self._patches = [
            patch.object(config, "DATA_DIR", Path(self._tmp_dir)),
            patch.object(config, "DB_PATH", self._db_path),
            patch.object(database, "DB_PATH", self._db_path),
        ]
        for p in self._patches:
            p.start()
        for p_val in (config.DATA_DIR, config.DB_PATH, database.DB_PATH):
            self.assertEqual(
                os.path.commonpath([os.path.abspath(str(p_val)), os.path.abspath(self._tmp_dir)]),
                os.path.abspath(self._tmp_dir),
            )
        memory.clear_embedding_cache()
        memory.clear_vector_index_cache()
        await init_db()
        now = time.time()
        self.q_vec = [1.0, 0.0, 0.0, 0.0]
        self.high_blob = memory._pack_embedding([0.99, 0.14, 0.0, 0.0])
        self.low_blob = memory._pack_embedding([0.0, 1.0, 0.0, 0.0])
        self.topic_blob = memory._pack_embedding([0.85, 0.52, 0.0, 0.0])

        async with get_db() as db:
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, embedding, keywords, importance, unresolved, archive_state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                ("mem_101", "周末去西湖喝龙井茶", "event", now - 3600, self.high_blob, "西湖,龙井茶", 0.8, 0),
            )
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, embedding, keywords, importance, unresolved, archive_state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                ("mem_102", "修好了阳台的灯", "fact", now - 7200, self.low_blob, "阳台,修灯", 0.4, 0),
            )
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, embedding, keywords, importance, unresolved, archive_state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                ("mem_103", "答应过周末挑新茶叶", "promise", now - 10800, self.topic_blob, "茶叶", 0.7, 0),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (room_id, scope, content, keywords, importance, unresolved, created_at, embedding, archive_state) "
                "VALUES (?, 'connor', ?, ?, ?, ?, ?, ?, 'active')",
                ("room_cr", "约好一起喝抹茶拿铁", "抹茶拿铁,咖啡", 0.8, 0, now - 3600, self.high_blob),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (room_id, scope, content, keywords, importance, unresolved, created_at, embedding, archive_state) "
                "VALUES (?, 'connor', ?, ?, ?, ?, ?, ?, 'active')",
                ("room_cr", "整理书架分类标签", "书架,整理", 0.4, 0, now - 7200, self.low_blob),
            )
            await db.commit()

    async def asyncTearDown(self):
        memory.clear_vector_index_cache()
        memory.clear_embedding_cache()
        for p in reversed(self._patches):
            p.stop()
        if self._prev_data_dir is None:
            os.environ.pop("AIONSHOME_DATA_DIR", None)
        else:
            os.environ["AIONSHOME_DATA_DIR"] = self._prev_data_dir
        self._tmp.cleanup()

    async def test_recall_and_surfacing_preserve_expected_ranking(self):
        with patch.object(memory, "get_embedding", new=AsyncMock(return_value=self.q_vec)), \
             patch.object(chatroom, "get_embedding", new=AsyncMock(return_value=self.q_vec)):
            matched, debug_top6 = await memory.recall_memories("喝龙井茶", ["龙井茶"], top_k=5)
            surfaced, surfaced_ids = await memory.build_surfacing_memories(topic="茶叶", max_total=3)
            cr_matched = await chatroom.recall_chatroom_memories("抹茶拿铁", "room_cr", "connor", ["抹茶拿铁"], top_k=5)
            cr_surfaced, cr_surfaced_ids = await chatroom.build_surfacing_chatroom_memories(topic="抹茶", max_total=3)

        self.assertGreaterEqual(len(matched), 1)
        self.assertEqual(matched[0]["id"], "mem_101")
        self.assertGreater(debug_top6[0]["vec_sim"], 0.9)
        self.assertTrue({"mem_101", "mem_103"}.issubset(surfaced_ids))
        self.assertEqual(surfaced[0]["id"], "mem_101")

        self.assertGreaterEqual(len(cr_matched), 1)
        self.assertIn("抹茶拿铁", cr_matched[0]["content"])
        self.assertGreater(cr_matched[0]["vec_sim"], 0.9)
        self.assertGreaterEqual(len(cr_surfaced_ids), 1)
        self.assertIn("抹茶拿铁", cr_surfaced[0]["content"])


    async def test_top_five_backup_pool_only_contains_eligible_cards_from_the_same_store(self):
        primary_cards = ("青砖壁画", "夜间花市", "竹林鸟鸣", "沙洲日落", "盐田潮汐", "暖炉小羊")
        companion_cards = ("绒线小帽", "圆盘颗粒", "茴香田野", "茧房雨幕", "陶俑墓坑", "蘑菇拼盘")
        async with get_db() as db:
            await db.executemany(
                "INSERT INTO memories (id, content, type, created_at, embedding, archive_state) "
                "VALUES (?, ?, 'event', ?, ?, 'active')",
                [(f"fixture_p_{i}", text, time.time(), self.high_blob) for i, text in enumerate(primary_cards)],
            )
            await db.executemany(
                "INSERT INTO chatroom_memories (room_id, scope, content, created_at, embedding, archive_state) "
                "VALUES ('room_cr', 'connor', ?, ?, ?, 'active')",
                [(text, time.time(), self.high_blob) for text in companion_cards],
            )
            await db.commit()

        primary_extra, companion_extra = [], []
        with patch.object(memory, "get_embedding", new=AsyncMock(return_value=self.q_vec)), patch.object(
            chatroom, "get_embedding", new=AsyncMock(return_value=self.q_vec),
        ):
            primary = await chatroom.recall_main_chat_memories(
                "合成检索问题", top_k=5, extra_matches=primary_extra,
            )
            companion = await chatroom.recall_chatroom_memories(
                "合成检索问题", "", "connor", top_k=5, extra_matches=companion_extra,
            )

        self.assertEqual((len(primary), len(companion)), (5, 5))
        self.assertTrue(primary_extra and companion_extra)
        self.assertTrue(set(primary_cards) <= {m["content"] for m in primary + primary_extra})
        self.assertTrue(set(companion_cards) <= {m["content"] for m in companion + companion_extra})
        self.assertFalse(set(companion_cards) & {m["content"] for m in primary + primary_extra})
        self.assertFalse(set(primary_cards) & {m["content"] for m in companion + companion_extra})
        self.assertFalse(any(m["id"] == "mem_102" for m in primary + primary_extra))
        self.assertFalse(any("整理书架" in m["content"] for m in companion + companion_extra))


if __name__ == "__main__":
    unittest.main()
