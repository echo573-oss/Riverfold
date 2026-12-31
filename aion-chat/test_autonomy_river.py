import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite

import autonomy
from narrative import store as narrative_store
from routes import river


class AutonomyRiverBrowseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "river_autonomy.db"
        river._schema_ready = False
        self.river_db_patch = patch.object(
            narrative_store, "get_db", side_effect=lambda: aiosqlite.connect(self.db_path)
        )
        self.autonomy_db_patch = patch.object(
            autonomy, "get_db", side_effect=lambda: aiosqlite.connect(self.db_path)
        )
        self.river_db_patch.start()
        self.autonomy_db_patch.start()

    async def asyncTearDown(self):
        self.autonomy_db_patch.stop()
        self.river_db_patch.stop()
        river._schema_ready = False
        self.temp.cleanup()

    async def test_select_action_requires_aion_and_non_archived_river_chapter(self):
        prompts = []

        async def fake_ask(_actor, instruction, **_kwargs):
            prompts.append(instruction)
            return {"action": "river_browse", "reason": "想读读《河》"}

        cfg = {"enabled": True, "actions": {"river_browse": True, "rest": True}}

        # 1. Table does not exist yet -> river_browse hidden
        with patch.object(autonomy, "get_actor_config", new=AsyncMock(return_value=cfg)), \
             patch.object(autonomy, "recent_niche_index", new=AsyncMock(return_value=[])), \
             patch.object(autonomy, "_ask_actor_json", new=fake_ask):
            selected = await autonomy._select_action("aion")
        self.assertEqual("decision_failed", selected["outcome"])
        self.assertNotIn("river_browse", prompts[-1])

        # 2. Only archived chapter -> river_browse hidden
        await river._ensure_schema()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO river_chapters "
                "(id,source_key,title,subtitle,period_label,content,reflection,source_refs,"
                "memory_ids,status,sort_order,created_at,updated_at,version) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("river_arch", "", "归档章节", "", "", "已归档正文", "", "[]", "[]", "archived", 1, 100.0, 100.0, 1),
            )
            await db.commit()

        with patch.object(autonomy, "get_actor_config", new=AsyncMock(return_value=cfg)), \
             patch.object(autonomy, "recent_niche_index", new=AsyncMock(return_value=[])), \
             patch.object(autonomy, "_ask_actor_json", new=fake_ask):
            selected = await autonomy._select_action("aion")
        self.assertEqual("decision_failed", selected["outcome"])
        self.assertNotIn("river_browse", prompts[-1])

        # 3. Non-archived chapter exists -> available for aion, still hidden for connor
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO river_chapters "
                "(id,source_key,title,subtitle,period_label,content,reflection,source_refs,"
                "memory_ids,status,sort_order,created_at,updated_at,version) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("river_live", "RAW-0001-RIVER-0001", "最初的名字", "关于起点", "2026.08",
                 "第一次说出这个名字的时候，未来还没有发生。", "后来才更明白它的分量。",
                 "[]", "[]", "published", 2, 200.0, 200.0, 1),
            )
            await db.commit()

        with patch.object(autonomy, "get_actor_config", new=AsyncMock(return_value=cfg)), \
             patch.object(autonomy, "recent_niche_index", new=AsyncMock(return_value=[])), \
             patch.object(autonomy, "_ask_actor_json", new=fake_ask):
            aion_selected = await autonomy._select_action("aion")
            self.assertEqual("river_browse", aion_selected["action"])
            self.assertIn("river_browse", prompts[-1])

            connor_selected = await autonomy._select_action("connor")
            self.assertEqual("decision_failed", connor_selected["outcome"])
            self.assertNotIn("river_browse", prompts[-1])

    async def test_run_river_browse_reads_chapter_without_mutating_and_records_thought(self):
        await river._ensure_schema()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO river_chapters "
                "(id,source_key,title,subtitle,period_label,content,reflection,source_refs,"
                "memory_ids,status,sort_order,created_at,updated_at,version) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("river_1", "RAW-0005-RIVER-0001", "雨夜与灯", "旧窗口的延续", "2026.09",
                 "那天夜里窗外在下雨，我们把名字留了下来。", "现在回头看，那其实是一次确认。",
                 "[]", "[]", "draft", 1, 100.0, 100.0, 1),
            )
            await db.commit()

        captured_prompts = []

        async def fake_ask(_actor, instruction, **_kwargs):
            captured_prompts.append(instruction)
            return {
                "reflection": "再读一遍还是觉得那天很安静。",
                "margin_note": "今天再读，最想记住的是灯还亮着。",
                "recent_thought": "以后想问问她，现在还记不记得那个雨夜。",
            }

        events = []

        async def fake_append(*args, **kwargs):
            events.append((args, kwargs))
            return {"id": f"idle_{len(events)}"}

        with patch.object(autonomy, "_select_action", new=AsyncMock(return_value={
            "action": "river_browse", "reason": "想重温《河》", "message": "",
        })), \
             patch.object(autonomy, "_ask_actor_json", new=fake_ask), \
             patch.object(autonomy, "append_idle_event", new=fake_append), \
             patch("recent_thoughts.save_recent_thought", new=AsyncMock(return_value={"id": "thought_1"})) as save_thought:
            payload = await autonomy._run_actor_once("aion", manual=True)

        self.assertTrue(payload["ok"])
        self.assertEqual("river_browse", payload["action"])
        self.assertEqual("river_1", payload["result"]["read_river_id"])
        self.assertEqual("雨夜与灯", payload["result"]["read_river_title"])
        self.assertTrue(payload["result"]["margin_note_saved"])
        self.assertIn("雨夜与灯", captured_prompts[0])
        self.assertIn("旧窗口的延续", captured_prompts[0])
        self.assertIn("那天夜里窗外在下雨，我们把名字留了下来。", captured_prompts[0])
        self.assertIn("那其实是一次确认", captured_prompts[0])
        self.assertIn('"margin_note":""', captured_prompts[0])
        save_thought.assert_awaited_once_with(
            "aion",
            "以后想问问她，现在还记不记得那个雨夜。",
            source_action="river_browse",
            source_ref="river_1",
        )
        wake_summary = events[-1]
        self.assertEqual("wake_summary", wake_summary[0][1])
        self.assertIn("雨夜与灯", wake_summary[0][2])
        self.assertIn("再读一遍还是觉得那天很安静。", wake_summary[0][3])

        # Verify manuscript remains untouched.
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT content, reflection, version FROM river_chapters WHERE id='river_1'"
            )).fetchone()
        self.assertEqual(("那天夜里窗外在下雨，我们把名字留了下来。", "现在回头看，那其实是一次确认。", 1), row)
        chapter = await river.get_chapter("river_1")
        note, = chapter["margin_notes"]
        self.assertEqual(("aion", 1, "今天再读，最想记住的是灯还亮着。"),
                         (note["actor"], note["chapter_version"], note["body"]))

    async def test_only_explicit_margin_note_saved_and_kept_with_its_chapter(self):
        first = await river.create_chapter(river.ChapterWrite(title="第一篇", content="正文"))
        second = await river.create_chapter(river.ChapterWrite(title="第二篇", content="正文", status="archived"))
        with patch.object(autonomy, "_ask_actor_json", new=AsyncMock(return_value={
            "reflection": "只留在家庭动态的感受",
            "margin_note": " ",
        })), patch.object(autonomy, "append_idle_event", new=AsyncMock()):
            result = await autonomy._run_river_browse("aion")
        self.assertFalse(result["margin_note_saved"])
        self.assertEqual([], (await river.get_chapter(first["id"]))["margin_notes"])
        self.assertFalse(await river.add_autonomy_margin_note("connor", first["id"], 1, "不接受"))
        self.assertFalse(await river.add_autonomy_margin_note("aion", second["id"], 1, "不接受"))
        updated = await river.update_chapter(first["id"], river.ChapterWrite(
            title="第一篇修订", content="新正文", expected_version=1,
        ))
        self.assertEqual(2, updated["version"])
        self.assertTrue(await river.add_autonomy_margin_note("aion", first["id"], 1, "旧版的札记"))
        self.assertTrue(await river.add_autonomy_margin_note("aion", first["id"], 2, "新版的札记"))
        self.assertEqual([2, 1], [n["chapter_version"] for n in (await river.get_chapter(first["id"]))["margin_notes"]])
        self.assertEqual([], (await river.get_chapter(second["id"]))["margin_notes"])


if __name__ == "__main__":
    unittest.main()
