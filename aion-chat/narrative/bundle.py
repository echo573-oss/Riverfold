"""把隔离副本里新写的书稿与关联，原样带进另一份库：不重新调用模型，也不拿副本覆盖整个数据库。

先在副本上记一份快照（各表主键与行内容摘要），补写完成后导出“快照之后新增或改动的行”；
迁入时逐行插入，改动的行只在目标库里仍是快照时的原样才更新，否则整份拒绝，由调用方回滚。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from narrative import store
from narrative.works import NarrativeWork

FORMAT = 1
_KEYED = {
    "chapters": ("id",),
    "revisions": ("chapter_id", "version"),
    "groups": ("id",),
    "group_members": ("group_id", "chapter_id"),
    "links": ("chapter_a", "chapter_b"),
    "digest_runs": ("id",),
    "margin_notes": ("id",),
}
_APPENDED = ("index_events",)


class BundleConflict(Exception):
    pass


def _tables(work: NarrativeWork) -> list[str]:
    return [name for name in _KEYED if name != "links" or work.star_view]


async def _columns(db, table: str) -> list[str]:
    return [row[1] for row in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()]


def _digest(row: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


async def _rows(db, work: NarrativeWork, name: str) -> dict[str, dict[str, Any]]:
    table = work.table(name)
    rows = await store.fetch_dicts(db, f"SELECT * FROM {table}")
    keys = _KEYED[name]
    return {json.dumps([row[k] for k in keys], ensure_ascii=False): row for row in rows}


async def snapshot(db, work: NarrativeWork) -> dict[str, Any]:
    await store.ensure_schema(db, work)
    tables = {name: {key: _digest(row) for key, row in (await _rows(db, work, name)).items()}
              for name in _tables(work)}
    appended = {}
    for name in _APPENDED:
        row = await (await db.execute(f"SELECT COALESCE(MAX(id), 0) FROM {work.table(name)}")).fetchone()
        appended[name] = int(row[0])
    return {"work": work.id, "tables": tables, "appended": appended}


async def export_changes(db, work: NarrativeWork, before: dict[str, Any], *, state_prefix: str) -> dict[str, Any]:
    """快照之后新增或改动的行，以及以 state_prefix 开头的进度状态。"""
    if before.get("work") != work.id:
        raise ValueError("快照不是这本书的")
    out: dict[str, Any] = {"format": FORMAT, "work": work.id, "inserts": {}, "updates": {}, "appended": {}, "state": {}}
    for name in _tables(work):
        old = before["tables"].get(name, {})
        inserts, updates = [], []
        for key, row in (await _rows(db, work, name)).items():
            if key not in old:
                inserts.append(row)
            elif old[key] != _digest(row):
                updates.append({"before": old[key], "row": row})
        if inserts:
            out["inserts"][name] = inserts
        if updates:
            out["updates"][name] = updates
    for name in _APPENDED:
        rows = await store.fetch_dicts(db, f"SELECT * FROM {work.table(name)} WHERE id > ? ORDER BY id",
                                       (before["appended"].get(name, 0),))
        if rows:
            out["appended"][name] = [{k: v for k, v in row.items() if k != "id"} for row in rows]
    for key, value in await (await db.execute(
        f"SELECT key, value FROM {work.table('digest_state')} WHERE key LIKE ?", (state_prefix + "%",)
    )).fetchall():
        out["state"][key] = value
    return out


async def apply(db, work: NarrativeWork, bundle: dict[str, Any]) -> dict[str, int]:
    """在调用方的事务里迁入；任何一行冲突都抛出 BundleConflict。"""
    if bundle.get("format") != FORMAT or bundle.get("work") != work.id:
        raise BundleConflict("迁入包的格式或书目不对")
    await store.ensure_schema(db, work)
    report = {"inserted": 0, "updated": 0, "appended": 0}
    for name in _tables(work):
        table, keys = work.table(name), _KEYED[name]
        columns = await _columns(db, table)
        current = await _rows(db, work, name)
        for row in bundle["inserts"].get(name, []):
            key = json.dumps([row[k] for k in keys], ensure_ascii=False)
            if key in current:
                raise BundleConflict(f"{table} 里已经有 {key}")
            cols = [c for c in columns if c in row]
            await db.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                             [row[c] for c in cols])
            report["inserted"] += 1
        for item in bundle["updates"].get(name, []):
            row = item["row"]
            key = json.dumps([row[k] for k in keys], ensure_ascii=False)
            if key not in current or _digest(current[key]) != item["before"]:
                raise BundleConflict(f"{table} 的 {key} 在目标库里已经变了")
            cols = [c for c in columns if c in row and c not in keys]
            await db.execute(f"UPDATE {table} SET {','.join(f'{c}=?' for c in cols)} "
                             f"WHERE {' AND '.join(f'{k}=?' for k in keys)}",
                             [row[c] for c in cols] + [row[k] for k in keys])
            report["updated"] += 1
    for name in _APPENDED:
        table = work.table(name)
        columns = await _columns(db, table)
        for row in bundle["appended"].get(name, []):
            cols = [c for c in columns if c in row]
            await db.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                             [row[c] for c in cols])
            report["appended"] += 1
    for key, value in bundle.get("state", {}).items():
        if await store.get_state(db, work, key) is not None:
            raise BundleConflict(f"进度 {key} 在目标库里已经存在")
        await store.set_state(db, work, key, value)
    return report


async def content_view(db, work: NarrativeWork) -> dict[str, Any]:
    """用于两份库比对的书稿内容（去掉迁入时刻这类随时间变的字段）。"""
    view = {}
    volatile = {"created_at", "updated_at", "added_at", "saved_at"}
    keep_times = {"chapters", "digest_runs", "revisions"}
    for name in _tables(work):
        rows = await _rows(db, work, name)
        view[name] = {key: {k: v for k, v in row.items() if name in keep_times or k not in volatile}
                      for key, row in sorted(rows.items())}
    front = await store.get_frontispiece(db, work)
    view["frontispiece"] = {k: front[k] for k in ("title", "content", "version")} if front else None
    return view
