"""书稿的素材边界：每部作品读哪些聊天原文、挂哪一个记忆库、原文编号怎样回到聊天窗口。

《河》沿用岚的主私聊与岚在场的群聊；《记忆星云》只读 Lumi 自己的各个单聊窗口里知与 Lumi 的发言，
不读群聊、系统消息和其他居民的单聊。记忆一律经由 memory_store 的作用域读取。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any
from urllib.parse import quote

import memory_store
import resident_scenes as scenes
import residents
from narrative.store import table_exists
from narrative.works import NarrativeWork


def extract_media_transcript(msg: dict[str, Any]) -> str:
    """将语音/视频转写合并进消息正文（若尚未包含）。"""
    content = str(msg.get("content") or "").strip()
    att_raw = msg.get("attachments")
    if not att_raw or msg.get("role") != "user":
        return content
    try:
        atts = json.loads(att_raw) if isinstance(att_raw, str) else (att_raw or [])
    except Exception:
        atts = []
    if not isinstance(atts, list):
        return content
    prefixes = []
    for att in atts:
        if not isinstance(att, dict):
            continue
        transcript = str(att.get("transcript") or "").strip()
        if not transcript:
            continue
        if att.get("type") == "voice" and "[语音消息]" not in content:
            prefixes.append(f"[语音消息] {transcript}")
        elif att.get("type") == "video_clip" and "[视频通话]" not in content:
            prefixes.append(f"[视频通话] {transcript}")
    if prefixes:
        joined = "\n".join(prefixes)
        return f"{joined}\n{content}".strip() if content else joined
    return content


async def _dict_rows(db, sql: str, args) -> list[dict[str, Any]]:
    """不依赖调用方设置的 row_factory，统一返回字典。"""
    cursor = await db.execute(sql, args)
    names = [col[0] for col in cursor.description]
    return [dict(zip(names, row)) for row in await cursor.fetchall()]


def _range_sql(column: str, after_ts: float, up_to_ts: float | None) -> tuple[str, list[Any]]:
    sql = f" AND {column} > ?"
    args: list[Any] = [after_ts]
    if up_to_ts is not None:
        sql += f" AND {column} <= ?"
        args.append(up_to_ts)
    return sql, args


class Batch(list):
    """一次查询的结果；truncated_at 是因条数上限截断时最后一条的时间（这一刻及之后的原文不完整）。"""
    truncated_at: float | None = None


def _note_truncation(batch: Batch, rows: list[dict[str, Any]], limit: int, newest: bool) -> None:
    if newest or len(rows) < limit or not rows:
        return
    last = float(rows[-1].get("created_at") or 0)
    batch.truncated_at = last if batch.truncated_at is None else min(batch.truncated_at, last)


async def _fetch_main_and_group(db, work: NarrativeWork, after_ts: float, up_to_ts: float | None,
                                limit: int, newest: bool, rooms: set[str] | None) -> Batch:
    """《河》：主私聊 + 岚在场的群聊（选材范围与改造前一致）。"""
    order = "DESC" if newest else "ASC"
    collected = Batch()
    if await table_exists(db, "messages"):
        where, args = _range_sql("created_at", after_ts, up_to_ts)
        rows = await _dict_rows(
            db,
            "SELECT id, conv_id, role, content, attachments, created_at FROM messages "
            f"WHERE role IN ('user','assistant'){where} ORDER BY created_at {order}, id {order} LIMIT ?",
            (*args, limit),
        )
        _note_truncation(collected, rows, limit, newest)
        for d in rows:
            d["_source"] = "private"
            d["_source_id"] = f"private:{d['id']}"
            d["content"] = extract_media_transcript(d)
            collected.append(d)
    if await table_exists(db, "chatroom_messages") and await table_exists(db, "chatroom_rooms"):
        where, args = _range_sql("m.created_at", after_ts, up_to_ts)
        rows = await _dict_rows(
            db,
            "SELECT m.id, m.room_id, m.sender, m.content, m.created_at FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id "
            f"WHERE {scenes.history_filter(work.actor, scenes.GROUP)} AND m.sender != 'system'{where} "
            f"ORDER BY m.created_at {order}, m.id {order} LIMIT ?",
            (*args, limit),
        )
        _note_truncation(collected, rows, limit, newest)
        for d in rows:
            scenes.require_known_author(d["sender"])
            d["role"] = "assistant" if residents.is_self(d["sender"], work.actor) else "user"
            d["_source"] = "group"
            d["_source_id"] = f"chatroom:{d['id']}"
            d["attachments"] = None
            collected.append(d)
    return collected


async def _fetch_own_direct_rooms(db, work: NarrativeWork, after_ts: float, up_to_ts: float | None,
                                  limit: int, newest: bool, rooms: set[str] | None) -> Batch:
    """《记忆星云》：作者本人的各个单聊窗口里，只取知与作者本人的发言。rooms 只用于补写指定窗口。"""
    output = Batch()
    if not (await table_exists(db, "chatroom_messages") and await table_exists(db, "chatroom_rooms")):
        return output
    order = "DESC" if newest else "ASC"
    mine = await scenes.direct_room_filter(db, work.actor)
    where, args = _range_sql("m.created_at", after_ts, up_to_ts)
    if rooms:
        marks = ",".join("?" for _ in rooms)
        where += f" AND m.room_id IN ({marks})"
        args += sorted(rooms)
    cols = {r[1] for r in await (await db.execute("PRAGMA table_info(chatroom_messages)")).fetchall()}
    att_col = "m.attachments" if "attachments" in cols else "NULL AS attachments"
    rows = await _dict_rows(
        db,
        f"SELECT m.id, m.room_id, m.sender, m.content, {att_col}, m.created_at FROM chatroom_messages m "
        "JOIN chatroom_rooms r ON r.id = m.room_id "
        f"WHERE {mine} AND {scenes.history_filter(work.actor, scenes.DIRECT)} "
        f"AND m.sender IN (?, ?){where} ORDER BY m.created_at {order}, m.id {order} LIMIT ?",
        (scenes.OWNER, work.actor, *args, limit),
    )
    _note_truncation(output, rows, limit, newest)
    for d in rows:
        scenes.require_known_author(d["sender"])
        d["role"] = "assistant" if residents.is_self(d["sender"], work.actor) else "user"
        d["_source"] = "private"
        d["_source_id"] = f"chatroom:{d['id']}"
        d["content"] = extract_media_transcript(d)
        d["attachments"] = None
        output.append(d)
    return output


_FETCHERS = {"river": _fetch_main_and_group, "nebula": _fetch_own_direct_rooms}


class SourceReadError(RuntimeError):
    """素材读不出来。不能当成“没有新原文”：调用方应中止本轮，不推进进度、不标记补完。"""


async def _fetch(db, work: NarrativeWork, after_ts: float, up_to_ts: float | None, limit: int, newest: bool,
                 rooms: set[str] | None) -> Batch:
    try:
        return await _FETCHERS[work.id](db, work, after_ts, up_to_ts, limit, newest, rooms)
    except sqlite3.Error as exc:
        raise SourceReadError(f"{work.book_title}读取原文失败：{exc}") from exc

# 《河》的 digest 批次里还有公开酒局的开席/散场小结等原文，沿用改造前“批次原文也算素材”的口径；
# 星云只认自己单聊里的原文，批次里的群聊一律不用。
BATCH_IS_SOURCE = {"river": True, "nebula": False}


def _order_key(item: dict[str, Any]) -> tuple[float, str]:
    return float(item.get("created_at") or 0), str(item.get("_source_id"))


async def fetch_window(db, work: NarrativeWork, *, after_ts: float, up_to_ts: float | None = None,
                       limit: int = 600, rooms: set[str] | None = None) -> tuple[list[dict[str, Any]], float | None]:
    """从旧到新读一段连续的素材：返回 (原文, 截断时刻)。

    任一来源因条数上限被截断时，只返回截断时刻之前的原文，保证这段范围里没有漏读；
    截断时刻为 None 表示 up_to_ts 之前已经读全。
    """
    size = max(1, int(limit))
    while True:
        rows = await _fetch(db, work, float(after_ts or 0), up_to_ts, size, False, rooms)
        rows.sort(key=_order_key)
        boundary = rows.truncated_at
        if boundary is None:
            return list(rows), None
        kept = [m for m in rows if float(m.get("created_at") or 0) < boundary]
        if kept or size >= 100000:
            return kept, boundary
        size *= 4  # 极端情况下上限内全是同一时刻的消息，放宽后再读。


async def fetch_messages(db, work: NarrativeWork, *, after_ts: float, up_to_ts: float | None = None,
                         limit: int = 600, newest: bool = False, rooms: set[str] | None = None) -> list[dict[str, Any]]:
    """按时间读取作品素材原文（结果按时间正序）。默认是连续的一段；newest=True 时取最近的若干条。"""
    if not newest:
        rows, _ = await fetch_window(db, work, after_ts=after_ts, up_to_ts=up_to_ts, limit=limit, rooms=rooms)
        return rows
    rows = await _fetch(db, work, float(after_ts or 0), up_to_ts, max(1, int(limit)), True, rooms)
    rows.sort(key=_order_key)
    return list(rows[-max(1, int(limit)):])


def memory_store_of(work: NarrativeWork) -> str:
    return memory_store.owner_binding(work.actor)[0]


async def linked_memories(db, work: NarrativeWork, ids: list[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    found = await memory_store.fetch_memories_by_ids(db, memory_store_of(work), ids)
    output = []
    for mid in ids:
        row = found.get(str(mid))
        if not row:
            output.append({"id": mid, "missing": True})
            continue
        output.append({
            "id": row["id"],
            "content": row["content"],
            "type": row["memory_kind"],
            "created_at": row["created_at"],
            "archive_state": row["archive_state"],
        })
    return output


async def known_memory_ids(db, work: NarrativeWork, ids: list[str]) -> set[str]:
    found = await memory_store.fetch_memories_by_ids(db, memory_store_of(work), ids)
    return set(found)


async def memories_in_range(db, work: NarrativeWork, start_ts: float, end_ts: float,
                            limit: int = 40) -> list[dict[str, Any]]:
    """找回这段原文前后整理出的原子记忆，供补续写时挂接编号。"""
    rows = await memory_store.list_active_memories_for_scan(
        db, memory_store_of(work), before_ts=float(end_ts) + 3600, limit=300,
    )
    floor = float(start_ts) - 3600
    picked = [r for r in rows if float(r.get("occurred_ts") or 0) >= floor]
    picked.reverse()
    return [{"id": r["id"], "content": r["content"], "type": r["memory_kind"]} for r in picked[-limit:]]


async def search_memories(db, work: NarrativeWork, q: str) -> list[dict[str, Any]]:
    rows = await memory_store.search_active_memories_literal(db, memory_store_of(work), [q], limit=30)
    return [{
        "id": r["id"], "content": r["content"][:300], "type": r["memory_kind"],
        "importance": r["importance"], "created_at": r["created_at"], "archive_state": r["archive_state"],
    } for r in rows]


async def resolve_source_links(db, refs: list[str]) -> list[dict]:
    """把 private:/chatroom: 原文编号解析为可跳转链接与摘要，测试最小库缺表时安全降级。"""
    if not refs:
        return []
    private_ids, chatroom_ids = [], []
    for ref in refs:
        text = str(ref or "").strip()
        if text.startswith("private:") and len(text) > len("private:"):
            private_ids.append(text.split(":", 1)[1])
        elif text.startswith("chatroom:") and len(text) > len("chatroom:"):
            chatroom_ids.append(text.split(":", 1)[1])

    resolved: dict[str, dict] = {}
    if private_ids and await table_exists(db, "messages"):
        placeholders = ",".join("?" for _ in private_ids)
        try:
            if await table_exists(db, "conversations"):
                sql = ("SELECT m.id, m.conv_id, m.role, m.content, m.created_at, COALESCE(c.title, '') AS window_title "
                       "FROM messages m LEFT JOIN conversations c ON c.id = m.conv_id "
                       f"WHERE m.id IN ({placeholders})")
            else:
                sql = ("SELECT id, conv_id, role, content, created_at, '' AS window_title "
                       f"FROM messages WHERE id IN ({placeholders})")
            for d in await _dict_rows(db, sql, private_ids):
                conv_id, msg_id = str(d.get("conv_id") or ""), str(d.get("id") or "")
                href = f"/chat?conv={quote(conv_id)}&msg={quote(msg_id)}" if conv_id and msg_id else ""
                resolved[f"private:{msg_id}"] = {
                    "ref": f"private:{msg_id}", "kind": "private", "window_id": conv_id,
                    "window_title": d.get("window_title") or "私聊", "msg_id": msg_id,
                    "sender": d.get("role") or "",
                    "snippet": str(d.get("content") or "").strip().replace("\n", " ")[:120],
                    "created_at": d.get("created_at") or 0, "href": href, "available": bool(href),
                }
        except sqlite3.OperationalError:
            pass
    if chatroom_ids and await table_exists(db, "chatroom_messages"):
        placeholders = ",".join("?" for _ in chatroom_ids)
        try:
            if await table_exists(db, "chatroom_rooms"):
                sql = ("SELECT m.id, m.room_id, m.sender, m.content, m.created_at, COALESCE(r.title, '') AS window_title, "
                       "COALESCE(r.type, '') AS room_type "
                       "FROM chatroom_messages m LEFT JOIN chatroom_rooms r ON r.id = m.room_id "
                       f"WHERE m.id IN ({placeholders})")
            else:
                sql = ("SELECT id, room_id, sender, content, created_at, '' AS window_title, '' AS room_type "
                       f"FROM chatroom_messages WHERE id IN ({placeholders})")
            for d in await _dict_rows(db, sql, chatroom_ids):
                room_id, msg_id = str(d.get("room_id") or ""), str(d.get("id") or "")
                href = f"/chatroom?room={quote(room_id)}&msg={quote(msg_id)}" if room_id and msg_id else ""
                fallback = "私聊" if d.get("room_type") == scenes.DIRECT else "群聊"
                resolved[f"chatroom:{msg_id}"] = {
                    "ref": f"chatroom:{msg_id}", "kind": "chatroom", "window_id": room_id,
                    "window_title": d.get("window_title") or fallback, "msg_id": msg_id,
                    "sender": d.get("sender") or "",
                    "snippet": str(d.get("content") or "").strip().replace("\n", " ")[:120],
                    "created_at": d.get("created_at") or 0, "href": href, "available": bool(href),
                }
        except sqlite3.OperationalError:
            pass

    links = []
    for ref in refs:
        text = str(ref or "").strip()
        if not text:
            continue
        if text in resolved:
            links.append(resolved[text])
            continue
        kind, msg_id = (text.split(":", 1) if text.startswith(("private:", "chatroom:")) else ("note", ""))
        links.append({"ref": text, "kind": kind, "window_id": "", "window_title": "", "msg_id": msg_id,
                      "sender": "", "snippet": "", "created_at": 0, "href": "", "available": False})
    return links
