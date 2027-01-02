"""主库（memories）与聊天室记忆库（chatroom_memories）的统一只读/查询适配底座。

不迁移老表，把表名、字段名与强作用域校验收拢在此，供主题记忆、思想脉络与压缩整理共用。
"""
from __future__ import annotations

import residents
import resident_scenes as scenes
import json
from typing import Literal, Sequence

import aiosqlite

Store = Literal["main", "chatroom"]

_CALENDAR_PERIOD_KINDS = frozenset({"day", "week", "month", "year"})
_BASE_COLUMNS = (
    "id, content, keywords, importance, created_at, source_start_ts, source_end_ts, "
    "source_msg_id, unresolved, evidence_summary, evidence_detail_level, archive_state, "
    "archived_at, period_kind, period_start_ts, period_end_ts, compression_stage, "
    "compression_batch_id, source_memory_ids, superseded_by, embedding, embedding_model"
)


def require_store(store: str | None) -> Store:
    """强校验并返回合法的记忆库标识，缺省或非法值直接拒绝。"""
    cleaned = str(store or "").strip().lower()
    if cleaned not in ("main", "chatroom"):
        raise ValueError(f"非法或缺失的记忆库作用域: {store!r}")
    return cleaned  # type: ignore[return-value]


def store_table_and_scope(store: str | None) -> tuple[str, str]:
    """返回 `(表名, WHERE 作用域子句)`；聊天室固定限定 `scope='connor'`。"""
    checked = require_store(store)
    if checked == "main":
        return "memories", "1=1"
    return "chatroom_memories", f"scope='{residents.COMPANION}'"


# 老聊天室管理接口没有 owner 参数，只能管理原有的单一作用域。
ROOM_TABLE, ROOM_SCOPE = store_table_and_scope("chatroom")
# 记忆归属的物理位置：原主槽是主记忆库整表，原第二槽是聊天室记忆库的 connor 作用域；
# 其他在住居民统一放聊天室记忆库、作用域为规范 ID，不逐人配表。
_LEGACY_OWNERS = {residents.PRIMARY: ("main", None), residents.COMPANION: ("chatroom", residents.COMPANION)}
# 覆盖登记的物理键：原两人沿用旧编码，其他居民一律 resident:<规范 ID>（与同步线一致）。
# 旧编码与角色名是保留字：新居民拿不到它们，原两人也不能再拿第二套键。
_LEGACY_COVERAGE = {residents.PRIMARY: "main", residents.COMPANION: "second"}
RESIDENT_COVERAGE = "resident:"
STEWARD_LIFE_PREFIX = "steward-life:"


def owner_binding(actor: str) -> tuple[Store, str | None]:
    """由规范居民 ID 得到 (记忆库, 聊天室作用域)；名字、房间和模型输出都不参与归属。"""
    residents.DIRECTORY.require(actor)
    if actor in _LEGACY_OWNERS:
        return _LEGACY_OWNERS[actor]
    return "chatroom", actor


def room_scope(scope: str) -> str:
    """聊天室记忆库里合法的作用域：原第二槽，或在住新居民的规范 ID；其余（含 group 孤儿）拒绝。"""
    if scope == residents.COMPANION or (isinstance(scope, str) and scope not in residents.LEGACY_IDS
                                        and owner_binding(scope) == ("chatroom", scope)):
        return scope
    raise residents.IdentityError()


def steward_life_scope(actor: str, room_id: str) -> str:
    """旧版按裸 UUID 召回；专属域也按窗口隔开，多个单聊在排名前互不可见。"""
    if actor in residents.LEGACY_IDS:
        raise residents.IdentityError()
    return f"{STEWARD_LIFE_PREFIX}{room_scope(actor)}:{room_id}"


def coverage_key(actor: str) -> str:
    residents.DIRECTORY.require(actor)
    return _LEGACY_COVERAGE.get(actor) or RESIDENT_COVERAGE + actor


def coverage_actor(owner_id: str) -> str:
    """覆盖键还原成规范居民 ID；未知、停用、伪造或给原两人的第二套键一律拒绝。"""
    if isinstance(owner_id, str):
        for actor, key in _LEGACY_COVERAGE.items():
            if owner_id == key:
                return residents.DIRECTORY.require(actor)
        actor = owner_id.removeprefix(RESIDENT_COVERAGE)
        if actor != owner_id and actor not in residents.LEGACY_IDS and coverage_key(actor) == owner_id:
            return actor
    raise residents.IdentityError()


