"""书稿存储：篇章与版本、页边札记、纵向卷目、横向主题、篇章连线、扉页与整理记录。

每部作品使用自己前缀的一组表（river_* / nebula_*），表结构相同；只有带星空视图的作品多一列星图属性、
一张篇章连线表，带扉页的作品多一组扉页表。目录（卷与主题）以数据库为唯一权威来源。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from typing import Any, Literal

import aiosqlite
from fastapi import HTTPException
from pydantic import BaseModel, Field

from database import get_db
from narrative.works import NarrativeWork

EDITABLE_BASE = (
    "source_key", "title", "subtitle", "period_label", "content", "reflection",
    "source_refs", "memory_ids", "status",
)
SELECT_BASE = (
    "id,source_key,title,subtitle,period_label,content,reflection,"
    "source_refs,memory_ids,status,sort_order,created_at,updated_at,version"
)
FRONTISPIECE_ID = "frontispiece"
FRONTISPIECE_TITLE = "灵魂核心"
VOLUME, THEME = "volume", "theme"
USER_ACTOR = "user"


def connect():
    """所有书稿读写都经由这里取连接，测试只需替换本模块的 get_db。"""
    return get_db()


def select_chapter(work: NarrativeWork) -> str:
    return SELECT_BASE + (",attrs" if work.star_view else "")


def editable(work: NarrativeWork) -> tuple[str, ...]:
    return EDITABLE_BASE + (("attrs",) if work.star_view else ())


def _tables(work: NarrativeWork) -> list[str]:
    names = ["chapters", "revisions", "margin_notes", "digest_runs", "digest_state",
             "groups", "group_members", "index_events"]
    if work.star_view:
        names.append("links")
    if work.frontispiece:
        names += ["frontmatter", "frontmatter_revisions"]
    return [work.table(name) for name in names]


async def ensure_schema(db, work: NarrativeWork) -> None:
    """建表只做加法；已有表时只做一次存在性查询。"""
    names = _tables(work)
    marks = ",".join("?" for _ in names)
    existing = await (await db.execute(
        f"SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ({marks})", names,
    )).fetchone()
    if existing and existing[0] == len(names):
        return
    t = work.table
    attrs_col = ",\n            attrs TEXT NOT NULL DEFAULT '{}'" if work.star_view else ""
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS {t('chapters')} (
            id TEXT PRIMARY KEY,
            source_key TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            subtitle TEXT NOT NULL DEFAULT '',
            period_label TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            reflection TEXT NOT NULL DEFAULT '',
            source_refs TEXT NOT NULL DEFAULT '[]',
            memory_ids TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'draft',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            version INTEGER NOT NULL DEFAULT 1{attrs_col}
        )
    """)
    # 《河》的旧索引名保留不变，避免已有库里出现两份同义唯一索引。
    key_index = "idx_river_source_key" if work.table_prefix == "river" else f"idx_{work.table_prefix}_source_key"
    await db.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {key_index} ON {t('chapters')}(source_key) WHERE source_key <> ''"
    )
    await db.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{work.table_prefix}_chapters_order ON {t('chapters')}(sort_order, created_at)"
    )
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS {t('revisions')} (
            chapter_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            snapshot TEXT NOT NULL,
            saved_at REAL NOT NULL,
            PRIMARY KEY (chapter_id, version),
            FOREIGN KEY (chapter_id) REFERENCES {t('chapters')}(id) ON DELETE CASCADE
        )
    """)
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS {t('margin_notes')} (
            id INTEGER PRIMARY KEY,
            chapter_id TEXT NOT NULL,
            chapter_version INTEGER NOT NULL,
            actor TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at REAL NOT NULL,
            FOREIGN KEY (chapter_id) REFERENCES {t('chapters')}(id) ON DELETE CASCADE
        )
    """)
    await db.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{work.table_prefix}_margin_notes_chapter "
        f"ON {t('margin_notes')}(chapter_id, id DESC)"
    )
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS {t('digest_runs')} (
            id TEXT PRIMARY KEY,
            mode TEXT NOT NULL DEFAULT 'digest',
            decision TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            chapter_id TEXT NOT NULL DEFAULT '',
            chapter_title TEXT NOT NULL DEFAULT '',
            source_start_ts REAL NOT NULL DEFAULT 0,
            source_end_ts REAL NOT NULL DEFAULT 0,
            message_count INTEGER NOT NULL DEFAULT 0,
            memory_count INTEGER NOT NULL DEFAULT 0,
            model TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )
    """)
    await db.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{work.table_prefix}_digest_runs_time ON {t('digest_runs')}(created_at DESC)"
    )
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS {t('digest_state')} (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        )
    """)
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS {t('groups')} (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('volume','theme')),
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL DEFAULT '',
            origin TEXT NOT NULL DEFAULT '',
            legacy_ref TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    await db.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{work.table_prefix}_groups_title ON {t('groups')}(kind, title)"
    )
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS {t('group_members')} (
            group_id TEXT NOT NULL REFERENCES {t('groups')}(id) ON DELETE CASCADE,
            chapter_id TEXT NOT NULL REFERENCES {t('chapters')}(id) ON DELETE CASCADE,
            position REAL NOT NULL,
            origin TEXT NOT NULL DEFAULT '',
            added_by TEXT NOT NULL DEFAULT '',
            added_at REAL NOT NULL,
            PRIMARY KEY (group_id, chapter_id)
        )
    """)
    await db.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{work.table_prefix}_group_members_chapter ON {t('group_members')}(chapter_id)"
    )
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS {t('index_events')} (
            id INTEGER PRIMARY KEY,
            actor TEXT NOT NULL,
            origin TEXT NOT NULL,
            action TEXT NOT NULL,
            group_id TEXT NOT NULL DEFAULT '',
            chapter_id TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '{{}}',
            created_at REAL NOT NULL
        )
    """)
    if work.star_view:
        await db.execute(f"""
            CREATE TABLE IF NOT EXISTS {t('links')} (
                chapter_a TEXT NOT NULL,
                chapter_b TEXT NOT NULL,
                strength TEXT NOT NULL CHECK (strength IN ('strong','soft')),
                origin TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                PRIMARY KEY (chapter_a, chapter_b),
                CHECK (chapter_a < chapter_b)
            )
        """)
    if work.frontispiece:
        await db.execute(f"""
            CREATE TABLE IF NOT EXISTS {t('frontmatter')} (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                version INTEGER NOT NULL DEFAULT 1,
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            )
        """)
        await db.execute(f"""
            CREATE TABLE IF NOT EXISTS {t('frontmatter_revisions')} (
                id TEXT NOT NULL,
                version INTEGER NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                saved_by TEXT NOT NULL DEFAULT '',
                saved_at REAL NOT NULL,
                PRIMARY KEY (id, version)
            )
        """)


