import scene_migration
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def local_ts(value: str) -> float:
    return datetime.strptime(value, "%Y-%m-%d %H:%M").timestamp()


class CalendarCompressionCandidateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "chat.db"

    def tearDown(self):
        self.tmp.cleanup()

    def _connect(self):
        return aiosqlite.connect(self.db_path)

    async def asyncSetUp(self):
        async with self._connect() as db:
            await db.execute(
                "CREATE TABLE memories ("
                "id TEXT PRIMARY KEY, content TEXT NOT NULL, type TEXT, created_at REAL, "
                "source_conv TEXT, embedding BLOB, keywords TEXT, importance REAL, "
                "source_start_ts REAL, source_end_ts REAL, source_msg_id TEXT, "
                "compression_stage INTEGER DEFAULT 0, archive_state TEXT DEFAULT 'active', "
                "period_kind TEXT DEFAULT '', period_start_ts REAL, period_end_ts REAL, "
                "compression_batch_id TEXT DEFAULT '')"
            )
            await db.execute(
                "CREATE TABLE chatroom_memories ("
                "id TEXT PRIMARY KEY, room_id TEXT, scope TEXT DEFAULT 'connor', content TEXT NOT NULL, "
                "keywords TEXT, importance REAL, embedding BLOB, source_start_ts REAL, "
                "source_end_ts REAL, created_at REAL, unresolved INTEGER DEFAULT 0, "
                "source_msg_id TEXT, memory_kind TEXT DEFAULT 'daily', "
                "compression_stage INTEGER DEFAULT 0, archive_state TEXT DEFAULT 'active', "
                "period_kind TEXT DEFAULT '', period_start_ts REAL, period_end_ts REAL, "
                "compression_batch_id TEXT DEFAULT '')"
            )
            await db.commit()

    async def _insert_main(self, mem_id, when, *, stage=0, archive_state="active", period_kind=""):
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO memories ("
                "id, content, type, created_at, source_start_ts, source_end_ts, source_msg_id, "
                "compression_stage, archive_state, period_kind"
                ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    mem_id,
                    f"memory {mem_id}",
                    "daily",
                    when,
                    when,
                    when,
                    json.dumps([f"private:{mem_id}"]),
                    stage,
                    archive_state,
                    period_kind,
                ),
            )
            await db.commit()

    async def test_memory_day_uses_five_am_boundary(self):
        import memory_compression

        before = memory_compression.memory_day_for_ts(local_ts("2026-07-09 04:59"))
        after = memory_compression.memory_day_for_ts(local_ts("2026-07-09 05:00"))

        self.assertEqual(before, "2026-07-08")
        self.assertEqual(after, "2026-07-09")

    async def test_five_am_makes_the_eighth_day_eligible_in_each_store(self):
        import memory_compression

        for day in (24, 25, 26):
            await self._insert_main(f"day-{day}", local_ts(f"2026-09-{day} 12:00"))
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO chatroom_memories (id, content, created_at, source_start_ts, source_end_ts) "
                "SELECT id, content, created_at, source_start_ts, source_end_ts FROM memories"
            )
            await db.commit()

        with patch.object(memory_compression, "get_db", self._connect):
            for target in ("main", "chatroom"):
                with self.subTest(target=target):
                    before = await memory_compression.compression_preview(
                        target, "daily", now_ts=local_ts("2026-10-03 04:59")
                    )
                    ready = await memory_compression.compression_preview(
                        target, "daily", now_ts=local_ts("2026-10-03 05:00")
                    )
                    self.assertEqual([p["label"] for p in before["periods"]], ["2026-09-24"])
                    self.assertEqual([p["label"] for p in ready["periods"]], ["2026-09-24", "2026-09-25"])

    async def test_history_keeps_old_counts_filters_store_and_pages_successful_batches(self):
        import memory_compression

        with patch.object(memory_compression, "get_db", self._connect):
            await memory_compression.ensure_calendar_compression_schema()
            async with self._connect() as db:
                for batch_id, target, status, completed in (
                    ("old", "main", "completed", 1), ("new", "main", "completed", 2),
                    ("pending", "main", "applying", 3), ("other", "chatroom", "completed", 4),
                ):
                    await db.execute(
                        "INSERT INTO memory_compression_batches "
                        "(id,target,level,model_key,status,period_start_ts,period_end_ts,input_count,output_count,created_at,completed_at) "
                        "VALUES (?,?,'daily','model',?,?,?,20,5,0,?)",
                        (batch_id, target, status, local_ts("2026-08-29 05:00"), local_ts("2026-09-01 05:00"), completed),
                    )
                await db.commit()
            first = await memory_compression.list_compression_history("main", limit=1)
            older = await memory_compression.list_compression_history("main", limit=1, offset=1)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["items"][0]["id"], "new")
        self.assertEqual(first["items"][0]["period_label"], "2026-08-29～2026-08-31")
        self.assertEqual(first["items"][0]["delta"], -15)
        self.assertEqual(first["items"][0]["reduction_percent"], 75)
        self.assertIsNone(first["items"][0]["durable_output_count"])
        self.assertEqual(older["items"][0]["id"], "old")
        self.assertFalse(older["has_more"])

    async def test_chatroom_compression_uses_its_own_persona_and_leaves_event_without_reflection(self):
        import chatroom
        import memory_compression

        async with self._connect() as db:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_summary TEXT DEFAULT ''")
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_detail_level TEXT DEFAULT 'summary'")
            await db.execute(
                "INSERT INTO chatroom_memories (id,content,created_at,memory_kind) VALUES ('old','一起做饭',?,'daily')",
                (local_ts("2026-07-08 10:00"),),
            )
            await db.commit()
        model = AsyncMock(return_value={
            "periods": [{"period": "2026-07-08", "memories": [{
                "content": "一起做饭", "source_memory_ids": ["M1"]
            }]}]
        })
        with patch.object(memory_compression, "get_db", self._connect), patch.object(
            memory_compression, "MODELS", {"cheap": {"provider": "test"}}
        ), patch.object(memory_compression, "_call_compression_model", model), patch.object(
            memory_compression, "_embedding_for_content", AsyncMock(return_value=None)
        ), patch.object(memory_compression, "load_worldbook", return_value={
            "user_name": "小雨", "ai_persona": "不该带入的主角色设定"
        }), patch.object(chatroom, "load_chatroom_config", return_value={"connor_name": "远帆"}), patch.object(
            chatroom, "_read_connor_persona", return_value="稳重，偶尔调侃"
        ):
            result = await memory_compression.run_calendar_compression(
                "chatroom", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            )
            events = await memory_compression.list_compression_events(since=0)
            async with self._connect() as db:
                output = await (await db.execute(
                    "SELECT source_memory_ids FROM chatroom_memories WHERE compression_batch_id!=''"
                )).fetchone()
        self.assertTrue(result["ok"])
        self.assertEqual(json.loads(output[0]), ["old"])
        model.assert_awaited_once()
        prompt = model.await_args.args[1]
        self.assertIn("远帆", prompt)
        self.assertIn("稳重，偶尔调侃", prompt)
        self.assertNotIn("不该带入的主角色设定", prompt)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["author"], "connor")
        self.assertEqual(events[0]["reflection"], "")
        self.assertIn("远帆", events[0]["title"])

    async def test_daily_preview_only_counts_active_stage_zero_days_older_than_seven_days(self):
        import memory_compression

        now = local_ts("2026-07-16 05:00")
        await self._insert_main("eligible-a", local_ts("2026-07-08 10:00"))
        await self._insert_main("eligible-b", local_ts("2026-07-08 23:00"))
        await self._insert_main("too-new", local_ts("2026-07-09 10:00"))
        await self._insert_main("already-daily", local_ts("2026-07-01 10:00"), stage=1, period_kind="day")
        await self._insert_main("cold", local_ts("2026-07-01 10:00"), archive_state="cold")

        with patch.object(memory_compression, "get_db", self._connect):
            preview = await memory_compression.compression_preview("main", "daily", now_ts=now)

        self.assertEqual(preview["memory_count"], 2)
        self.assertEqual(preview["period_count"], 1)
        self.assertEqual(preview["periods"][0]["label"], "2026-07-08")
        self.assertEqual(preview["periods"][0]["memory_count"], 2)

    async def test_weekly_preview_waits_until_the_whole_week_is_thirty_days_old(self):
        import memory_compression

        # July 6-12 ends July 13 at 05:00; it reaches 30 days on August 12.
        await self._insert_main("eligible-week", local_ts("2026-07-08 10:00"), stage=1, period_kind="day")
        await self._insert_main("newer-week", local_ts("2026-07-14 10:00"), stage=1, period_kind="day")

        with patch.object(memory_compression, "get_db", self._connect):
            before = await memory_compression.compression_preview(
                "main", "weekly", now_ts=local_ts("2026-08-12 04:59")
            )
            ready = await memory_compression.compression_preview(
                "main", "weekly", now_ts=local_ts("2026-08-12 05:00")
            )

        self.assertEqual(before["memory_count"], 0)
        self.assertEqual(ready["memory_count"], 1)
        self.assertEqual(ready["periods"][0]["label"], "2026-07-06 ~ 2026-07-12")

    async def test_weekly_preview_requires_no_uncompressed_daily_rows_in_the_week(self):
        import memory_compression

        now = local_ts("2026-10-11 05:00")
        await self._insert_main("compressed-day", local_ts("2026-07-08 10:00"), stage=1, period_kind="day")
        await self._insert_main("raw-day", local_ts("2026-07-09 10:00"), stage=0)

        with patch.object(memory_compression, "get_db", self._connect):
            blocked = await memory_compression.compression_preview("main", "weekly", now_ts=now)

        self.assertEqual(blocked["memory_count"], 0)
        self.assertEqual(blocked["period_count"], 0)

        async with self._connect() as db:
            await db.execute(
                "UPDATE memories SET archive_state='cold' WHERE id='raw-day'"
            )
            await db.commit()

        with patch.object(memory_compression, "get_db", self._connect):
            preview = await memory_compression.compression_preview("main", "weekly", now_ts=now)

        self.assertEqual(preview["memory_count"], 1)
        self.assertEqual(preview["period_count"], 1)
        self.assertEqual(preview["periods"][0]["label"], "2026-07-06 ~ 2026-07-12")

    async def test_monthly_preview_waits_until_the_whole_month_is_120_days_old(self):
        import memory_compression

        # June 2025 ends July 1 at 05:00; it reaches 120 days on October 29.
        await self._insert_main("june-week", local_ts("2025-06-18 10:00"), stage=2, period_kind="week")
        await self._insert_main("july-week", local_ts("2025-07-10 10:00"), stage=2, period_kind="week")

        with patch.object(memory_compression, "get_db", self._connect):
            before = await memory_compression.compression_preview(
                "main", "monthly", now_ts=local_ts("2025-10-29 04:59")
            )
            ready = await memory_compression.compression_preview(
                "main", "monthly", now_ts=local_ts("2025-10-29 05:00")
            )

        self.assertEqual(before["memory_count"], 0)
        self.assertEqual(ready["memory_count"], 1)
        self.assertEqual(ready["periods"][0]["label"], "2025-06")

    async def test_monthly_preview_waits_until_no_daily_capsules_remain(self):
        import memory_compression

        now = local_ts("2026-07-16 12:00")
        await self._insert_main("june-week", local_ts("2025-06-18 10:00"), stage=2, period_kind="week")
        await self._insert_main("june-day", local_ts("2025-06-20 10:00"), stage=1, period_kind="day")

        with patch.object(memory_compression, "get_db", self._connect):
            preview = await memory_compression.compression_preview("main", "monthly", now_ts=now)

        self.assertEqual(preview["memory_count"], 0)
        self.assertEqual(preview["period_count"], 0)

    async def test_monthly_preview_waits_until_no_raw_daily_rows_remain(self):
        import memory_compression

        now = local_ts("2026-07-16 12:00")
        await self._insert_main("june-week", local_ts("2025-06-18 10:00"), stage=2, period_kind="week")
        await self._insert_main("june-raw", local_ts("2025-06-21 10:00"), stage=0, period_kind="")

        with patch.object(memory_compression, "get_db", self._connect):
            preview = await memory_compression.compression_preview("main", "monthly", now_ts=now)

        self.assertEqual(preview["memory_count"], 0)
        self.assertEqual(preview["period_count"], 0)

    async def test_legacy_compressed_daily_memories_become_stage_one_day_capsules_only(self):
        import memory_compression

        old_day = local_ts("2026-06-20 00:00")
        await self._insert_main("legacy-stage-one", old_day, stage=1)
        await self._insert_main("legacy-stage-two", old_day, stage=2)
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO memories ("
                "id, content, type, created_at, source_start_ts, source_end_ts, "
                "compression_stage, archive_state, period_kind"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "long-term",
                    "长期重要",
                    "important",
                    old_day,
                    old_day,
                    old_day,
                    1,
                    "active",
                    "",
                ),
            )
            await db.commit()

        with patch.object(memory_compression, "get_db", self._connect):
            result = await memory_compression.migrate_legacy_daily_capsules()

        self.assertEqual(result["main"], 2)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            migrated = await (
                await db.execute(
                    "SELECT id, compression_stage, period_kind, period_start_ts, period_end_ts "
                    "FROM memories WHERE id LIKE 'legacy-%' ORDER BY id"
                )
            ).fetchall()
            important = await (
                await db.execute(
                    "SELECT compression_stage, period_kind FROM memories WHERE id='long-term'"
                )
            ).fetchone()

        self.assertEqual([row["compression_stage"] for row in migrated], [1, 1])
        self.assertEqual([row["period_kind"] for row in migrated], ["day", "day"])
        self.assertEqual(
            datetime.fromtimestamp(migrated[0]["period_start_ts"]).strftime("%Y-%m-%d %H:%M"),
            "2026-06-20 05:00",
        )
        self.assertEqual(
            datetime.fromtimestamp(migrated[0]["period_end_ts"]).strftime("%Y-%m-%d %H:%M"),
            "2026-06-21 05:00",
        )
        self.assertEqual(important["compression_stage"], 1)
        self.assertEqual(important["period_kind"], "")


class CalendarCompressionRunTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "chat.db"

    def tearDown(self):
        self.tmp.cleanup()

    def _connect(self):
        return aiosqlite.connect(self.db_path)

    async def asyncSetUp(self):
        async with self._connect() as db:
            await db.execute(
                "CREATE TABLE memories ("
                "id TEXT PRIMARY KEY, content TEXT NOT NULL, type TEXT, created_at REAL, "
                "source_conv TEXT, embedding BLOB, keywords TEXT, importance REAL, "
                "source_start_ts REAL, source_end_ts REAL, unresolved INTEGER DEFAULT 0, "
                "source_msg_id TEXT, compression_stage INTEGER DEFAULT 0, "
                "evidence_summary TEXT DEFAULT '', evidence_detail_level TEXT DEFAULT 'summary', "
                "archive_state TEXT DEFAULT 'active', archived_at REAL, period_kind TEXT DEFAULT '', "
                "period_start_ts REAL, period_end_ts REAL, compression_batch_id TEXT DEFAULT '')"
            )
            await db.commit()

    async def _insert(self, mem_id, when):
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO memories ("
                "id, content, type, created_at, source_start_ts, source_end_ts, source_msg_id"
                ") VALUES (?,?,?,?,?,?,?)",
                (
                    mem_id,
                    "一条不包含数据库标识的摘要内容",
                    "daily",
                    when,
                    when,
                    when,
                    json.dumps([f"private:{mem_id}"]),
                ),
            )
            await db.commit()

    async def test_zero_candidates_do_not_call_model(self):
        import memory_compression

        model_call = AsyncMock()
        with patch.object(memory_compression, "get_db", self._connect), patch.object(
            memory_compression, "_call_compression_model", model_call
        ), patch.object(memory_compression, "MODELS", {"cheap": {"provider": "test"}}):
            result = await memory_compression.run_calendar_compression(
                "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_candidates")
        model_call.assert_not_awaited()

    async def test_invalid_reflection_and_failed_refresh_do_not_fail_compression(self):
        import memory_compression
        from ws import manager

        for index, reflection in enumerate((None, {"bad": "shape"}, ["wrong"], 42)):
            with self.subTest(reflection=reflection):
                await self._insert(f"input-{index}", local_ts("2026-07-08 10:00"))
                model = AsyncMock(return_value={
                    "periods": [{"period": "2026-07-08", "memories": [{"content": "保留的重要经历"}]}],
                    "reflection": reflection,
                })
                with patch.object(memory_compression, "get_db", self._connect), patch.object(
                    memory_compression, "MODELS", {"cheap": {"provider": "test"}}
                ), patch.object(memory_compression, "_call_compression_model", model), patch.object(
                    memory_compression, "_embedding_for_content", AsyncMock(return_value=None)
                ), patch.object(manager, "broadcast", AsyncMock(side_effect=RuntimeError("offline"))):
                    result = await memory_compression.run_calendar_compression(
                        "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
                    )
                    events = await memory_compression.list_compression_events(since=0)
                self.assertTrue(result["ok"])
                model.assert_awaited_once()
                self.assertEqual(len(events), index + 1)
                self.assertEqual(events[0]["reflection"], "")
                self.assertIn("2026-07-08", events[0]["title"])
                self.assertTrue(events[0]["detail"])

    async def test_concurrent_runs_recheck_candidates_before_calling_model(self):
        import asyncio
        import memory_compression

        await self._insert("shared-input", local_ts("2026-07-08 10:00"))
        entered = asyncio.Event()
        release = asyncio.Event()

        async def generate(*args):
            entered.set()
            await release.wait()
            return {"periods": [{"period": "2026-07-08", "memories": [{"content": "保留的经历"}]}]}

        model_call = AsyncMock(side_effect=generate)
        with patch.object(memory_compression, "get_db", self._connect), patch.object(
            memory_compression, "_RUN_LOCKS", {}
        ), patch.object(memory_compression, "MODELS", {"cheap": {"provider": "test"}}), patch.object(
            memory_compression, "_call_compression_model", model_call
        ), patch.object(memory_compression, "_embedding_for_content", AsyncMock(return_value=None)):
            first = asyncio.create_task(memory_compression.run_calendar_compression(
                "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            ))
            await asyncio.wait_for(entered.wait(), timeout=5)
            second = asyncio.create_task(memory_compression.run_calendar_compression(
                "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            ))
            await asyncio.sleep(0)
            release.set()
            first_result, second_result = await asyncio.gather(first, second)
        self.assertTrue(first_result["ok"])
        self.assertEqual(second_result["reason"], "no_candidates")
        model_call.assert_awaited_once()

    async def test_background_job_persists_progress_and_blocks_duplicate_start(self):
        import memory_compression

        await self._insert("job-input", local_ts("2026-07-08 10:00"))
        release = __import__("asyncio").Event()

        async def fake_run(target, level, model_key, *, now_ts=None, progress_callback=None):
            if progress_callback:
                await progress_callback({
                    "completed_calls": 0,
                    "total_calls": 1,
                    "processed_inputs": 0,
                    "created_outputs": 0,
                    "message": "正在调用模型",
                })
            await release.wait()
            return {
                "ok": True,
                "input_count": 1,
                "output_count": 1,
                "model_calls": 1,
                "message": "完成",
            }

        with patch.object(memory_compression, "get_db", self._connect), patch.object(
            memory_compression, "run_calendar_compression", fake_run
        ), patch.object(memory_compression, "MODELS", {"cheap": {"provider": "test"}}):
            first = await memory_compression.create_calendar_compression_job(
                "main", "daily", "cheap"
            )
            await __import__("asyncio").sleep(0.05)
            duplicate = await memory_compression.create_calendar_compression_job(
                "main", "daily", "cheap"
            )
            running = await memory_compression.get_calendar_compression_job(first["job"]["id"])
            release.set()
            await __import__("asyncio").sleep(0.05)
            completed = await memory_compression.get_calendar_compression_job(first["job"]["id"])

        self.assertTrue(first["ok"])
        self.assertEqual(first["job"]["status"], "queued")
        self.assertFalse(duplicate["ok"])
        self.assertEqual(duplicate["reason"], "already_running")
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["progress"]["message"], "正在调用模型")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["result"]["output_count"], 1)

    async def test_valid_run_archives_inputs_and_records_precise_lineage(self):
        import memory_compression

        when = local_ts("2026-07-08 10:00")
        await self._insert("old-1", when)
        await self._insert("old-2", when + 60)
        model_call = AsyncMock(
            return_value={
                "periods": [
                    {
                        "period": "2026-07-08",
                        "memories": [
                            {
                                "content": "2026-07-08，完成一事",
                                "keywords": ["项目"],
                                "importance": 0.55,
                                "source_memory_ids": ["M1", "M1"],
                            }
                        ],
                        "keep_ids": ["M2"],
                    }
                ]
            }
        )
        with patch.object(memory_compression, "get_db", self._connect), patch.object(
            memory_compression, "_call_compression_model", model_call
        ), patch.object(memory_compression, "MODELS", {"cheap": {"provider": "test"}}), patch.object(
            memory_compression, "_embedding_for_content", AsyncMock(return_value=None)
        ):
            result = await memory_compression.run_calendar_compression(
                "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["input_count"], 2)
        self.assertEqual(result["output_count"], 2)
        sent_prompt = model_call.await_args.args[1]
        self.assertNotIn('"id"', sent_prompt)
        self.assertNotIn("private:", sent_prompt)
        self.assertNotIn("old-1", sent_prompt)
        self.assertNotIn("old-2", sent_prompt)

        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            old_rows = await (
                await db.execute("SELECT id, archive_state, source_msg_id FROM memories WHERE id LIKE 'old-%'")
            ).fetchall()
            output = await (
                await db.execute(
                    "SELECT id, archive_state, compression_stage, period_kind, compression_batch_id "
                    "FROM memories WHERE id NOT LIKE 'old-%' AND content='2026-07-08，完成一事'"
                )
            ).fetchone()
            input_links = await (
                await db.execute(
                    "SELECT memory_id FROM memory_compression_batch_inputs ORDER BY memory_id"
                )
            ).fetchall()

        self.assertEqual([row["archive_state"] for row in old_rows], ["cold", "cold"])
        self.assertEqual(json.loads(old_rows[0]["source_msg_id"]), ["private:old-1"])
        self.assertEqual(output["archive_state"], "active")
        self.assertEqual(output["compression_stage"], 1)
        self.assertEqual(output["period_kind"], "day")
        self.assertTrue(output["compression_batch_id"])
        self.assertEqual([row["memory_id"] for row in input_links], ["old-1", "old-2"])

        with patch.object(memory_compression, "get_db", self._connect):
            source_ids = await memory_compression.resolve_source_message_ids("main", output["id"])
        self.assertEqual(source_ids, ["private:old-1"])

    async def test_invalid_or_missing_lineage_keeps_original_memories_active(self):
        import memory_compression

        await self._insert('input-a', local_ts('2026-07-08 10:00'))
        await self._insert('input-b', local_ts('2026-07-08 11:00'))
        for parents in (None, [], ['M99'], ['input-a'], 'M1', [1]):
            model = AsyncMock(return_value={'periods': [{'period': '2026-07-08', 'memories': [
                {'content': '一起做饭', 'source_memory_ids': parents}
            ]}]})
            with patch.object(memory_compression, 'get_db', self._connect), patch.object(
                memory_compression, 'MODELS', {'cheap': {'provider': 'test'}}
            ), patch.object(memory_compression, '_call_compression_model', model):
                result = await memory_compression.run_calendar_compression(
                    'main', 'daily', 'cheap', now_ts=local_ts('2026-07-16 05:00'))
            self.assertEqual(result['reason'], 'invalid_source_lineage')
        async with self._connect() as db:
            rows = await (await db.execute('SELECT archive_state FROM memories')).fetchall()
        self.assertEqual(rows, [('active',), ('active',)])

    async def test_short_refs_cannot_link_memories_from_another_period(self):
        import memory_compression

        await self._insert('day-one', local_ts('2026-07-07 10:00'))
        await self._insert('day-two', local_ts('2026-07-08 10:00'))
        model = AsyncMock(return_value={'periods': [
            {'period': '2026-07-07', 'memories': [
                {'content': '保留的经历', 'source_memory_ids': ['M2']}
            ]},
            {'period': '2026-07-08', 'memories': []},
        ]})
        with patch.object(memory_compression, 'get_db', self._connect), patch.object(
            memory_compression, 'MODELS', {'cheap': {'provider': 'test'}}
        ), patch.object(memory_compression, '_call_compression_model', model):
            result = await memory_compression.run_calendar_compression(
                'main', 'daily', 'cheap', now_ts=local_ts('2026-07-16 05:00'))
        self.assertEqual(result['reason'], 'invalid_source_lineage')
        async with self._connect() as db:
            rows = await (await db.execute('SELECT archive_state FROM memories')).fetchall()
        self.assertEqual(rows, [('active',), ('active',)])

    async def test_reflection_uses_same_call_and_event_is_not_duplicated(self):
        import memory_compression

        await self._insert("reflect-input", local_ts("2026-07-08 10:00"))
        await self._insert("reflect-input-2", local_ts("2026-07-08 11:00"))
        reflection = "那天的努力，我记住了。"
        model = AsyncMock(return_value={
            "periods": [{"period": "2026-07-08", "memories": [{"content": "完成一个项目", "source_memory_ids": ["M1", "M2"]}]}],
            "durable_facts": [{"content": "喜欢一起做项目", "source_memory_ids": ["M2"]}],
            "reflection": reflection,
        })
        with patch.object(memory_compression, "get_db", self._connect), patch.object(
            memory_compression, "MODELS", {"cheap": {"provider": "test"}}
        ), patch.object(memory_compression, "_call_compression_model", model), patch.object(
            memory_compression, "_embedding_for_content", AsyncMock(return_value=None)
        ), patch.object(memory_compression, "load_worldbook", return_value={
            "ai_name": "星舟", "user_name": "小雨", "ai_persona": "沉静温柔，喜欢园艺"
        }):
            result = await memory_compression.run_calendar_compression(
                "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            )
            first = await memory_compression.list_compression_events(since=0)
            again = await memory_compression.list_compression_events(since=0)
            history = await memory_compression.list_compression_history("main")
        self.assertTrue(result["ok"])
        model.assert_awaited_once()
        prompt = model.await_args.args[1]
        for value in ("星舟", "小雨", "沉静温柔，喜欢园艺"):
            self.assertIn(value, prompt)
        self.assertEqual(first, again)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["reflection"], reflection)
        self.assertEqual(first[0]["author"], "aion")
        self.assertIn("星舟", first[0]["title"])
        record = history["items"][0]
        self.assertEqual((record["input_count"], record["output_count"]), (2, 2))
        self.assertEqual((record["memory_output_count"], record["durable_output_count"]), (1, 1))
        self.assertEqual(record["delta"], 0)
        async with self._connect() as db:
            rows = await (await db.execute("SELECT content FROM memories")).fetchall()
            outputs = await (await db.execute(
                "SELECT content,source_memory_ids FROM memories WHERE compression_batch_id!=''"
            )).fetchall()
        self.assertNotIn(reflection, [row[0] for row in rows])
        self.assertEqual({content: json.loads(parents) for content, parents in outputs}, {
            '完成一个项目': ['reflect-input', 'reflect-input-2'], '喜欢一起做项目': ['reflect-input-2'],
        })

    async def test_expanded_output_keeps_inputs_active_without_extra_calls_or_events(self):
        import memory_compression

        await self._insert("keep-original", local_ts("2026-07-08 10:00"))
        for response in (
            {"memories": [{"content": "经历"}], "durable_facts": [{"content": "承诺"}]},
            {"memories": [{"content": "很冗长的情感扩写" * 20}]},
        ):
            with self.subTest(response=response):
                model = AsyncMock(return_value={
                    "periods": [{"period": "2026-07-08", "memories": response["memories"]}],
                    "durable_facts": response.get("durable_facts", []),
                })
                embedding = AsyncMock()
                with patch.object(memory_compression, "get_db", self._connect), patch.object(
                    memory_compression, "MODELS", {"cheap": {"provider": "test"}}
                ), patch.object(memory_compression, "_call_compression_model", model), patch.object(
                    memory_compression, "_embedding_for_content", embedding
                ):
                    result = await memory_compression.run_calendar_compression(
                        "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
                    )
                    self.assertEqual(await memory_compression.list_compression_events(since=0), [])
                self.assertEqual(result["reason"], "compression_expanded")
                self.assertFalse(result["ok"])
                model.assert_awaited_once()
                embedding.assert_not_awaited()
                async with self._connect() as db:
                    rows = await (await db.execute("SELECT id, archive_state FROM memories")).fetchall()
                self.assertEqual(rows, [("keep-original", "active")])

    async def test_missing_period_in_model_output_keeps_every_input_active(self):
        import memory_compression

        await self._insert("day-one", local_ts("2026-07-07 10:00"))
        await self._insert("day-two", local_ts("2026-07-08 10:00"))
        model_call = AsyncMock(
            return_value={
                "periods": [
                    {
                        "period": "2026-07-07",
                        "memories": [{"content": "只返回了一天。", "keywords": [], "importance": 0.4}],
                    }
                ]
            }
        )
        with patch.object(memory_compression, "get_db", self._connect), patch.object(
            memory_compression, "_call_compression_model", model_call
        ), patch.object(memory_compression, "MODELS", {"cheap": {"provider": "test"}}):
            result = await memory_compression.run_calendar_compression(
                "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "invalid_model_output")
        async with self._connect() as db:
            states = await (
                await db.execute("SELECT archive_state FROM memories ORDER BY id")
            ).fetchall()
        self.assertEqual([row[0] for row in states], ["active", "active"])
        with patch.object(memory_compression, "get_db", self._connect):
            self.assertEqual(await memory_compression.list_compression_events(since=0), [])

    async def test_compressed_output_preserves_source_time_span_and_skips_downgraded_fact(self):
        import memory_compression

        t1 = local_ts("2026-07-08 16:40")
        t2 = local_ts("2026-07-08 21:15")
        await self._insert("early", t1)
        await self._insert("late", t2)
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, source_start_ts, source_end_ts, "
                "source_msg_id, compression_stage, period_kind) VALUES (?,?,?,?,?,?,?,?,?)",
                ("downgraded-fact", "一条由fact降级成daily的事实", "daily", t1, t1, t1, "[]", 0, "fact"),
            )
            await db.commit()

        model = AsyncMock(return_value={
            "periods": [{
                "period": "2026-07-08",
                "memories": [{"content": "当天下午到晚上的经历合并。", "source_memory_ids": ["M1", "M2"]}],
            }]
        })
        with patch.object(memory_compression, "get_db", self._connect), patch.object(
            memory_compression, "_call_compression_model", model
        ), patch.object(memory_compression, "MODELS", {"cheap": {"provider": "test"}}), patch.object(
            memory_compression, "_embedding_for_content", AsyncMock(return_value=None)
        ):
            result = await memory_compression.run_calendar_compression(
                "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["input_count"], 2)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            out = await (await db.execute(
                "SELECT source_start_ts, source_end_ts, period_start_ts, period_end_ts "
                "FROM memories WHERE compression_stage=1"
            )).fetchone()
            fact_state = await (await db.execute(
                "SELECT archive_state FROM memories WHERE id='downgraded-fact'"
            )).fetchone()
        self.assertEqual(out["source_start_ts"], t1)
        self.assertEqual(out["source_end_ts"], t2)
        self.assertEqual(out["period_start_ts"], local_ts("2026-07-08 05:00"))
        self.assertEqual(out["period_end_ts"], local_ts("2026-07-09 05:00"))
        self.assertEqual(fact_state["archive_state"], "active")

    async def test_passive_source_details_trace_compressed_lineage(self):
        import chatroom
        import memory
        import memory_compression

        when = local_ts("2026-07-08 16:40")
        async with self._connect() as db:
            await db.execute(
                "CREATE TABLE messages (id TEXT PRIMARY KEY, conv_id TEXT, role TEXT, content TEXT, created_at REAL)"
            )
            await db.execute(
                "CREATE TABLE chatroom_rooms (id TEXT PRIMARY KEY, type TEXT)"
            )
            await db.execute(
                "CREATE TABLE chatroom_messages (id TEXT PRIMARY KEY, room_id TEXT, sender TEXT, content TEXT, created_at REAL)"
            )
            await db.execute(
                "CREATE TABLE chatroom_memories ("
                "id TEXT PRIMARY KEY, room_id TEXT, scope TEXT, content TEXT, keywords TEXT, "
                "importance REAL, embedding BLOB, source_start_ts REAL, source_end_ts REAL, "
                "created_at REAL, unresolved INTEGER DEFAULT 0, source_msg_id TEXT, "
                "memory_kind TEXT, compression_stage INTEGER DEFAULT 0, evidence_summary TEXT DEFAULT '', "
                "evidence_detail_level TEXT DEFAULT 'summary', archive_state TEXT DEFAULT 'active', "
                "archived_at REAL, period_kind TEXT DEFAULT '', period_start_ts REAL, "
                "period_end_ts REAL, compression_batch_id TEXT DEFAULT '', source_memory_ids TEXT)"
            )
            await db.execute("ALTER TABLE memories ADD COLUMN source_memory_ids TEXT")
            # 构造主库：10 条冷父消息用于验证上限裁剪，以及 1 条压缩摘要
            msg_ids = []
            for idx in range(10):
                mid = f"m-{idx}"
                text = f"测试梅子酒记录第 {idx} 句" if idx in (2, 7) else f"普通流水账第 {idx} 句"
                await db.execute("INSERT INTO messages VALUES (?,?,?,?,?)", (mid, "conv-1", "user", text, when + idx))
                msg_ids.append(f"private:{mid}")
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, source_start_ts, source_end_ts, "
                "source_msg_id, archive_state, compression_stage) VALUES (?,?,?,?,?,?,?,?,?)",
                ("cold-atom", "原始梅子酒记录", "daily", when, when, when + 9, json.dumps(msg_ids), "cold", 0),
            )
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, source_start_ts, source_end_ts, "
                "source_msg_id, archive_state, compression_stage, period_kind, compression_batch_id, source_memory_ids) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("comp-main", "压缩后的梅子酒摘要", "daily", when, when, when + 9, "[]", "active", 1, "day", "b1", json.dumps(["cold-atom"])),
            )
            # 构造聊天室：1 条冷父卡片 + 1 条压缩摘要
            await db.execute("INSERT INTO chatroom_rooms VALUES ('r1', 'connor_1v1')")
            await db.execute(
                "INSERT INTO chatroom_messages VALUES (?,?,?,?,?)",
                ("cm-1", "r1", "user", "群聊里的梅子酒原话", when),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id, room_id, scope, content, created_at, source_start_ts, source_end_ts, "
                "source_msg_id, memory_kind, archive_state, compression_stage) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("cold-cr", "r1", "connor", "原始群聊记录", when, when, when, json.dumps(["chatroom:cm-1"]), "daily", "cold", 0),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id, room_id, scope, content, created_at, source_start_ts, source_end_ts, "
                "source_msg_id, memory_kind, archive_state, compression_stage, compression_batch_id, source_memory_ids) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("comp-cr", "r1", "connor", "压缩后的群聊摘要", when, when, when, "[]", "daily", "active", 1, "b2", json.dumps(["cold-cr"])),
            )
            await db.commit()
            # 与启动时相同：旧结构聊天室先迁移到成员表，再按成员判定读写。
            await scene_migration.migrate(db)

        with patch.object(memory, "get_db", self._connect), patch.object(
            chatroom, "get_db", self._connect
        ):
            main_evidence = await memory.fetch_source_details(
                [{"id": "comp-main", "content": "压缩后的梅子酒摘要", "source_start_ts": when, "source_end_ts": when + 9, "source_msg_id": "[]"}],
                ["梅子酒"],
            )
            cr_evidence = await chatroom.fetch_chatroom_source_details(
                [{"id": "comp-cr", "content": "压缩后的群聊摘要", "source_start_ts": when, "source_end_ts": when, "source_msg_id": "[]"}],
                [],
            )

        self.assertIn("测试梅子酒记录第 2 句", main_evidence)
        self.assertIn("测试梅子酒记录第 7 句", main_evidence)
        self.assertNotIn("普通流水账", main_evidence)
        self.assertIn("群聊里的梅子酒原话", cr_evidence)