def legacy_coverage(owner_id: str) -> str:
    """归巢等只认原两人的旧通道：覆盖键必须属于原两人。"""
    actor = coverage_actor(owner_id)
    if actor not in residents.LEGACY_IDS:
        raise residents.IdentityError()
    return actor


async def insert_room_memory(db, actor: str, *, memory_id: str, room_id: str, content: str,
                             created_at: float, source_msg_id: str | None = None, keywords: str = "",
                             importance: float = 0.5, memory_kind: str = "long_term",
                             embedding: bytes | None = None, embedding_model: str = "",
                             source_start_ts: float | None = None, source_end_ts: float | None = None,
                             life_card: tuple[str, str] | None = None) -> bool:
    """在调用方事务里写一条新居民的聊天室记忆；同 ID 重放不重复。返回是否新写入。

    只给原两人之外的居民用：原第二槽的旧写口保持原样，原主槽的记忆在主记忆库。
    管家生活卡由调用方核验本房后传入标题与分类，正文和向量仍按同一格式落库。
    """
    store, scope = owner_binding(actor)
    if store != "chatroom" or scope in residents.LEGACY_IDS:
        raise residents.IdentityError()
    if life_card is not None:
        scope = steward_life_scope(actor, room_id)
    kind = memory_kind if memory_kind in ("daily", "friend", "long_term") else "long_term"
    cursor = await db.execute(
        "INSERT OR IGNORE INTO chatroom_memories (id, room_id, scope, content, keywords, importance, embedding, "
        "embedding_model, created_at, unresolved, source_msg_id, memory_kind, source_start_ts, source_end_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?)",
        (memory_id, room_id, scope, content, keywords, importance, embedding, embedding_model, created_at,
         source_msg_id, kind, source_start_ts, source_end_ts),
    )
    if cursor.rowcount and life_card is not None:
        await db.execute("INSERT INTO steward_life_card(id,title,category) VALUES(?,?,?)", (memory_id, *life_card))
    if cursor.rowcount and embedding is None:
        from memory_vectors import record_pending_vector
        await record_pending_vector(db, "chatroom", memory_id, "write_time_unavailable")
    return bool(cursor.rowcount)


async def ensure_steward_life_schema(db):
    await db.execute("""
        CREATE TABLE IF NOT EXISTS steward_life_card (
            id TEXT PRIMARY KEY REFERENCES chatroom_memories(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1
        )
    """)
    # 与消息和目录变更同一事务作废。触发器随 SQLite 备份，回退期间改删原文也生效。
    for event, when in (
        ("UPDATE OF content, room_id, sender, created_at", """
          AND (OLD.content IS NOT NEW.content OR OLD.room_id IS NOT NEW.room_id
               OR OLD.sender IS NOT NEW.sender OR OLD.created_at IS NOT NEW.created_at)
        """),
        ("DELETE", ""),
    ):
        suffix = "edit" if when else "delete"
        affected = f"""
            scope=(SELECT scope || ':' || parent_id FROM life_diary_jobs
                   WHERE source_id='{STEWARD_LIFE_PREFIX}' || OLD.id)
            AND archive_state='active'
            AND 'chatroom:' || OLD.id IN (SELECT value FROM json_each(source_msg_id))
        """
        await db.execute(f"""
            CREATE TRIGGER IF NOT EXISTS steward_life_source_{suffix}
            AFTER {event} ON chatroom_messages
            WHEN OLD.sender='user' {when}
              AND EXISTS (SELECT 1 FROM life_diary_jobs WHERE source_id='{STEWARD_LIFE_PREFIX}' || OLD.id)
            BEGIN
                UPDATE life_diary_jobs SET status='skipped', error='source_changed'
                  WHERE source_id='{STEWARD_LIFE_PREFIX}' || OLD.id;
                DELETE FROM memory_pending_vectors WHERE store='chatroom' AND memory_id IN (
                    SELECT id FROM chatroom_memories WHERE {affected}
                );
                UPDATE chatroom_memories SET archive_state='cold', embedding=NULL, embedding_model=''
                  WHERE {affected};
            END
        """)


