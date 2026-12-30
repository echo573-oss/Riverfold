"""空库底稿（sync_test_db.SyncDbSeed）自身的契约：与真建库同构、每例独立、不串数据。

居民群聊、单聊、管家与同步回归共用这份底稿；只用临时目录里的合成库。
"""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import config
import database
from sync_test_db import SyncDbSeed


def _snapshot(path: Path) -> tuple:
    """表结构、索引触发器、库版本与每表行数（init_db 会写少量默认行）。"""
    with closing(sqlite3.connect(path)) as conn:
        objects = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        rows = {name: conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                for kind, name, *_ in objects if kind == "table"}
        check = conn.execute("PRAGMA quick_check").fetchone()[0]
    return objects, version, rows, check


class SyncDbSeedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def use(self, name: str) -> Path:
        """把库路径指到临时目录下的新子目录，并确认没有落到真实数据目录。"""
        folder = self.root / name
        folder.mkdir()
        path = folder / "chat.db"
        for module, key, value in ((config, "DATA_DIR", folder), (config, "DB_PATH", path),
                                   (database, "DB_PATH", path)):
            self.enterContext(patch.object(module, key, value))
        for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH):
            self.assertTrue(Path(p).resolve().is_relative_to(self.root), p)
        return path

    async def test_copy_matches_fresh_init_and_cases_do_not_share_writes(self):
        seed = SyncDbSeed()
        first = self.use("first")
        await seed.prepare(first)  # 首例真建库并留底
        with closing(sqlite3.connect(first)) as conn, conn:
            conn.execute("INSERT INTO conversations(id,title,model,created_at,updated_at) VALUES('x','X','m',1,1)")
        second = self.use("second")
        await seed.prepare(second)
        fresh = self.use("fresh")
        await database.init_db()

        copied = _snapshot(second)
        self.assertEqual(copied, _snapshot(fresh))
        self.assertEqual(copied[3], "ok")
        self.assertEqual(copied[2]["conversations"], 0)  # 前一例的写入没有带进底稿
        self.assertEqual(_snapshot(first)[2]["conversations"], 1)
        with self.assertRaises(FileExistsError):  # 只写新文件，不覆盖已有库
            await seed.prepare(first)
        self.assertEqual(_snapshot(first)[2]["conversations"], 1)


if __name__ == "__main__":
    unittest.main()
