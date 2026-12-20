"""库级兼容元数据：迁移完成标记与最低兼容读者版本。

PRAGMA user_version 只说明最近写过结构的代码版本，旧代码遇到更高版本仍会照常打开；
min_reader_schema 记录“还能安全读取这份数据的最低代码结构版本”，供启动闸门、
回退核对和恢复工具共同判断。本模块不依赖业务模块。
"""
from __future__ import annotations

import json
import sqlite3
import time

MIN_READER_KEY = "min_reader_schema"

_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_meta ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)"
)


async def ensure(db) -> None:
    await db.execute(_DDL)


async def read(db, key: str):
    try:
        row = await (await db.execute("SELECT value FROM schema_meta WHERE key=?", (key,))).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: schema_meta":
            raise
        return None
    return json.loads(row[0]) if row else None


async def write(db, key: str, value) -> None:
    await db.execute(
        "INSERT INTO schema_meta(key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, json.dumps(value, ensure_ascii=False, sort_keys=True), time.time()),
    )


async def min_reader(db) -> int:
    """没有标记的库（迁移前的旧库）不限制读者。"""
    value = await read(db, MIN_READER_KEY)
    return int(value) if value is not None else 0


async def raise_min_reader(db, level: int) -> None:
    """只升不降；在调用方的写事务里与触发它的新格式数据一起提交。"""
    await ensure(db)
    if await min_reader(db) < level:
        await write(db, MIN_READER_KEY, int(level))


def min_reader_sync(conn: sqlite3.Connection) -> int:
    """供回退核对与恢复工具在不启动服务的情况下只读判断。"""
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE key=?", (MIN_READER_KEY,)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: schema_meta":
            raise
        return 0
    return int(json.loads(row[0])) if row else 0