class CompressionPromptTests(unittest.TestCase):
    def test_levels_include_task_source_dates_budget_and_memory_ids(self):
        import memory_compression

        rows = {"private-row": {"content": "一起做饭，虽然烧糊了却笑得很开心。", "source_start_ts": local_ts("2025-06-18 12:00")}}
        for level, label, start, end, task, source_period in (
            ("daily", "2025-06-18", "2025-06-18", "2025-06-19", "日记忆压缩", "2025-06-18"),
            ("weekly", "2025-06-16 ~ 2025-06-22", "2025-06-16", "2025-06-23", "周记忆压缩", "2025-06-18"),
            ("monthly", "2025-06", "2025-06-01", "2025-07-01", "月记忆压缩", "2025-06-16 ~ 2025-06-22"),
        ):
            with self.subTest(level=level):
                periods = [{"label": label, "period_start_ts": local_ts(start + " 05:00"),
                            "period_end_ts": local_ts(end + " 05:00"), "memory_ids": ["private-row"]}]
                prompt = memory_compression._period_prompt(level, periods, rows, {"name": "星舟", "persona": "喜欢调侃"})
                payload = json.loads(prompt.rsplit("输入：", 1)[1])[0]
                self.assertIn(task, prompt)
                self.assertIn("喜欢调侃", prompt)
                self.assertIn("普通压缩卡（memories）的正文使用第三人称", prompt)
                durable_rule = prompt.split("durable_facts 属于长期重要卡。", 1)[1].split("\n", 1)[0]
                self.assertIn("第一人称", durable_rule)
                self.assertIn("没有原话就转述", durable_rule)
                self.assertEqual(payload["memories"][0]["memory_id"], "M1")
                self.assertNotIn("private-row", prompt)
                self.assertEqual(payload["period"], label)
                self.assertEqual(payload["start"], start + "T05:00")
                self.assertEqual(payload["end_exclusive"], end + "T05:00")
                self.assertEqual(payload["max_memories"], 1)
                self.assertEqual(payload["memories"][0]["source_period"], source_period)
                self.assertEqual(payload["memories"][0]["content"], rows["private-row"]["content"])
                self.assertEqual(memory_compression._compression_budget(periods, rows),
                                 {"max_output_count": 1, "max_content_chars": len(rows["private-row"]["content"])})

    def test_short_refs_are_unique_across_periods_and_reset_for_each_call(self):
        import memory_compression

        rows = {mem_id: {'content': '保留的经历', 'created_at': local_ts(day + ' 10:00')}
                for mem_id, day in [('a', '2026-07-07'), ('b', '2026-07-07'), ('c', '2026-07-08')]}
        periods = [{'label': day, 'period_start_ts': local_ts(day + ' 05:00'),
                    'period_end_ts': local_ts(end + ' 05:00'), 'memory_ids': ids}
                   for day, end, ids in [('2026-07-07', '2026-07-08', ['a', 'b']),
                                         ('2026-07-08', '2026-07-09', ['c'])]]
        prompt = memory_compression._period_prompt('daily', periods, rows)
        payload = json.loads(prompt.rsplit('输入：', 1)[1])
        self.assertEqual([[m['memory_id'] for m in p['memories']] for p in payload],
                         [['M1', 'M2'], ['M3']])
        next_prompt = memory_compression._period_prompt('daily', periods[1:], rows)
        next_payload = json.loads(next_prompt.rsplit('输入：', 1)[1])
        self.assertEqual(next_payload[0]['memories'][0]['memory_id'], 'M1')


