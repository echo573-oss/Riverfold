"""合成空库底稿（同步、居民群聊/单聊夹具共用）；不用于建库、旧库迁移或启动恢复测试。"""

from pathlib import Path

import database


class SyncDbSeed:
    """首例真建库，只保留用例写入前的字节；后续每例写入独立的新库文件。"""

    def __init__(self):
        self._image: bytes | None = None

    async def prepare(self, db_path: Path) -> None:
        if self._image is not None:
            with db_path.open("xb") as target:
                target.write(self._image)
            return

        await database.init_db()
        # 只取已关闭且不依赖日志副文件的完整单文件库，不复用连接或运行态。
        assert not any(
            db_path.with_name(db_path.name + suffix).exists()
            for suffix in ("-wal", "-shm", "-journal")
        ), "建库后仍有 SQLite 日志副文件"
        self._image = db_path.read_bytes()