_LIFE_COLUMNS = ("m.id,m.content,m.keywords AS scenarios,m.created_at,m.source_start_ts,m.source_end_ts,"
                 "m.archive_state,m.source_msg_id,c.title,c.category,c.revision")
_LIFE_FROM = "FROM chatroom_memories m JOIN steward_life_card c ON c.id=m.id WHERE m.room_id=? AND m.scope=?"


async def list_steward_life_cards(db, actor: str, room_id: str, *, category: str, query: str,
                                  oldest: bool, offset: int, size: int) -> tuple[list, int]:
    db.row_factory = aiosqlite.Row
    source = _LIFE_FROM
    args = [room_id, steward_life_scope(actor, room_id)]
    if category:
        source += " AND c.category=?"
        args.append(category)
    if query:
        source += " AND instr(lower(c.title || ' ' || m.content || ' ' || m.keywords),lower(?))>0"
        args.append(query)
    total = (await (await db.execute("SELECT count(*) " + source, args)).fetchone())[0]
    direction = "ASC" if oldest else "DESC"
    rows = await (await db.execute(
        f"SELECT {_LIFE_COLUMNS} {source} ORDER BY m.source_end_ts {direction},m.id {direction} LIMIT ? OFFSET ?",
        (*args, size, offset),
    )).fetchall()
    return rows, total


async def fetch_steward_life_cards(db, actor: str, room_id: str, *,
                                   ids: Sequence[str] | None = None, active: bool = False) -> list:
    """ids=None 只用于探测是否有记录，避免在空库发起向量查询。"""
    clause = " AND m.archive_state='active'" if active else ""
    params = [room_id, steward_life_scope(actor, room_id)]
    if ids is None:
        clause += " LIMIT 1"
    else:
        clause += " AND m.id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(ids))
    db.row_factory = aiosqlite.Row
    return await (await db.execute(f"SELECT {_LIFE_COLUMNS} {_LIFE_FROM}{clause}", params)).fetchall()


async def edit_steward_life_card(db, row, actor, room_id, *, title, content, scenarios):
    """调用方在同一写事务核过版本。正文变动时立即丢掉旧向量，走共享补算。"""
    mid = row["id"]
    target = (mid, room_id, steward_life_scope(actor, room_id))
    await db.execute("UPDATE steward_life_card SET title=?,revision=revision+1 WHERE id=?", (title, mid))
    if content != row["content"]:
        await db.execute(
            "UPDATE chatroom_memories SET content=?,keywords=?,embedding=NULL,embedding_model='' "
            "WHERE id=? AND room_id=? AND scope=?", (content, scenarios, *target),
        )
        if row["archive_state"] == "active":
            from memory_vectors import record_pending_vector
            await record_pending_vector(db, "chatroom", mid, "content_changed", require_active=True)
    else:
        await db.execute("UPDATE chatroom_memories SET keywords=? WHERE id=? AND room_id=? AND scope=?",
                         (scenarios, *target))


async def delete_steward_life_card(db, actor: str, room_id: str, memory_id: str):
    """删除卡，不改已消费来源的任务状态。"""
    from memory_vectors import clear_pending_vector
    await clear_pending_vector(db, "chatroom", memory_id)
    await db.execute("DELETE FROM steward_life_card WHERE id=?", (memory_id,))
    await db.execute("DELETE FROM chatroom_memories WHERE id=? AND room_id=? AND scope=?",
                     (memory_id, room_id, steward_life_scope(actor, room_id)))


