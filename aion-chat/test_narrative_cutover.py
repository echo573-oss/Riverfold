"""切换脚本的守门：旧任务或现役服务可能还在写时拒绝切换；核对不通过整体回滚；补写没完成不导出迁入包。

全部使用隔离临时目录与合成数据，不碰真实 chat.db、memory-sky/data 或计划任务。
"""

import json
import os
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
                patch.object(cutover, "old_task_state", return_value="已禁用"), \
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


class CutoverHistoryTests(CutoverCase):
    async def test_unfinished_history_is_not_exported(self):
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


if __name__ == "__main__":
    unittest.main()