async def fetch_dicts(db, sql: str, args=()) -> list[dict[str, Any]]:
    """按列名返回字典，不依赖连接上设置的 row_factory。"""
    cursor = await db.execute(sql, args)
    names = [col[0] for col in cursor.description]
    return [dict(zip(names, row)) for row in await cursor.fetchall()]


async def table_exists(db, name: str) -> bool:
    row = await (await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    )).fetchone()
    return row is not None


# ── 续写进度与杂项状态 ──────────────────────────────────────────────

async def get_state(db, work: NarrativeWork, key: str, default: str | None = None) -> str | None:
    row = await (await db.execute(
        f"SELECT value FROM {work.table('digest_state')} WHERE key=?", (key,)
    )).fetchone()
    return default if not row else str(row[0])


async def set_state(db, work: NarrativeWork, key: str, value: str, now: float | None = None) -> None:
    await db.execute(
        f"INSERT INTO {work.table('digest_state')}(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now or time.time()),
    )


async def get_state_float(db, work: NarrativeWork, key: str, default: float = 0.0) -> float:
    raw = await get_state(db, work, key)
    try:
        return float(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default


async def set_state_float(db, work: NarrativeWork, key: str, value: float, now: float | None = None) -> None:
    await set_state(db, work, key, repr(float(value)), now)


# ── 篇章 ────────────────────────────────────────────────────────────

class StarAttrs(BaseModel):
    importance: int = Field(default=3, ge=1, le=5)
    valence: float = Field(default=0.0, ge=-1, le=1)
    arousal: float = Field(default=0.3, ge=0, le=1)


class ChapterWrite(BaseModel):
    source_key: str = Field(default="", max_length=120)
    title: str = Field(min_length=1, max_length=160)
    subtitle: str = Field(default="", max_length=300)
    period_label: str = Field(default="", max_length=120)
    content: str = Field(min_length=1, max_length=100000)
    reflection: str = Field(default="", max_length=30000)
    source_refs: list[str] = Field(default_factory=list, max_length=100)
    memory_ids: list[str] = Field(default_factory=list, max_length=100)
    status: Literal["draft", "published", "archived"] = "draft"
    star: StarAttrs | None = None
    expected_version: int | None = Field(default=None, ge=1)


class RestoreWrite(BaseModel):
    version: int = Field(ge=1)
    expected_version: int = Field(ge=1)


def unique_strings(values, limit):
    output = []
    seen = set()
    for value in values:
        text = str(value).strip()[:limit]
        if text and text not in seen:
            output.append(text)
            seen.add(text)
    return output


def clean_star(raw: Any) -> dict[str, float | int]:
    """星图属性：重要度 1–5 决定大小，情绪坐标决定颜色；不合法的值退回中性默认值。"""
    data = raw if isinstance(raw, dict) else {}

    def number(key, low, high, default):
        value = data.get(key)
        if isinstance(value, bool):
            return default
        try:
            value = float(value)
        except (TypeError, ValueError):
            return default
        if value != value:
            return default
        return min(high, max(low, value))

    return {
        "importance": int(round(number("importance", 1, 5, 3))),
        "valence": round(number("valence", -1, 1, 0.0), 3),
        "arousal": round(number("arousal", 0, 1, 0.3), 3),
    }


def encode_chapter(work: NarrativeWork, data: ChapterWrite) -> dict[str, Any]:
    values = data.model_dump(exclude={"expected_version", "star"})
    for key in ("title", "content"):
        values[key] = str(values[key]).strip()
        if not values[key]:
            raise HTTPException(422, f"{key} 不能为空")
    for key in ("source_key", "subtitle", "period_label", "reflection"):
        values[key] = str(values[key]).strip()
    values["source_refs"] = json.dumps(unique_strings(values["source_refs"], 500), ensure_ascii=False)
    values["memory_ids"] = json.dumps(unique_strings(values["memory_ids"], 100), ensure_ascii=False)
    if work.star_view:
        values["attrs"] = json.dumps(
            clean_star(data.star.model_dump() if data.star else {}), ensure_ascii=False
        )
    return values


def decode_chapter(row) -> dict[str, Any]:
    item = dict(row)
    for key in ("source_refs", "memory_ids"):
        try:
            item[key] = json.loads(item.get(key) or "[]")
        except (ValueError, TypeError):
            item[key] = []
    if "attrs" in item:
        try:
            parsed = json.loads(item.get("attrs") or "{}")
        except (ValueError, TypeError):
            parsed = {}
        item["star"] = clean_star(parsed)
        del item["attrs"]
    return item


async def find_chapter(db, work: NarrativeWork, chapter_id: str) -> dict[str, Any]:
    rows = await fetch_dicts(db, f"SELECT {select_chapter(work)} FROM {work.table('chapters')} WHERE id=?", (chapter_id,))
    if not rows:
        raise HTTPException(404, f"没有找到这一篇{work.book_title}的篇章")
    return decode_chapter(rows[0])


async def next_sort_order(db, work: NarrativeWork) -> int:
    row = await (await db.execute(
        f"SELECT COALESCE(MAX(sort_order),0)+1 FROM {work.table('chapters')}"
    )).fetchone()
    return int(row[0])


async def insert_chapter(db, work: NarrativeWork, fields: dict[str, Any], *,
                         chapter_id: str | None = None, now: float | None = None,
                         sort_order: int | None = None, created_at: float | None = None) -> str:
    now = now or time.time()
    chapter_id = chapter_id or work.chapter_id_prefix + uuid.uuid4().hex
    columns = list(editable(work))
    if work.star_view and "attrs" not in fields:
        fields = {**fields, "attrs": json.dumps(clean_star({}), ensure_ascii=False)}
    order = sort_order if sort_order is not None else await next_sort_order(db, work)
    await db.execute(
        f"INSERT INTO {work.table('chapters')} "
        f"(id,{','.join(columns)},sort_order,created_at,updated_at,version) "
        f"VALUES (?,{','.join('?' for _ in columns)},?,?,?,1)",
        (chapter_id, *(fields[key] for key in columns), order, created_at or now, now),
    )
    return chapter_id


async def save_revision(db, work: NarrativeWork, before: dict[str, Any], now: float) -> None:
    snapshot = {key: before[key] for key in EDITABLE_BASE}
    if work.star_view:
        snapshot["attrs"] = json.dumps(before.get("star") or clean_star({}), ensure_ascii=False)
    await db.execute(
        f"INSERT INTO {work.table('revisions')}(chapter_id,version,snapshot,saved_at) VALUES(?,?,?,?)",
        (before["id"], before["version"], json.dumps(snapshot, ensure_ascii=False), now),
    )


async def notify(work: NarrativeWork, change: str, chapter_id: str = "") -> None:
    try:
        from ws import manager
        await manager.broadcast({"type": work.changed_event, "data": {"action": change, "id": chapter_id}})
    except Exception:
        # 已经落库；推送失败不算保存失败。
        pass


async def list_chapters(work: NarrativeWork, *, q: str = "", include_archived: bool = False,
                        limit: int = 100, offset: int = 0) -> dict[str, Any]:
    where = []
    args: list[Any] = []
    if not include_archived:
        where.append("status <> 'archived'")
    if q.strip():
        needle = "%" + q.strip().lower().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        where.append("(LOWER(title) LIKE ? ESCAPE '!' OR LOWER(content) LIKE ? ESCAPE '!' "
                     "OR LOWER(reflection) LIKE ? ESCAPE '!')")
        args.extend([needle, needle, needle])
    condition = " WHERE " + " AND ".join(where) if where else ""
    async with connect() as db:
        await ensure_schema(db, work)
        db.row_factory = aiosqlite.Row
        total = (await (await db.execute(
            f"SELECT COUNT(*) FROM {work.table('chapters')}" + condition, args
        )).fetchone())[0]
        rows = await (await db.execute(
            "SELECT id,source_key,title,subtitle,period_label,status,sort_order,"
            "created_at,updated_at,version,SUBSTR(content,1,180) AS excerpt "
            f"FROM {work.table('chapters')}" + condition +
            " ORDER BY sort_order ASC, created_at ASC, id ASC LIMIT ? OFFSET ?",
            (*args, limit, offset),
        )).fetchall()
    return {"items": [dict(row) for row in rows], "total": total}


async def create_chapter(work: NarrativeWork, body: ChapterWrite) -> dict[str, Any]:
    fields = encode_chapter(work, body)
    async with connect() as db:
        await ensure_schema(db, work)
        db.row_factory = aiosqlite.Row
        try:
            chapter_id = await insert_chapter(db, work, fields)
            await db.commit()
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "已有相同手稿编号，请打开现有篇章编辑") from exc
        item = await find_chapter(db, work, chapter_id)
    await notify(work, "created", chapter_id)
    return item