async def insert_actor_memory(
    db,
    actor: str,
    *,
    memory_id: str,
    room_id: str,
    content: str,
    created_at: float,
    source_msg_id: str | None = None,
    keywords: str = "",
    importance: float = 0.5,
    memory_kind: str = "daily",
    embedding: bytes | None = None,
    embedding_model: str = "",
    source_start_ts: float | None = None,
    source_end_ts: float | None = None,
) -> bool:
    """按居民归属原子写入一条个人记忆卡（岚→memories，Lumi→chatroom_memories(connor)，新居民→chatroom_memories(uuid)）。"""
    store, scope = owner_binding(actor)
    if store == "main":
        mem_type = "important" if memory_kind == "long_term" else "daily"
        cursor = await db.execute(
            "INSERT OR IGNORE INTO memories "
            "(id, content, type, keywords, importance, created_at, source_conv, source_msg_id, "
            "source_start_ts, source_end_ts, unresolved, embedding, embedding_model, archive_state) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?,'active')",
            (
                memory_id, content, mem_type, keywords, importance, created_at,
                room_id, source_msg_id, source_start_ts, source_end_ts, embedding, embedding_model,
            ),
        )
        if cursor.rowcount and embedding is None:
            from memory_vectors import record_pending_vector
            await record_pending_vector(db, "main", memory_id, "write_time_unavailable")
        return bool(cursor.rowcount)

    if scope == residents.COMPANION:
        kind = memory_kind if memory_kind in ("daily", "friend", "long_term") else "daily"
        cursor = await db.execute(
            "INSERT OR IGNORE INTO chatroom_memories "
            "(id, room_id, scope, content, keywords, importance, embedding, embedding_model, "
            "source_start_ts, source_end_ts, created_at, unresolved, source_msg_id, memory_kind, "
            "compression_stage, evidence_summary, evidence_detail_level, archive_state) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,0,'','summary','active')",
            (
                memory_id, room_id, residents.COMPANION, content, keywords, importance,
                embedding, embedding_model, source_start_ts, source_end_ts, created_at,
                source_msg_id, kind,
            ),
        )
        if cursor.rowcount and embedding is None:
            from memory_vectors import record_pending_vector
            await record_pending_vector(db, "chatroom", memory_id, "write_time_unavailable")
        return bool(cursor.rowcount)

    return await insert_room_memory(
        db,
        actor,
        memory_id=memory_id,
        room_id=room_id,
        content=content,
        created_at=created_at,
        source_msg_id=source_msg_id,
        keywords=keywords,
        importance=importance,
        memory_kind=memory_kind,
        embedding=embedding,
        embedding_model=embedding_model,
        source_start_ts=source_start_ts,
        source_end_ts=source_end_ts,
    )


