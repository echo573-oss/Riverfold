"""切换脚本的守门：旧任务或现役服务可能还在写（含状态查不清）时拒绝切换；核对不通过整体回滚；
补写没完成或原文读失败不导出迁入包；迁入后开启失败报告“已迁入、未启用”并可只重试开启。

全部使用隔离临时目录与合成数据，不碰真实 chat.db、memory-sky/data 或计划任务。
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import config
import database
import residents
from narrative import runtime
from narrative.runtime import Runtime

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import narrative_cutover as cutover  # noqa: E402
from test_narrative_nebula import legacy_sky_dir  # noqa: E402


class CutoverCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self._old = (database.DB_PATH, config.DB_PATH)
        database.DB_PATH = config.DB_PATH = self.data / "chat.db"
        self.enterContext(patch.object(config, "DATA_DIR", self.data))
        self.enterContext(patch.dict(os.environ))  # 脚本会把数据目录写进环境变量，测试后还原
        self.enterContext(patch.object(config, "SETTINGS_PATH", self.data / "settings.json"))
        self.enterContext(patch.dict(config.SETTINGS))  # 开启续写会写设置，测试后还原
        await database.init_db()
        self.sky = legacy_sky_dir(self.root)

    async def asyncTearDown(self):
        database.DB_PATH, config.DB_PATH = self._old
        self._tmpdir.cleanup()

    async def tables(self):
        async with database.get_db() as db:
            return {r[0] for r in await (await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'nebula_%'")).fetchall()}


class CutoverGuardTests(CutoverCase):
    def test_apply_refuses_while_old_task_or_live_service_could_write(self):
        with patch.object(cutover, "REPO", self.root), \
                patch.object(cutover, "old_task_state", return_value="就绪"):
            self.assertEqual(3, cutover.main(["--apply", "--data-dir", str(self.data), "--sky-dir", str(self.sky)]))
        with patch.object(cutover, "REPO", self.root), \
                patch.object(cutover, "old_task_state", return_value="disabled"), \
                patch.object(cutover, "service_listening", return_value=True):
            self.assertEqual(3, cutover.main(["--apply", "--data-dir", str(self.data), "--sky-dir", str(self.sky)]))
        self.assertFalse((self.root / "backups").exists())

    async def test_failed_check_rolls_back_everything(self):
        async def wrong_sky(work, db=None):
            return {"nodes": [], "links": [], "softlinks": [], "families": []}

        with patch("narrative.sky.sky_data", new=wrong_sky):
            report = await cutover.run_rehearsal(self.data, self.sky)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["nebula_nodes_same"])
        self.assertEqual(set(), await self.tables())

    async def test_passing_check_commits(self):
        report = await cutover.run_rehearsal(self.data, self.sky)
        self.assertTrue(report["ok"], report["checks"])
        self.assertIn("nebula_chapters", await self.tables())

    def test_task_query_failure_is_not_taken_as_missing(self):
        def answer(code, out="", err=""):
            return lambda *a, **k: subprocess.CompletedProcess(a, code, out, err)

        def oserror(*a, **k):
            raise OSError("找不到 powershell")

        cases = [(answer(0, "missing\n"), "missing"), (answer(0, "False|1\n"), "disabled"),
                 (answer(0, "False|4\n"), "running"), (answer(0, "True|4\n"), "running"),
                 (answer(0, "True|3\n"), "ready"), (answer(0, "\n"), "unknown"),
                 (answer(1, "", "拒绝访问。 (Exception from HRESULT: 0x80070005)\n"), "unknown"), (oserror, "unknown")]
        for run, expected in cases:
            with patch.object(cutover.subprocess, "run", new=run):
                self.assertEqual(expected, cutover.old_task_state().split(":", 1)[0])
        # 查询被拒绝：在备份之前就停下
        with patch.object(cutover, "REPO", self.root), patch.object(cutover, "service_listening", return_value=False), \
                patch.object(cutover.subprocess, "run", new=answer(1, "", "拒绝访问。\n")):
            self.assertEqual(3, cutover.main(["--apply", "--data-dir", str(self.data), "--sky-dir", str(self.sky)]))
        self.assertFalse((self.root / "backups").exists())

    def test_enable_failure_keeps_migration_and_enable_only_retries(self):
        import asyncio
        import capabilities
        from narrative.works import NEBULA

        args = ["--data-dir", str(self.data), "--sky-dir", str(self.sky)]
        with patch.object(cutover, "REPO", self.root), patch.object(cutover, "old_task_state", return_value="missing"), \
                patch.object(cutover, "service_listening", return_value=False):
            with patch.object(capabilities, "set_capability_enabled", side_effect=OSError("设置文件被占用")):
                self.assertEqual(4, cutover.main(["--apply", "--enable", *args]))
            report = json.loads(next((self.root / "backups").glob("narrative-cutover-*/report.json")).read_text("utf-8"))
            self.assertTrue(report["migrated"])
            self.assertFalse(report["enabled"])
            self.assertIn("已迁入、未启用", report["message"])
            self.assertIn("--enable-only", report["message"])
            self.assertIn("nebula_chapters", asyncio.run(self.tables()))
            self.assertFalse(capabilities.is_capability_enabled(NEBULA.capability))
            self.assertEqual(0, cutover.main(["--enable-only", *args]))
        self.assertTrue(capabilities.is_capability_enabled(NEBULA.capability))
        self.assertEqual(1, len(list((self.root / "backups").iterdir())), "只重试开启不应再备份或迁入")

    def test_enable_only_refuses_before_migration(self):
        with patch.object(cutover, "old_task_state", return_value="missing"), \
                patch.object(cutover, "service_listening", return_value=False):
            self.assertEqual(1, cutover.main(["--enable-only", "--data-dir", str(self.data), "--sky-dir", str(self.sky)]))


class CutoverHistoryTests(CutoverCase):
    async def seed_history(self):
        start_day = "2026-11-15"
        (self.sky / "source_room.json").write_text(json.dumps({"room_id": "dm_main"}), encoding="utf-8")
        (self.sky / "runs.log").write_text(json.dumps({"time": "2026-11-16T10:00:00+08:00", "decision": "skipped",
                                                       "range": f"{start_day}~2026-11-16"}), encoding="utf-8")
        start = time.mktime(time.strptime(start_day, "%Y-%m-%d"))
        async with database.get_db() as db:
            await db.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,?,?)",
                             ("dm_main", "dm_main", "connor_1v1", 1.0, 1.0))
            for i in range(4):
                await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                                 (f"h{i}", "dm_main", "user" if i % 2 == 0 else residents.COMPANION,
                                  f"旧日第{i}句", start - 5000 + i * 60))
            await db.commit()

    async def test_unfinished_history_is_not_exported(self):
        await self.seed_history()

        async def broken(prompt):
            raise RuntimeError("线路挂了")

        async def fake_runtime():
            return Runtime("Lumi", "知", "", "test-line", broken)

        work = self.root / "rehearsal"
        work.mkdir()
        with patch.object(runtime, "nebula_runtime", new=fake_runtime):
            report = await cutover.run_history(work, self.data, self.sky)
        self.assertFalse(report["ok"])
        self.assertEqual("history", report["stage"])
        self.assertEqual(4, report["scope"]["messages"])
        self.assertFalse(report["history"]["complete"])
        self.assertFalse((work / "history-bundle.json").exists())
        self.assertTrue((work / "before-history.json").exists())

    async def test_source_read_failure_is_not_taken_as_finished(self):
        """补写途中原文读不出来：不能当成“没有待办、已补完”，进度不动、不导包、不调用模型。"""
        from narrative import digest, sources
        from narrative.works import NEBULA

        await self.seed_history()
        calls = []

        async def never(prompt):
            calls.append(prompt)
            raise AssertionError("读不到原文时不该调用模型")

        async def fake_runtime():
            return Runtime("Lumi", "知", "", "test-line", never)

        real_rows = sources._dict_rows
        reads = []

        async def fails_after_scope(db, sql, args):
            reads.append(sql)
            if len(reads) > 1:  # 第一次是补写范围统计，之后的读取全部失败
                raise sqlite3.OperationalError("database disk image is malformed")
            return await real_rows(db, sql, args)

        work = self.root / "rehearsal"
        work.mkdir()
        with patch.object(runtime, "nebula_runtime", new=fake_runtime), \
                patch.object(sources, "_dict_rows", new=fails_after_scope):
            report = await cutover.run_history(work, self.data, self.sky)
        self.assertEqual(4, report["scope"]["messages"])
        self.assertFalse(report["ok"])
        self.assertEqual("history", report["stage"])
        self.assertTrue(report["history"]["failed"])
        self.assertFalse(report["history"]["complete"])
        self.assertIsNone(report["history"]["pending_left"])
        self.assertEqual([], calls)
        self.assertFalse((work / "history-bundle.json").exists())
        async with database.get_db() as db:
            self.assertEqual((0.0, set()), await digest.load_cursor(db, NEBULA, digest.HISTORY))


if __name__ == "__main__":
    unittest.main()