async def get_chapter(work: NarrativeWork, chapter_id: str) -> dict[str, Any]:
    from narrative import sources

    async with connect() as db:
        await ensure_schema(db, work)
        db.row_factory = aiosqlite.Row
        item = await find_chapter(db, work, chapter_id)
        item["linked_memories"] = await sources.linked_memories(db, work, item["memory_ids"])
        item["source_links"] = await sources.resolve_source_links(db, item["source_refs"])
        item["margin_notes"] = [dict(row) for row in await (await db.execute(
            f"SELECT id,chapter_version,actor,body,created_at FROM {work.table('margin_notes')} "
            "WHERE chapter_id=? ORDER BY id DESC", (chapter_id,),
        )).fetchall()]
        item["placement"] = await chapter_placement(db, work, chapter_id)
        if work.star_view:
            item["links"] = await chapter_links(db, work, chapter_id)
    return item


async def update_chapter(work: NarrativeWork, chapter_id: str, body: ChapterWrite) -> dict[str, Any]:
    fields = encode_chapter(work, body)
    if body.expected_version is None:
        raise HTTPException(422, "修改篇章时必须带上 expected_version")
    now = time.time()
    columns = editable(work)
    async with connect() as db:
        await ensure_schema(db, work)
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        try:
            before = await find_chapter(db, work, chapter_id)
            if before["version"] != body.expected_version:
                raise HTTPException(409, "篇章已经在另一处修改，请刷新后重新编辑")
            if work.star_view and body.star is None:
                fields["attrs"] = json.dumps(before.get("star") or clean_star({}), ensure_ascii=False)
            await save_revision(db, work, before, now)
            assignments = ",".join(f"{key}=?" for key in columns)
            await db.execute(
                f"UPDATE {work.table('chapters')} SET {assignments},updated_at=?,version=version+1 WHERE id=?",
                (*(fields[key] for key in columns), now, chapter_id),
            )
            await db.commit()
        except sqlite3.IntegrityError as exc:
            await db.rollback()
            raise HTTPException(409, "已有相同手稿编号") from exc
        except Exception:
            await db.rollback()
            raise
        item = await find_chapter(db, work, chapter_id)
    await notify(work, "updated", chapter_id)
    return item