async def source_rows(db, store, ids=None, start=None, end=None, page=None, limit=50):
    """按记忆库核对原文的房型、读者和作者，保留系统事件。"""
    store = require_store(store)
    reader = residents.PRIMARY if store == "main" else residents.COMPANION
    residents.require_actor(reader)
    queries, all_args = [], []
    if ids is not None and not ids:
        return ([], 0) if page else []
    for namespace in (('private', 'chatroom') if store == 'main' else ('chatroom',)):
        args = []
        # 旧库无稳定 ID 的消息可由历史搜索回看，但不能作为可保存的原文候选。
        where = ["m.id IS NOT NULL AND m.id != ''"]
        if namespace == 'private':
            where.append(scenes.PRIVATE_HISTORY)
            sql = "SELECT 'private:'||m.id AS id,m.role,m.content,m.created_at,m.conv_id AS window_id FROM messages m"
        else:
            sql = "SELECT 'chatroom:'||m.id AS id,m.sender AS role,m.content,m.created_at,m.room_id AS window_id FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id"
            where.append(scenes.history_filter(reader))
        if ids is not None:
            raw_ids = [v.split(':', 1)[1] for v in ids if v.startswith(namespace + ':')]
            if not raw_ids:
                continue
            where.append("m.id IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(raw_ids))
        else:
            where.append('m.created_at>=? AND m.created_at<=?')
            args.extend([start, end])
        queries.append(sql + ' WHERE ' + ' AND '.join(where))
        all_args.extend(args)
    if not queries:
        return ([], 0) if page else []
    union = ' UNION ALL '.join(queries)
    total = (await (await db.execute(f'SELECT COUNT(*) FROM ({union})', all_args)).fetchone())[0] if page else 0
    sql = f'SELECT * FROM ({union}) ORDER BY created_at,id'
    if page:
        sql += ' LIMIT ? OFFSET ?'
        all_args.extend([limit, (page-1)*limit])
    rows = [dict(row) for row in await (await db.execute(sql, all_args)).fetchall()]
    return (rows, total) if page else rows


CELLAR_EVENT_SOURCE_NAME = "不知归酒窖"


def is_cellar_event_attachments(raw) -> bool:
    """只认酒局开席/散场小结两类系统事件；酒窖模块不可用时一律不认。"""
    try:
        from cellar import is_memory_eligible_cellar_message
    except Exception:
        return False
    return is_memory_eligible_cellar_message(raw)


async def cellar_event_source_ids(db, source_ids) -> set[str]:
    """从带命名空间的来源 ID 中挑出酒局成对事件，其余系统消息仍按原规则排除。"""
    found: set[str] = set()
    for namespace, table, author in (("private", "messages", "role"), ("chatroom", "chatroom_messages", "sender")):
        raw_ids = [v.split(":", 1)[1] for v in source_ids or () if str(v).startswith(namespace + ":")]
        if not raw_ids:
            continue
        rows = await (await db.execute(
            f"SELECT id, attachments FROM {table} WHERE {author}='system' AND id IN (SELECT value FROM json_each(?))",
            (json.dumps(raw_ids),),
        )).fetchall()
        found.update(f"{namespace}:{row[0]}" for row in rows if is_cellar_event_attachments(row[1]))
    return found


async def legacy_source_selection(db, store, requested):
    """旧编辑器不展示系统事件（酒局成对事件除外）；失效或越界的来源不得变成清空操作。"""
    ids = list(dict.fromkeys(value.strip() for value in requested))
    rows = await source_rows(db, store, ids=ids)
    cellar_ids = await cellar_event_source_ids(db, [row["id"] for row in rows if row["role"] == "system"])
    if {row["id"] for row in rows if row["role"] != "system" or row["id"] in cellar_ids} != set(ids):
        raise residents.IdentityError()
    return (ids, rows[0]["created_at"] if rows else None, rows[-1]["created_at"] if rows else None)


def store_select_columns(store: str | None) -> str:
    checked = require_store(store)
    extra = ", type, source_conv" if checked == "main" else ", memory_kind, room_id, scope"
    return _BASE_COLUMNS + extra


def memory_kind_of(row: dict, store: str | None) -> str:
    """统一归一双库的记忆分类（daily / long_term / friend / lan_thought / lumi_thought）。"""
    checked = require_store(store)
    if checked == "main":
        kind = str(row.get("type") or "long_term").strip().lower()
        if kind in {"daily", "digest", "seeky_digest", "seeky_compressed"}:
            return "daily"
        if kind in {"friend", "lan_thought"}:
            return kind
        return "long_term"
    kind = str(row.get("memory_kind") or "long_term").strip().lower()
    if kind in {"daily", "friend", "lumi_thought"}:
        return kind
    return "long_term"


def _parse_keywords(raw) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x or "").strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x or "").strip()]
    except Exception:
        pass
    return [part.strip() for part in text.replace("、", ",").split(",") if part.strip()]


def normalize_memory_row(row, store: str | None) -> dict:
    """把双库记录统一成一致结构，附带是否日历摘要卡的标记。"""
    checked = require_store(store)
    data = dict(row)
    period_kind = str(data.get("period_kind") or "").strip().lower()
    kind = memory_kind_of(data, checked)
    occurred_ts = float(
        data.get("source_end_ts")
        or data.get("source_start_ts")
        or data.get("created_at")
        or 0.0
    )
    return {
        "id": str(data.get("id") or ""),
        "store": checked,
        "content": str(data.get("content") or ""),
        "keywords": _parse_keywords(data.get("keywords")),
        "keywords_raw": str(data.get("keywords") or ""),
        "importance": float(data.get("importance") if data.get("importance") is not None else 0.5),
        "created_at": float(data.get("created_at") or 0.0),
        "source_start_ts": data.get("source_start_ts"),
        "source_end_ts": data.get("source_end_ts"),
        "source_msg_id": data.get("source_msg_id"),
        "source_memory_ids": data.get("source_memory_ids"),
        "source_conv": data.get("source_conv"),
        "period_start_ts": data.get("period_start_ts"),
        "period_end_ts": data.get("period_end_ts"),
        "occurred_ts": occurred_ts,
        "archive_state": str(data.get("archive_state") or "active"),
        "superseded_by": str(data.get("superseded_by") or "").strip(),
        "period_kind": period_kind,
        "is_calendar": period_kind in _CALENDAR_PERIOD_KINDS,
        "memory_kind": kind,
        "compression_stage": int(data.get("compression_stage") or 0),
        "compression_batch_id": str(data.get("compression_batch_id") or ""),
        "unresolved": bool(data.get("unresolved")),
        "embedding": data.get("embedding"),
        "embedding_model": str(data.get("embedding_model") or ""),
    }