class ColdArchiveRecallSafetyTests(unittest.TestCase):
    def _check_active_queries(self, recall, surfacing):
        import inspect
        import memory_store

        # 四处各自检查，防止其他无关 SQL 的重复条件掩盖单条漏筛。
        for query in (recall, surfacing, memory_store.fetch_surfacing_unresolved, memory_store.fetch_surfacing_recent):
            with self.subTest(query=query.__name__):
                self.assertIn("COALESCE(archive_state,'active')='active'", inspect.getsource(query))

    def test_main_recall_queries_filter_cold_archive(self):
        import memory
        self._check_active_queries(memory._main_fetch_rows_builder, memory.build_surfacing_memories)

    def test_chatroom_recall_queries_filter_cold_archive(self):
        import chatroom
        self._check_active_queries(chatroom._recall_chatroom_memories, chatroom.build_surfacing_chatroom_memories)


class KeepIdsAndCapRemovalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import memory_compression

        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "keep_ids.db"
        self.connect = lambda: aiosqlite.connect(self.path)
        async with self.connect() as db:
            await db.execute(
                "CREATE TABLE memories ("
                "id TEXT PRIMARY KEY, content TEXT, type TEXT DEFAULT 'daily', "
                "source_conv TEXT DEFAULT 'c1', keywords TEXT DEFAULT '', "
                "importance REAL DEFAULT 0.5, embedding BLOB, created_at REAL, "
                "source_start_ts REAL, source_end_ts REAL, source_msg_id TEXT DEFAULT '[\"m1\"]', "
                "unresolved INTEGER DEFAULT 0, evidence_summary TEXT DEFAULT '', "
                "evidence_detail_level TEXT DEFAULT 'summary', "
                "compression_stage INTEGER DEFAULT 0, compression_batch_id TEXT DEFAULT '', "
                "source_memory_ids TEXT)"
            )
            await db.execute(
                "CREATE TABLE chatroom_memories ("
                "id TEXT PRIMARY KEY, content TEXT, room_id TEXT DEFAULT 'r1', "
                "scope TEXT DEFAULT 'connor', keywords TEXT DEFAULT '', "
                "importance REAL DEFAULT 0.5, embedding BLOB, created_at REAL, "
                "source_start_ts REAL, source_end_ts REAL, source_msg_id TEXT DEFAULT '[]', "
                "memory_kind TEXT DEFAULT 'daily', unresolved INTEGER DEFAULT 0, "
                "evidence_summary TEXT DEFAULT '', evidence_detail_level TEXT DEFAULT 'summary', "
                "compression_stage INTEGER DEFAULT 0, compression_batch_id TEXT DEFAULT '', "
                "source_memory_ids TEXT)"
            )
            await db.commit()
        with patch.object(memory_compression, "get_db", self.connect):
            await memory_compression.ensure_calendar_compression_schema()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_keep_ids_passes_through_without_reembedding_and_no_five_cap(self):
        import memory_compression
        from ws import manager

        when = local_ts("2026-07-08 11:00")
        raw_blob = b"\x01\x02\x03\x04"
        async with self.connect() as db:
            for idx in range(1, 8):
                text = "独立事件 1" if idx == 1 else f"今天一起聊了关于独立事件 {idx} 的完整过程和后续安排细节记录"
                await db.execute(
                    "INSERT INTO memories (id, content, type, keywords, importance, embedding, created_at, source_start_ts, source_end_ts, source_msg_id) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"orig-{idx}", text, "daily", f"词{idx}", 0.5, raw_blob if idx == 1 else None, when + idx, when + idx, when + idx, json.dumps([f"m-{idx}"])),
                )
            await db.commit()

        # Keep orig-1 intact via M1, keep/output 6 more distinct entries (total 7 > 5)
        model = AsyncMock(
            return_value={
                "periods": [
                    {
                        "period": "2026-07-08",
                        "keep_ids": ["M1"],
                        "memories": [
                            {"content": f"事件 {i} 摘要", "keywords": [f"词{i}"], "importance": 0.5, "source_memory_ids": [f"M{i}"]}
                            for i in range(2, 8)
                        ],
                    }
                ]
            }
        )
        embed_mock = AsyncMock(return_value=[0.1, 0.2])
        with patch.object(memory_compression, "get_db", self.connect), patch.object(
            memory_compression, "MODELS", {"cheap": {"provider": "test"}}
        ), patch.object(memory_compression, "_call_compression_model", model), patch.object(
            memory_compression, "load_worldbook", return_value={"user_name": "用户", "ai_name": "小艾"}
        ), patch.object(memory_compression, "_embedding_for_content", embed_mock), patch.object(
            manager, "broadcast", AsyncMock()
        ):
            result = await memory_compression.run_calendar_compression(
                "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["output_count"], 7)
        # Only the 6 newly written outputs should call _embedding_for_content; orig-1 keeps its BLOB!
        self.assertEqual(embed_mock.await_count, 6)
        async with self.connect() as db:
            kept = await (
                await db.execute(
                    "SELECT content, compression_stage, period_kind, source_memory_ids, embedding, archive_state "
                    "FROM memories WHERE content='独立事件 1' AND archive_state='active'"
                )
            ).fetchall()
            cold_orig = await (
                await db.execute("SELECT archive_state FROM memories WHERE id='orig-1'")
            ).fetchone()
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0][1], 1)
        self.assertEqual(kept[0][2], "day")
        self.assertEqual(json.loads(kept[0][3]), ["orig-1"])
        self.assertEqual(kept[0][4], raw_blob)
        self.assertEqual(cold_orig[0], "cold")


class LedgerRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import memory_compression

        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ledger_reg.db"
        self.connect = lambda: aiosqlite.connect(self.path)
        async with self.connect() as db:
            await db.execute(
                "CREATE TABLE memories ("
                "id TEXT PRIMARY KEY, content TEXT, type TEXT DEFAULT 'daily', "
                "source_conv TEXT DEFAULT 'c1', keywords TEXT DEFAULT '', "
                "importance REAL DEFAULT 0.5, embedding BLOB, created_at REAL, "
                "source_start_ts REAL, source_end_ts REAL, source_msg_id TEXT DEFAULT '[\"m1\"]', "
                "unresolved INTEGER DEFAULT 0, evidence_summary TEXT DEFAULT '', "
                "evidence_detail_level TEXT DEFAULT 'summary', "
                "compression_stage INTEGER DEFAULT 0, compression_batch_id TEXT DEFAULT '', "
                "source_memory_ids TEXT)"
            )
            await db.execute(
                "CREATE TABLE chatroom_memories ("
                "id TEXT PRIMARY KEY, room_id TEXT DEFAULT 'r1', "
                "scope TEXT DEFAULT 'connor', content TEXT DEFAULT '', keywords TEXT DEFAULT '', "
                "importance REAL DEFAULT 0.5, embedding BLOB, created_at REAL, "
                "source_start_ts REAL, source_end_ts REAL, source_msg_id TEXT DEFAULT '[]', "
                "memory_kind TEXT DEFAULT 'daily', unresolved INTEGER DEFAULT 0, "
                "evidence_summary TEXT DEFAULT '', evidence_detail_level TEXT DEFAULT 'summary', "
                "compression_stage INTEGER DEFAULT 0, compression_batch_id TEXT DEFAULT '', "
                "source_memory_ids TEXT)"
            )
            await db.commit()
        with patch.object(memory_compression, "get_db", self.connect):
            await memory_compression.ensure_calendar_compression_schema()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_chatroom_monthly_compression_isolates_group_scope_in_both_orders(self):
        import chatroom
        import memory_compression
        from ws import manager

        when = local_ts("2026-02-10 10:00")
        p_start, p_end = memory_compression._month_bounds(when)[1], memory_compression._month_bounds(when)[2]
        w_start, w_end = memory_compression._week_bounds(when)[1], memory_compression._week_bounds(when)[2]
        now_ts = local_ts("2026-08-01 05:00")
        for order_tag, connor_id, group_id in (
            ("connor-first", "00_connor_wk", "zz_group_wk"),
            ("group-first", "zz_connor_wk", "00_group_wk"),
        ):
            async with self.connect() as db:
                await db.execute("DELETE FROM chatroom_memories")
                await db.execute(
                    "INSERT INTO chatroom_memories (id,room_id,scope,content,created_at,source_start_ts,source_end_ts,"
                    "memory_kind,compression_stage,archive_state,period_kind,period_start_ts,period_end_ts) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (connor_id, "room-connor", "connor", "Lumi 专属本周散步记录", when, when, when, "daily", 2, "active", "week", w_start, w_end),
                )
                await db.execute(
                    "INSERT INTO chatroom_memories (id,room_id,scope,content,created_at,source_start_ts,source_end_ts,"
                    "memory_kind,compression_stage,archive_state,period_kind,period_start_ts,period_end_ts) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (group_id, "room-group", "group", "旧群聊禁入数据不应该进Lumi", when + 60, when + 60, when + 60, "daily", 2, "active", "week", w_start, w_end),
                )
                await db.commit()

            prompts = []

            async def fake_model(model_key, prompt):
                prompts.append(prompt)
                return {"periods": [{"period": "2026-02", "keep_ids": ["M1"], "memories": []}]}

            with self.subTest(order=order_tag), patch.object(
                memory_compression, "get_db", self.connect
            ), patch.object(memory_compression, "MODELS", {"cheap": {"provider": "test"}}), patch.object(
                memory_compression, "_call_compression_model", fake_model
            ), patch.object(
                memory_compression, "_embedding_for_content", AsyncMock(return_value=None)
            ), patch.object(
                memory_compression, "load_worldbook", return_value={"user_name": "小雨"}
            ), patch.object(
                chatroom, "load_chatroom_config", return_value={"connor_name": "Lumi"}
            ), patch.object(
                chatroom, "_read_connor_persona", return_value=""
            ), patch.object(
                manager, "broadcast", AsyncMock()
            ):
                result = await memory_compression.run_calendar_compression("chatroom", "monthly", "cheap", now_ts=now_ts)
            self.assertTrue(result["ok"])
            self.assertEqual(len(prompts), 1)
            self.assertIn("Lumi 专属本周散步记录", prompts[0])
            self.assertNotIn("旧群聊禁入数据不应该进Lumi", prompts[0])
            async with self.connect() as db:
                rows = await (
                    await db.execute(
                        "SELECT id, scope, room_id, archive_state, period_kind, content FROM chatroom_memories"
                    )
                ).fetchall()
            by_row = {r[0]: r for r in rows}
            # Group row must stay untouched in group scope and active.
            self.assertEqual((by_row[group_id][1], by_row[group_id][2], by_row[group_id][3]), ("group", "room-group", "active"))
            # Created monthly card must stay in connor scope and keep room-connor.
            active_connor_months = [r for r in rows if r[1] == "connor" and r[3] == "active" and r[4] == "month"]
            self.assertEqual(len(active_connor_months), 1)
            self.assertEqual(active_connor_months[0][2], "room-connor")

        # Also ensure two connor inputs in different rooms preserve per-source room_id instead of batch[0].
        async with self.connect() as db:
            await db.execute("DELETE FROM chatroom_memories")
            await db.execute(
                "INSERT INTO chatroom_memories (id,room_id,scope,content,created_at,source_start_ts,source_end_ts,"
                "memory_kind,compression_stage,archive_state,period_kind,period_start_ts,period_end_ts) "
                "VALUES ('c-room-a','room-a','connor','房A长线回忆需要保留下来的一段较完整记录描述内容',?,?,?, 'daily',2,'active','week',?,?)",
                (when, when, when, w_start, w_end),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id,room_id,scope,content,created_at,source_start_ts,source_end_ts,"
                "memory_kind,compression_stage,archive_state,period_kind,period_start_ts,period_end_ts) "
                "VALUES ('c-room-b','room-b','connor','房B独立长线',?,?,?, 'daily',2,'active','week',?,?)",
                (when + 10, when + 10, when + 10, w_start, w_end),
            )
            await db.commit()
        with patch.object(memory_compression, "get_db", self.connect), patch.object(
            memory_compression, "MODELS", {"cheap": {"provider": "test"}}
        ), patch.object(
            memory_compression,
            "_call_compression_model",
            AsyncMock(return_value={"periods": [{"period": "2026-02", "keep_ids": ["M2"], "memories": []}]}),
        ), patch.object(
            memory_compression, "_embedding_for_content", AsyncMock(return_value=None)
        ), patch.object(
            memory_compression, "load_worldbook", return_value={"user_name": "小雨"}
        ), patch.object(
            chatroom, "load_chatroom_config", return_value={"connor_name": "Lumi"}
        ), patch.object(
            chatroom, "_read_connor_persona", return_value=""
        ), patch.object(
            manager, "broadcast", AsyncMock()
        ):
            res2 = await memory_compression.run_calendar_compression("chatroom", "monthly", "cheap", now_ts=now_ts)
        self.assertTrue(res2["ok"])
        async with self.connect() as db:
            kept_row = await (
                await db.execute(
                    "SELECT room_id, scope FROM chatroom_memories WHERE archive_state='active' AND period_kind='month'"
                )
            ).fetchone()
        self.assertEqual(tuple(kept_row), ("room-b", "connor"))

    async def test_concurrent_cold_archive_or_edit_during_model_call_aborts_writeback(self):
        import memory_compression
        from ws import manager

        when = local_ts("2026-02-10 10:00")
        w_start, w_end = memory_compression._week_bounds(when)[1], memory_compression._week_bounds(when)[2]
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO memories (id,content,type,created_at,source_start_ts,source_end_ts,"
                "compression_stage,archive_state,period_kind,period_start_ts,period_end_ts) "
                "VALUES ('wk-1','待整理周卡原文内容比较完整长一些','daily',?,?,?,2,'active','week',?,?)",
                (when, when, when, w_start, w_end),
            )
            await db.commit()

        async def cold_while_running(model_key, prompt):
            async with self.connect() as db:
                await db.execute("UPDATE memories SET archive_state='cold', embedding=NULL WHERE id='wk-1'")
                await db.commit()
            return {"periods": [{"period": "2026-02", "keep_ids": ["M1"], "memories": []}]}

        with patch.object(memory_compression, "get_db", self.connect), patch.object(
            memory_compression, "MODELS", {"cheap": {"provider": "test"}}
        ), patch.object(memory_compression, "_call_compression_model", cold_while_running), patch.object(
            memory_compression, "load_worldbook", return_value={"user_name": "小雨", "ai_name": "岚"}
        ), patch.object(manager, "broadcast", AsyncMock()):
            res = await memory_compression.run_calendar_compression(
                "main", "monthly", "cheap", now_ts=local_ts("2026-08-01 05:00")
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "inputs_changed")
        async with self.connect() as db:
            active_cnt = (await (await db.execute("SELECT COUNT(*) FROM memories WHERE COALESCE(archive_state,'active')='active'")).fetchone())[0]
            batch_cnt = (await (await db.execute("SELECT COUNT(*) FROM memory_compression_batches")).fetchone())[0]
        self.assertEqual((active_cnt, batch_cnt), (0, 0))

        # Concurrent date edit (changing source_start_ts/source_end_ts from Feb to Mar) must also abort writeback.
        mar_ts = local_ts("2026-03-10 10:00")
        async with self.connect() as db:
            await db.execute("DELETE FROM memories")
            await db.execute(
                "INSERT INTO memories (id,content,type,created_at,source_start_ts,source_end_ts,"
                "compression_stage,archive_state,period_kind,period_start_ts,period_end_ts) "
                "VALUES ('day-date','改日期原卡', 'daily',?,?,?, 1,'active','day',?,?)",
                (when, when, when, w_start, w_end),
            )
            await db.commit()

        async def date_edit_while_running(model_key, prompt):
            async with self.connect() as db:
                await db.execute(
                    "UPDATE memories SET source_start_ts=?, source_end_ts=? WHERE id='day-date'",
                    (mar_ts, mar_ts),
                )
                await db.commit()
            return {"periods": [{"period": "2026-02-09 ~ 2026-02-15", "keep_ids": ["M1"], "memories": []}]}

        with patch.object(memory_compression, "get_db", self.connect), patch.object(
            memory_compression, "MODELS", {"cheap": {"provider": "test"}}
        ), patch.object(memory_compression, "_call_compression_model", date_edit_while_running), patch.object(
            memory_compression, "load_worldbook", return_value={"user_name": "小雨", "ai_name": "岚"}
        ), patch.object(manager, "broadcast", AsyncMock()):
            res_date = await memory_compression.run_calendar_compression(
                "main", "weekly", "cheap", now_ts=local_ts("2026-08-01 05:00")
            )
        self.assertFalse(res_date["ok"])
        self.assertEqual(res_date["reason"], "inputs_changed")
        async with self.connect() as db:
            kept_row = await (await db.execute("SELECT archive_state, source_start_ts FROM memories WHERE id='day-date'")).fetchone()
            batch_cnt = (await (await db.execute("SELECT COUNT(*) FROM memory_compression_batches")).fetchone())[0]
        self.assertEqual((tuple(kept_row), batch_cnt), (("active", mar_ts), 0))

    async def test_daily_incomplete_coverage_rejects_without_cold_archiving(self):
        import memory_compression
        from ws import manager

        when = local_ts("2026-07-08 10:00")
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO memories (id,content,created_at,source_start_ts,source_end_ts) VALUES ('d1','独立件事一要完整记住它',?,?,?)",
                (when, when, when),
            )
            await db.execute(
                "INSERT INTO memories (id,content,created_at,source_start_ts,source_end_ts) VALUES ('d2','独立件事二不能悄悄丢掉',?,?,?)",
                (when + 10, when + 10, when + 10),
            )
            await db.commit()

        for payload in (
            {"periods": [{"period": "2026-07-08", "keep_ids": ["M1"], "memories": []}]},
            # Only citing M2 inside durable_facts cannot excuse omitting M2's daily event.
            {
                "periods": [{"period": "2026-07-08", "keep_ids": ["M1"], "memories": []}],
                "durable_facts": [{"content": "爱喝乌龙茶", "keywords": ["茶"], "importance": 0.85, "source_memory_ids": ["M2"]}],
            },
        ):
            with patch.object(memory_compression, "get_db", self.connect), patch.object(
                memory_compression, "MODELS", {"cheap": {"provider": "test"}}
            ), patch.object(
                memory_compression, "_call_compression_model", AsyncMock(return_value=payload)
            ), patch.object(
                memory_compression, "load_worldbook", return_value={"user_name": "小雨", "ai_name": "岚"}
            ), patch.object(manager, "broadcast", AsyncMock()):
                res = await memory_compression.run_calendar_compression(
                    "main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")
                )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "incomplete_daily_coverage")
            async with self.connect() as db:
                rows = await (await db.execute("SELECT id, archive_state FROM memories ORDER BY id")).fetchall()
            self.assertEqual([tuple(r) for r in rows], [("d1", "active"), ("d2", "active")])
        self.assertEqual(res["reason"], "incomplete_daily_coverage")
        async with self.connect() as db:
            rows = await (await db.execute("SELECT id, archive_state FROM memories ORDER BY id")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("d1", "active"), ("d2", "active")])

    async def test_keep_ids_preserves_unresolved_and_evidence_in_both_stores(self):
        import chatroom
        import memory_compression
        from ws import manager

        when = local_ts("2026-07-08 10:00")
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO memories (id,content,created_at,source_start_ts,source_end_ts,unresolved,evidence_summary,evidence_detail_level) "
                "VALUES ('m-keep','未解线索A',?,?,?,1,'TODO_EVIDENCE','raw')",
                (when, when, when),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id,room_id,scope,content,created_at,source_start_ts,source_end_ts,memory_kind,unresolved,evidence_summary,evidence_detail_level) "
                "VALUES ('c-keep','r1','connor','Lumi未解线索B',?,?,?,'daily',1,'TODO_C_EVIDENCE','raw')",
                (when, when, when),
            )
            await db.commit()

        model = AsyncMock(return_value={"periods": [{"period": "2026-07-08", "keep_ids": ["M1"], "memories": []}]})
        with patch.object(memory_compression, "get_db", self.connect), patch.object(
            memory_compression, "MODELS", {"cheap": {"provider": "test"}}
        ), patch.object(memory_compression, "_call_compression_model", model), patch.object(
            memory_compression, "load_worldbook", return_value={"user_name": "小雨", "ai_name": "岚"}
        ), patch.object(
            chatroom, "load_chatroom_config", return_value={"connor_name": "Lumi"}
        ), patch.object(chatroom, "_read_connor_persona", return_value=""), patch.object(
            manager, "broadcast", AsyncMock()
        ):
            self.assertTrue((await memory_compression.run_calendar_compression("main", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")))["ok"])
            self.assertTrue((await memory_compression.run_calendar_compression("chatroom", "daily", "cheap", now_ts=local_ts("2026-07-16 05:00")))["ok"])

        async with self.connect() as db:
            main_kept = await (await db.execute("SELECT unresolved, evidence_summary, evidence_detail_level FROM memories WHERE archive_state='active'")).fetchone()
            cr_kept = await (await db.execute("SELECT unresolved, evidence_summary, evidence_detail_level FROM chatroom_memories WHERE archive_state='active'")).fetchone()
        self.assertEqual(tuple(main_kept), (1, "TODO_EVIDENCE", "raw"))
        self.assertEqual(tuple(cr_kept), (1, "TODO_C_EVIDENCE", "raw"))

    async def test_monthly_preview_blocks_cross_month_sunday_and_preserves_end_only_timespan(self):
        import memory_compression
        from ws import manager

        when_feb = local_ts("2026-02-09 10:00")
        w_start, w_end = memory_compression._week_bounds(when_feb)[1], memory_compression._week_bounds(when_feb)[2]
        # Sunday March 1 belongs to week 2026-02-23 ~ 2026-03-01, which starts in February!
        sun_mar1 = local_ts("2026-03-01 10:00")
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO memories (id,content,created_at,source_start_ts,source_end_ts,compression_stage,archive_state,period_kind,period_start_ts,period_end_ts) "
                "VALUES ('feb-wk','二月周卡完整记录正文内容需要留着',?,?,?,2,'active','week',?,?)",
                (when_feb + 4 * 86400, None, when_feb, w_start, w_end),
            )
            await db.execute(
                "INSERT INTO memories (id,content,created_at,source_start_ts,source_end_ts,compression_stage,archive_state,period_kind) "
                "VALUES ('mar1-sun','三月一日周日日卡',?,?,?,1,'active','day')",
                (sun_mar1, sun_mar1, sun_mar1),
            )
            await db.commit()

        now_ts = local_ts("2026-08-01 05:00")
        with patch.object(memory_compression, "get_db", self.connect):
            blocked = await memory_compression.compression_preview("main", "monthly", now_ts=now_ts)
        self.assertEqual((blocked["can_run"], blocked["period_count"]), (False, 0))

        # Remove Sunday blocker; verify source_end_ts-only input never creates source_start_ts > source_end_ts.
        async with self.connect() as db:
            await db.execute("UPDATE memories SET archive_state='cold' WHERE id='mar1-sun'")
            await db.commit()
        with patch.object(memory_compression, "get_db", self.connect), patch.object(
            memory_compression, "MODELS", {"cheap": {"provider": "test"}}
        ), patch.object(
            memory_compression,
            "_call_compression_model",
            AsyncMock(return_value={"periods": [{"period": "2026-02", "memories": [{"content": "二月月卡摘要", "source_memory_ids": ["M1"]}]}]}),
        ), patch.object(
            memory_compression, "_embedding_for_content", AsyncMock(return_value=None)
        ), patch.object(
            memory_compression, "load_worldbook", return_value={"user_name": "小雨", "ai_name": "岚"}
        ), patch.object(manager, "broadcast", AsyncMock()):
            res = await memory_compression.run_calendar_compression("main", "monthly", "cheap", now_ts=now_ts)
        self.assertTrue(res["ok"])
        async with self.connect() as db:
            mo = await (await db.execute("SELECT source_start_ts, source_end_ts FROM memories WHERE archive_state='active' AND period_kind='month'")).fetchone()
        self.assertIsNotNone(mo[0])
        self.assertLessEqual(mo[0], mo[1])
        self.assertEqual((mo[0], mo[1]), (when_feb, when_feb))


if __name__ == "__main__":
    unittest.main()