async def list_revisions(work: NarrativeWork, chapter_id: str) -> dict[str, Any]:
    async with connect() as db:
        await ensure_schema(db, work)
        db.row_factory = aiosqlite.Row
        item = await find_chapter(db, work, chapter_id)
        rows = await (await db.execute(
            f"SELECT version,snapshot,saved_at FROM {work.table('revisions')} "
            "WHERE chapter_id=? ORDER BY version DESC", (chapter_id,)
        )).fetchall()
    return {
        "current_version": item["version"],
        "items": [
            {"version": row["version"], "saved_at": row["saved_at"],
             "title": json.loads(row["snapshot"]).get("title", "")}
            for row in rows
        ],
    }


def _snapshot_list(value) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


async def restore_chapter(work: NarrativeWork, chapter_id: str, body: RestoreWrite) -> dict[str, Any]:
    async with connect() as db:
        await ensure_schema(db, work)
        db.row_factory = aiosqlite.Row
        row = await (await db.execute(
            f"SELECT snapshot FROM {work.table('revisions')} WHERE chapter_id=? AND version=?",
            (chapter_id, body.version),
        )).fetchone()
        if not row:
            raise HTTPException(404, "没有找到这个历史版本")
        snapshot = json.loads(row["snapshot"])
    star = None
    if work.star_view and "attrs" in snapshot:
        raw_attrs = snapshot["attrs"]
        if isinstance(raw_attrs, str):
            try:
                raw_attrs = json.loads(raw_attrs or "{}")
            except ValueError:
                raw_attrs = {}
        star = StarAttrs(**clean_star(raw_attrs))
    write = ChapterWrite(**{
        **{key: snapshot.get(key, "") for key in EDITABLE_BASE},
        "status": snapshot.get("status") or "draft",
        "source_refs": _snapshot_list(snapshot.get("source_refs")),
        "memory_ids": _snapshot_list(snapshot.get("memory_ids")),
        "star": star,
        "expected_version": body.expected_version,
    })
    return await update_chapter(work, chapter_id, write)