async def fetch_memories_by_ids(
    db,
    store: str | None,
    memory_ids: Sequence[str],
    *,
    include_cold: bool = True,
) -> dict[str, dict]:
    """按严格作用域批量读取指定 ID 的记忆（允许读取冷卡作为溯源证据）。"""
    checked = require_store(store)
    clean_ids = list(dict.fromkeys(str(mid or "").strip() for mid in memory_ids if str(mid or "").strip()))
    if not clean_ids:
        return {}
    table, scope_sql = store_table_and_scope(checked)
    cols = store_select_columns(checked)
    placeholders = ",".join("?" for _ in clean_ids)
    arch_sql = "" if include_cold else " AND COALESCE(archive_state,'active')='active'"
    db.row_factory = aiosqlite.Row
    rows = await (await db.execute(
        f"SELECT {cols} FROM {table} WHERE {scope_sql}{arch_sql} AND id IN ({placeholders})",
        tuple(clean_ids),
    )).fetchall()
    return {str(row["id"]): normalize_memory_row(row, checked) for row in rows}


async def fetch_actor_memory_detail(db, actor: str, mem_id: str) -> dict | None:
    """按居民归属读取单条记忆卡的溯源详情（含来源窗口与原始消息 ID，允许读冷卡）。"""
    pid = str(actor or "").strip().lower()
    if pid not in residents.LEGACY_IDS:
        return None
    store_name, _scope = owner_binding(pid)
    table, scope_sql = store_table_and_scope(store_name)
    has_tbl = await (await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    )).fetchone()
    if not has_tbl:
        return None
    cols = {r[1] for r in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()}
    archive_expr = "archive_state" if "archive_state" in cols else "'active' AS archive_state"
    msg_id_expr = "source_msg_id" if "source_msg_id" in cols else "'' AS source_msg_id"
    memory_ids_expr = "source_memory_ids" if "source_memory_ids" in cols else "NULL AS source_memory_ids"
    start_expr = "source_start_ts" if "source_start_ts" in cols else "NULL AS source_start_ts"
    end_expr = "source_end_ts" if "source_end_ts" in cols else "NULL AS source_end_ts"
    if store_name == "main":
        type_expr = "type" if "type" in cols else "'' AS type"
        conv_expr = "source_conv" if "source_conv" in cols else "'' AS source_conv"
    else:
        type_expr = "scope AS type" if "scope" in cols else "'' AS type"
        conv_expr = "room_id AS source_conv" if "room_id" in cols else "'' AS source_conv"
    db.row_factory = aiosqlite.Row
    row = await (await db.execute(
        f"SELECT id, content, {type_expr}, created_at, {archive_expr}, {conv_expr}, "
        f"{msg_id_expr}, {memory_ids_expr}, {start_expr}, {end_expr} "
        f"FROM {table} WHERE {scope_sql} AND id = ?",
        (mem_id,),
    )).fetchone()
    if not row:
        return None
    return {**dict(row), "_store": store_name}


def _before_cursor_sql(before_ts: float | None, before_id: str | None) -> tuple[str, list]:
    """构造按发生时间倒序、ID 倒序的游标翻页过滤子句。"""
    if before_ts is None:
        return "", []
    ts_expr = "COALESCE(source_end_ts,source_start_ts,created_at)"
    if before_id:
        return (
            f" AND ({ts_expr} < ? OR ({ts_expr} = ? AND id < ?))",
            [float(before_ts), float(before_ts), str(before_id)],
        )
    return f" AND {ts_expr} < ?", [float(before_ts)]