async def add_margin_note(work: NarrativeWork, actor: str, chapter_id: str, version: int, body: str) -> bool:
    """只由作者本人的闲时阅读调用；记下读到的版本，不覆盖正文。"""
    body = body.strip()[:600]
    if actor != work.actor or not body:
        return False
    async with connect() as db:
        await ensure_schema(db, work)
        cursor = await db.execute(
            f"INSERT INTO {work.table('margin_notes')}(chapter_id,chapter_version,actor,body,created_at) "
            f"SELECT id,?,?,?,? FROM {work.table('chapters')} WHERE id=? AND status <> 'archived'",
            (version, actor, body, time.time(), chapter_id),
        )
        saved = cursor.rowcount == 1
        await db.commit()
    if saved:
        await notify(work, "margin_note_added", chapter_id)
    return saved


# ── 目录：卷与主题 ─────────────────────────────────────────────────────

def normalize_title(text: str) -> str:
    return re.sub(r"[\s《》「」『』“”\"'‘’·｜|，。、：:！!？?（）()—\-]+", "", str(text or "")).lower()


def volume_short(title: str) -> str:
    """“第一卷｜从陌生到有名字”→“第一卷”；旧续写记录按卷号挂接。"""
    return str(title or "").split("｜", 1)[0].strip()


async def log_event(db, work: NarrativeWork, *, actor: str, origin: str, action: str,
                    group_id: str = "", chapter_id: str = "", summary: str = "",
                    detail: dict | None = None, now: float | None = None) -> None:
    await db.execute(
        f"INSERT INTO {work.table('index_events')}"
        "(actor,origin,action,group_id,chapter_id,summary,detail,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (actor, origin, action, group_id, chapter_id, summary[:300],
         json.dumps(detail or {}, ensure_ascii=False), now or time.time()),
    )


async def list_groups(db, work: NarrativeWork) -> list[dict[str, Any]]:
    """按卷、主题各自顺序列出全部分组及成员篇章 ID。"""
    rows = await (await db.execute(
        f"SELECT id,kind,title,description,sort_order,created_by,origin,legacy_ref,created_at,updated_at "
        f"FROM {work.table('groups')} ORDER BY kind DESC, sort_order, created_at, id"
    )).fetchall()
    groups = [dict(zip(("id", "kind", "title", "description", "sort_order", "created_by", "origin",
                        "legacy_ref", "created_at", "updated_at"), row)) for row in rows]
    members: dict[str, list[str]] = {group["id"]: [] for group in groups}
    for group_id, chapter_id in await (await db.execute(
        f"SELECT group_id, chapter_id FROM {work.table('group_members')} ORDER BY group_id, position, added_at"
    )).fetchall():
        if group_id in members:
            members[group_id].append(chapter_id)
    for group in groups:
        group["chapter_ids"] = members[group["id"]]
    return groups


async def get_group(db, work: NarrativeWork, group_id: str) -> dict[str, Any] | None:
    row = await (await db.execute(
        f"SELECT id,kind,title,description,sort_order FROM {work.table('groups')} WHERE id=?", (group_id,)
    )).fetchone()
    return dict(zip(("id", "kind", "title", "description", "sort_order"), row)) if row else None