async def list_active_memories_for_scan(
    db,
    store: str | None,
    *,
    include_calendar: bool = True,
    limit: int = 500,
    before_ts: float | None = None,
    before_id: str | None = None,
    sample: bool = False,
) -> list[dict]:
    """扫描当前库未冷藏、未被替代的活跃记忆，供历史只读回溯与候选筛选。"""
    checked = require_store(store)
    table, scope_sql = store_table_and_scope(checked)
    cols = store_select_columns(checked)
    cal_sql = "" if include_calendar else " AND COALESCE(period_kind,'') NOT IN ('day','week','month','year')"
    before_sql, params = _before_cursor_sql(before_ts, before_id)
    params.append(max(1, min(int(limit), 2000)))
    db.row_factory = aiosqlite.Row
    order = "RANDOM()" if sample else "COALESCE(source_end_ts,source_start_ts,created_at) DESC, id DESC"
    rows = await (await db.execute(
        f"SELECT {cols} FROM {table} "
        f"WHERE {scope_sql} AND COALESCE(archive_state,'active')='active' "
        f"AND COALESCE(superseded_by,'')=''{cal_sql}{before_sql} "
        f"ORDER BY {order} LIMIT ?",
        tuple(params),
    )).fetchall()
    return [normalize_memory_row(row, checked) for row in rows]


async def has_active_memories_before(
    db,
    store: str | None,
    *,
    before_ts: float | None,
    before_id: str | None = None,
    include_calendar: bool = True,
    exclude_ids: Sequence[str] = (),
) -> bool:
    """检查游标之后是否仍有更早的活跃记忆（可排除跨窗口已展示 ID），用于翻页边界判断。"""
    if before_ts is None:
        return False
    checked = require_store(store)
    table, scope_sql = store_table_and_scope(checked)
    cal_sql = "" if include_calendar else " AND COALESCE(period_kind,'') NOT IN ('day','week','month','year')"
    before_sql, params = _before_cursor_sql(before_ts, before_id)
    excl = list(dict.fromkeys(str(x or "").strip() for x in exclude_ids if str(x or "").strip()))
    excl_set = set(excl)
    if not excl_set:
        row = await (await db.execute(
            f"SELECT 1 FROM {table} "
            f"WHERE {scope_sql} AND COALESCE(archive_state,'active')='active' "
            f"AND COALESCE(superseded_by,'')=''{cal_sql}{before_sql} LIMIT 1",
            tuple(params),
        )).fetchone()
        return row is not None
    if len(excl) <= 400:
        ph = ",".join("?" for _ in excl)
        row = await (await db.execute(
            f"SELECT 1 FROM {table} "
            f"WHERE {scope_sql} AND COALESCE(archive_state,'active')='active' "
            f"AND COALESCE(superseded_by,'')=''{cal_sql}{before_sql} AND id NOT IN ({ph}) LIMIT 1",
            (*params, *excl),
        )).fetchone()
        return row is not None
    rows = await (await db.execute(
        f"SELECT id FROM {table} "
        f"WHERE {scope_sql} AND COALESCE(archive_state,'active')='active' "
        f"AND COALESCE(superseded_by,'')=''{cal_sql}{before_sql} "
        "ORDER BY COALESCE(source_end_ts,source_start_ts,created_at) DESC, id DESC LIMIT ?",
        (*params, len(excl) + 1),
    )).fetchall()
    return any(str(r[0]) not in excl_set for r in rows)


async def search_active_memories_literal(
    db,
    store: str | None,
    terms: Sequence[str],
    *,
    limit: int = 80,
    before_ts: float | None = None,
    before_id: str | None = None,
) -> list[dict]:
    """在全库未冷藏活跃记录中按字面子串检索，兜底覆盖 600 条外未被最近窗口囊括的旧卡。"""
    checked = require_store(store)
    clean_terms = [str(t or "").strip() for t in terms if len(str(t or "").strip()) >= 2][:6]
    if not clean_terms:
        return []
    table, scope_sql = store_table_and_scope(checked)
    cols = store_select_columns(checked)
    like_parts: list[str] = []
    params: list = []
    for term in clean_terms:
        esc = "%" + term.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        like_parts.append("(LOWER(content) LIKE ? ESCAPE '!' OR LOWER(COALESCE(keywords,'')) LIKE ? ESCAPE '!')")
        params.extend([esc, esc])
    before_sql, before_params = _before_cursor_sql(before_ts, before_id)
    params.extend(before_params)
    params.append(max(1, min(int(limit), 200)))
    db.row_factory = aiosqlite.Row
    rows = await (await db.execute(
        f"SELECT {cols} FROM {table} "
        f"WHERE {scope_sql} AND COALESCE(archive_state,'active')='active' "
        f"AND COALESCE(superseded_by,'')='' AND ({' OR '.join(like_parts)}){before_sql} "
        "ORDER BY COALESCE(source_end_ts,source_start_ts,created_at) DESC, id DESC LIMIT ?",
        tuple(params),
    )).fetchall()
    return [normalize_memory_row(row, checked) for row in rows]