async def navigation(db, work: NarrativeWork) -> dict[str, Any]:
    """目录载荷：卷与主题都带篇章 ID 与手稿编号，旧调用方仍可按编号读取。"""
    from narrative import legacy

    await ensure_schema(db, work)
    await legacy.ensure_navigation_imported(db, work)
    groups = await list_groups(db, work)
    chapters = {
        row[0]: {"key": row[1] or "", "title": row[2]}
        for row in await (await db.execute(
            f"SELECT id, source_key, title FROM {work.table('chapters')}"
        )).fetchall()
    }
    volumes, themes = [], []
    for group in groups:
        ids = [cid for cid in group["chapter_ids"] if cid in chapters]
        base = {"id": group["id"], "title": group["title"], "description": group["description"],
                "created_by": group["created_by"]}
        if group["kind"] == VOLUME:
            volumes.append({**base, "chapter_ids": ids, "keys": [chapters[cid]["key"] for cid in ids]})
        else:
            themes.append({**base, "entries": [
                {"chapter_id": cid, "key": chapters[cid]["key"], "title": chapters[cid]["title"]} for cid in ids
            ]})
    return {"volumes": volumes, "themes": themes}


async def find_group_by_title(db, work: NarrativeWork, kind: str, title: str) -> dict[str, Any] | None:
    wanted = normalize_title(title)
    if not wanted:
        return None
    for row in await (await db.execute(
        f"SELECT id,kind,title,description,sort_order FROM {work.table('groups')} WHERE kind=?", (kind,)
    )).fetchall():
        group = dict(zip(("id", "kind", "title", "description", "sort_order"), row))
        if normalize_title(group["title"]) == wanted or (
            kind == VOLUME and normalize_title(volume_short(group["title"])) == wanted
        ):
            return group
    return None


async def create_group(db, work: NarrativeWork, *, kind: str, title: str, description: str = "",
                       actor: str, origin: str, legacy_ref: str = "", now: float | None = None,
                       group_id: str | None = None) -> tuple[dict[str, Any], bool]:
    """同名（忽略标点空白）的卷或主题直接复用，避免同一条线被建成两份。"""
    if kind not in (VOLUME, THEME):
        raise ValueError("unknown group kind")
    title = str(title or "").strip()[:120]
    if not title:
        raise ValueError("empty group title")
    existing = await find_group_by_title(db, work, kind, title)
    if existing:
        return existing, False
    now = now or time.time()
    row = await (await db.execute(
        f"SELECT COALESCE(MAX(sort_order),0)+1 FROM {work.table('groups')} WHERE kind=?", (kind,)
    )).fetchone()
    group = {
        "id": group_id or f"{work.table_prefix}_{kind[0]}_{uuid.uuid4().hex[:12]}",
        "kind": kind,
        "title": title,
        "description": str(description or "").strip()[:4000],
        "sort_order": int(row[0]),
    }
    await db.execute(
        f"INSERT INTO {work.table('groups')}"
        "(id,kind,title,description,sort_order,created_by,origin,legacy_ref,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (group["id"], kind, title, group["description"], group["sort_order"], actor, origin, legacy_ref, now, now),
    )
    await log_event(db, work, actor=actor, origin=origin, action=f"{kind}_created", group_id=group["id"],
                    summary=title, detail={"description": group["description"]}, now=now)
    return group, True


async def update_group(db, work: NarrativeWork, group_id: str, *, actor: str, origin: str,
                       title: str | None = None, description: str | None = None,
                       reason: str = "") -> dict[str, Any] | None:
    """改名或修订说明；旧文字写进整理记录，可以找回。"""
    before = await get_group(db, work, group_id)
    if not before:
        return None
    new_title = before["title"] if title is None else str(title).strip()[:120]
    new_desc = before["description"] if description is None else str(description).strip()[:4000]
    if not new_title:
        raise ValueError("empty group title")
    if new_title == before["title"] and new_desc == before["description"]:
        return before
    now = time.time()
    await db.execute(
        f"UPDATE {work.table('groups')} SET title=?, description=?, updated_at=? WHERE id=?",
        (new_title, new_desc, now, group_id),
    )
    await log_event(db, work, actor=actor, origin=origin, action=f"{before['kind']}_revised", group_id=group_id,
                    summary=new_title, detail={
                        "before": {"title": before["title"], "description": before["description"]},
                        "after": {"title": new_title, "description": new_desc},
                        "reason": reason[:300],
                    }, now=now)
    return {**before, "title": new_title, "description": new_desc}