def topic_applies_to_store(topic: dict, store: str | None) -> bool:
    """判断一条主题配置是否适用于指定记忆库。"""
    checked = require_store(store)
    scope_mode = str(topic.get("scope_mode") or "shared_per_store").strip().lower()
    if scope_mode in ("shared_per_store", "personal"):
        return True
    return scope_mode == checked


async def fetch_surfacing_unresolved(
    db: aiosqlite.Connection,
    store: str | None,
    *,
    opt_cols: Sequence[str] = (),
    max_ts: float | None = None,
    excluded_json: str | None = None,
) -> list[aiosqlite.Row]:
    """按记忆库作用域读取待跟进（unresolved=1）的活跃记忆，支持可选时间截止点。"""
    checked = require_store(store)
    table, scope_sql = store_table_and_scope(checked)
    opt_sql = (", " + ", ".join(opt_cols)) if opt_cols else ""
    if checked == "main":
        select_head = (
            "id, content, type, created_at, keywords, importance, unresolved, "
            "source_start_ts, source_end_ts, source_conv, evidence_summary"
        )
    else:
        select_head = (
            "id, content, scope AS type, created_at, keywords, importance, unresolved, "
            "source_start_ts, source_end_ts, evidence_summary"
        )
    conds = [scope_sql, "unresolved = 1", "COALESCE(archive_state,'active')='active'"]
    params: list = []
    if max_ts is not None:
        conds.append("COALESCE(source_end_ts, source_start_ts, created_at) <= ?")
        params.append(float(max_ts))
    if excluded_json is not None:
        conds.append("id NOT IN (SELECT value FROM json_each(?))")
        params.append(excluded_json)
    limit = 10 if max_ts is not None else 2
    db.row_factory = aiosqlite.Row
    cur = await db.execute(
        f"SELECT {select_head}{opt_sql} FROM {table} "
        f"WHERE {' AND '.join(conds)} "
        f"ORDER BY created_at DESC LIMIT {limit}",
        tuple(params),
    )
    return list(await cur.fetchall())


async def fetch_surfacing_recent(
    db: aiosqlite.Connection,
    store: str | None,
    *,
    opt_cols: Sequence[str] = (),
    lower_ts: float,
    max_ts: float | None = None,
    excluded_json: str | None = None,
    limit: int = 16,
    has_memory_kind: bool = False,
) -> list[aiosqlite.Row]:
    """按记忆库作用域读取指定时间窗口内的近期活跃记忆（排除想法卡），支持可选时间截止点。"""
    checked = require_store(store)
    table, scope_sql = store_table_and_scope(checked)
    opt_sql = (", " + ", ".join(opt_cols)) if opt_cols else ""
    if checked == "main":
        select_head = (
            "id, content, type, created_at, source_start_ts, source_end_ts, "
            "source_conv, evidence_summary"
        )
    else:
        select_head = (
            "id, content, scope AS type, created_at, source_start_ts, source_end_ts, "
            "evidence_summary"
        )
    conds = [scope_sql, "COALESCE(archive_state,'active')='active'"]
    params: list = []
    if checked == "main":
        conds.append("LOWER(type)!='lan_thought'")
    elif has_memory_kind:
        conds.append("COALESCE(memory_kind,'long_term')!='lumi_thought'")
    conds.append("COALESCE(source_end_ts, source_start_ts, created_at) > ?")
    params.append(float(lower_ts))
    if max_ts is not None:
        conds.append("COALESCE(source_end_ts, source_start_ts, created_at) <= ?")
        params.append(float(max_ts))
    if excluded_json is not None:
        conds.append("id NOT IN (SELECT value FROM json_each(?))")
        params.append(excluded_json)
    params.append(max(1, int(limit)))
    db.row_factory = aiosqlite.Row
    cur = await db.execute(
        f"SELECT {select_head}{opt_sql} FROM {table} "
        f"WHERE {' AND '.join(conds)} "
        "ORDER BY COALESCE(source_end_ts, source_start_ts, created_at) DESC LIMIT ?",
        tuple(params),
    )
    return list(await cur.fetchall())