async def chapter_volume(db, work: NarrativeWork, chapter_id: str) -> dict[str, Any] | None:
    row = await (await db.execute(
        f"SELECT g.id, g.title FROM {work.table('group_members')} m JOIN {work.table('groups')} g "
        "ON g.id=m.group_id WHERE m.chapter_id=? AND g.kind='volume' LIMIT 1", (chapter_id,)
    )).fetchone()
    return {"id": row[0], "title": row[1]} if row else None


async def chapter_themes(db, work: NarrativeWork, chapter_id: str) -> list[dict[str, Any]]:
    rows = await (await db.execute(
        f"SELECT g.id, g.title FROM {work.table('group_members')} m JOIN {work.table('groups')} g "
        "ON g.id=m.group_id WHERE m.chapter_id=? AND g.kind='theme' ORDER BY g.sort_order", (chapter_id,)
    )).fetchall()
    return [{"id": r[0], "title": r[1]} for r in rows]


async def chapter_placement(db, work: NarrativeWork, chapter_id: str) -> dict[str, Any]:
    return {
        "volume": await chapter_volume(db, work, chapter_id),
        "themes": await chapter_themes(db, work, chapter_id),
    }


async def add_member(db, work: NarrativeWork, group_id: str, chapter_id: str, *, actor: str,
                     origin: str, reason: str = "", move_volume: bool = False,
                     position: float | None = None, now: float | None = None, log: bool = True) -> bool:
    """把篇章放进卷或主题。一篇只属于一卷：自动流程不挪动已归卷的篇章，手动整理可以挪。"""
    group = await get_group(db, work, group_id)
    if not group:
        return False
    exists = await (await db.execute(
        f"SELECT 1 FROM {work.table('chapters')} WHERE id=?", (chapter_id,)
    )).fetchone()
    if not exists:
        return False
    if await (await db.execute(
        f"SELECT 1 FROM {work.table('group_members')} WHERE group_id=? AND chapter_id=?", (group_id, chapter_id)
    )).fetchone():
        return False
    if group["kind"] == VOLUME:
        current = await chapter_volume(db, work, chapter_id)
        if current:
            if not move_volume:
                return False
            await db.execute(
                f"DELETE FROM {work.table('group_members')} WHERE group_id=? AND chapter_id=?",
                (current["id"], chapter_id),
            )
    now = now or time.time()
    if position is None:
        row = await (await db.execute(
            f"SELECT COALESCE(MAX(position),0)+1 FROM {work.table('group_members')} WHERE group_id=?", (group_id,)
        )).fetchone()
        position = float(row[0])
    await db.execute(
        f"INSERT INTO {work.table('group_members')}(group_id,chapter_id,position,origin,added_by,added_at) "
        "VALUES(?,?,?,?,?,?)",
        (group_id, chapter_id, position, origin, actor, now),
    )
    if log:
        await log_event(db, work, actor=actor, origin=origin, action="member_added", group_id=group_id,
                        chapter_id=chapter_id, summary=group["title"], detail={"reason": reason[:300]}, now=now)
    return True


async def remove_member(db, work: NarrativeWork, group_id: str, chapter_id: str, *, actor: str,
                        origin: str, reason: str = "") -> bool:
    group = await get_group(db, work, group_id)
    row = await (await db.execute(
        f"SELECT position, origin, added_by, added_at FROM {work.table('group_members')} "
        "WHERE group_id=? AND chapter_id=?", (group_id, chapter_id)
    )).fetchone()
    if not group or not row:
        return False
    await db.execute(
        f"DELETE FROM {work.table('group_members')} WHERE group_id=? AND chapter_id=?", (group_id, chapter_id)
    )
    await log_event(db, work, actor=actor, origin=origin, action="member_removed", group_id=group_id,
                    chapter_id=chapter_id, summary=group["title"], detail={
                        "reason": reason[:300],
                        "before": {"position": row[0], "origin": row[1], "added_by": row[2], "added_at": row[3]},
                    })
    return True


# ── 篇章连线（星空视图） ───────────────────────────────────────────────

async def add_link(db, work: NarrativeWork, a: str, b: str, strength: str, *, actor: str,
                   origin: str, now: float | None = None, log: bool = True) -> bool:
    if not work.star_view or not a or not b or a == b or strength not in ("strong", "soft"):
        return False
    first, second = sorted((a, b))
    found = await (await db.execute(
        f"SELECT COUNT(*) FROM {work.table('chapters')} WHERE id IN (?,?)", (first, second)
    )).fetchone()
    if not found or found[0] != 2:
        return False
    existing = await (await db.execute(
        f"SELECT strength FROM {work.table('links')} WHERE chapter_a=? AND chapter_b=?", (first, second)
    )).fetchone()
    now = now or time.time()
    if existing:
        if existing[0] == "strong" or strength == "soft":
            return False
        await db.execute(
            f"UPDATE {work.table('links')} SET strength='strong' WHERE chapter_a=? AND chapter_b=?", (first, second)
        )
    else:
        await db.execute(
            f"INSERT INTO {work.table('links')}(chapter_a,chapter_b,strength,origin,created_at) VALUES(?,?,?,?,?)",
            (first, second, strength, origin, now),
        )
    if log:
        await log_event(db, work, actor=actor, origin=origin, action="link_added", chapter_id=first,
                        summary=strength, detail={"a": first, "b": second, "strength": strength}, now=now)
    return True


async def chapter_links(db, work: NarrativeWork, chapter_id: str) -> list[dict[str, Any]]:
    if not work.star_view:
        return []
    rows = await (await db.execute(
        f"SELECT l.chapter_a, l.chapter_b, l.strength, c.title FROM {work.table('links')} l "
        f"JOIN {work.table('chapters')} c ON c.id = CASE WHEN l.chapter_a=? THEN l.chapter_b ELSE l.chapter_a END "
        "WHERE l.chapter_a=? OR l.chapter_b=? ORDER BY l.strength DESC, c.sort_order",
        (chapter_id, chapter_id, chapter_id),
    )).fetchall()
    return [{"chapter_id": r[1] if r[0] == chapter_id else r[0], "strength": r[2], "title": r[3]} for r in rows]


# ── 扉页 ─────────────────────────────────────────────────────────────

async def get_frontispiece(db, work: NarrativeWork) -> dict[str, Any] | None:
    if not work.frontispiece:
        return None
    row = await (await db.execute(
        f"SELECT id,title,content,version,updated_by,updated_at FROM {work.table('frontmatter')} WHERE id=?",
        (FRONTISPIECE_ID,),
    )).fetchone()
    if not row:
        return None
    return dict(zip(("id", "title", "content", "version", "updated_by", "updated_at"), row))


async def save_frontispiece(db, work: NarrativeWork, *, content: str, actor: str, origin: str,
                            expected_version: int | None = None, title: str | None = None,
                            reason: str = "", now: float | None = None) -> dict[str, Any]:
    """扉页每次改动都先把上一版存进历史；版本不符时拒绝覆盖。"""
    if not work.frontispiece:
        raise HTTPException(404, "这本书没有扉页")
    now = now or time.time()
    before = await get_frontispiece(db, work)
    content = str(content or "").strip()[:12000]
    if before is None:
        await db.execute(
            f"INSERT INTO {work.table('frontmatter')}(id,title,content,version,updated_by,updated_at) "
            "VALUES(?,?,?,1,?,?)",
            (FRONTISPIECE_ID, (title or FRONTISPIECE_TITLE).strip()[:80], content, actor, now),
        )
    else:
        if expected_version is not None and before["version"] != expected_version:
            raise HTTPException(409, "扉页已经在另一处修改，请刷新后重新编辑")
        await db.execute(
            f"INSERT INTO {work.table('frontmatter_revisions')}(id,version,title,content,saved_by,saved_at) "
            "VALUES(?,?,?,?,?,?)",
            (FRONTISPIECE_ID, before["version"], before["title"], before["content"], before["updated_by"], now),
        )
        await db.execute(
            f"UPDATE {work.table('frontmatter')} SET title=?, content=?, version=version+1, updated_by=?, "
            "updated_at=? WHERE id=?",
            ((title or before["title"]).strip()[:80], content, actor, now, FRONTISPIECE_ID),
        )
        await log_event(db, work, actor=actor, origin=origin, action="frontispiece_revised",
                        summary=(title or before["title"]), detail={"reason": reason[:300],
                                                                    "before_version": before["version"]}, now=now)
    return await get_frontispiece(db, work)


async def frontispiece_revisions(db, work: NarrativeWork) -> list[dict[str, Any]]:
    rows = await (await db.execute(
        f"SELECT version,title,content,saved_by,saved_at FROM {work.table('frontmatter_revisions')} "
        "WHERE id=? ORDER BY version DESC", (FRONTISPIECE_ID,),
    )).fetchall()
    return [dict(zip(("version", "title", "content", "saved_by", "saved_at"), r)) for r in rows]


async def recent_index_events(db, work: NarrativeWork, limit: int = 12) -> list[dict[str, Any]]:
    rows = await (await db.execute(
        f"SELECT id,actor,origin,action,group_id,chapter_id,summary,created_at FROM {work.table('index_events')} "
        "ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 50)),),
    )).fetchall()
    return [dict(zip(("id", "actor", "origin", "action", "group_id", "chapter_id", "summary", "created_at"), r))
            for r in rows]
