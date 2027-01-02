"""居民受控只读记忆与原文探索工具（供「寄往以后」、《河》与《记忆星云》共用）。

边界与原则：
- 纯只读：不修改记忆库、聊天记录或书稿。
- 严格遵循居民身份与在场隐私隔离：
  - 主居民（PRIMARY）：可检索主记忆库，展开主私聊（`private:ID`）及本人在场的群聊（`chatroom:ID`）；不得读取他人单聊或不在场期间的群聊。
  - 第二居民（COMPANION）：可检索其聊天室记忆作用域，展开自己的单聊及本人在场的群聊（`chatroom:ID`）；不得读取主私聊、他人单聊或不在场期间的群聊。
- 复用 `active_memory_search.py` 与 `memory_store.py` 的底层检索与作用域校验，不复制召回逻辑。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import aiosqlite

import memory_audience
import memory_store
import residents
import resident_scenes as scenes
from database import get_db

READONLY_MEMORY_TOOLS = frozenset({"search_memory", "open_source"})

_META_TAG_RE = re.compile(r"<meta\b[^>]*>[\s\S]*?</meta\s*>", re.IGNORECASE)
_AI_ROLES = frozenset({"assistant", *residents.LEGACY_IDS})


def clean_chat_text(raw_content: str, *, role: str = "", attachments: Any = None) -> str:
    text = str(raw_content or "")
    if role in _AI_ROLES:
        text = _META_TAG_RE.sub("", text).strip()
    if attachments:
        try:
            from narrative.sources import extract_media_transcript

            merged = extract_media_transcript({"role": role, "content": text, "attachments": attachments})
            if merged:
                text = merged
        except Exception:
            pass
    return text.strip()


def format_local_ts(ts: float | None) -> str:
    if not ts or float(ts) <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _bounded_int(value: Any, default: int, *, low: int = 0, high: int = 20) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(low, min(high, parsed))


def _parse_source_msg_ids(raw: Any, *, default_prefix: str) -> list[str]:
    """兼容单个消息 ID 与 JSON 数组字符串形式的 `source_msg_id`。"""
    text = str(raw or "").strip()
    if not text:
        return []
    items: list[Any]
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            items = parsed if isinstance(parsed, list) else [text]
        except Exception:
            items = [text]
    else:
        items = [text]
    output: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        if s.startswith(("private:", "chatroom:")):
            ref = s
        else:
            ref = f"{default_prefix}:{s}"
        if ref not in output:
            output.append(ref)
    return output


async def expand_single_chat_source(
    db: aiosqlite.Connection,
    *,
    actor_id: str,
    kind: str,
    msg_id: str,
    before_n: int = 5,
    after_n: int = 5,
) -> dict[str, Any]:
    """按 `private:ID` 或 `chatroom:ID` 展开单条聊天原文及前后文，严格校核居民权限与在场记录。"""
    pid = str(actor_id or "").strip().lower()
    before_n = _bounded_int(before_n, 5)
    after_n = _bounded_int(after_n, 5)
    ref = f"{kind}:{msg_id}"

    if kind == "private":
        if pid != residents.PRIMARY:
            return {"ok": False, "ref": ref, "status": "forbidden", "available": False, "reason": "无权读取主私聊原文"}
        anchor = await (await db.execute(
            """
            SELECT m.rowid AS _rowid, m.id, m.conv_id AS window_id, m.role AS sender,
                   m.content, m.attachments, m.created_at, COALESCE(c.title, '') AS window_title
            FROM messages m
            LEFT JOIN conversations c ON c.id = m.conv_id
            WHERE m.id = ? AND m.role IN ('user', 'assistant')
            """,
            (msg_id,),
        )).fetchone()
        if not anchor:
            return {"ok": False, "ref": ref, "status": "not_found", "available": False, "reason": "未在私聊库中找到该消息 ID"}
        prev_rows = list(reversed(await (await db.execute(
            """
            SELECT rowid AS _rowid, id, conv_id AS window_id, role AS sender, content, attachments, created_at
            FROM messages
            WHERE conv_id = ? AND role IN ('user', 'assistant')
              AND (created_at < ? OR (created_at = ? AND rowid < ?))
            ORDER BY created_at DESC, rowid DESC LIMIT ?
            """,
            (anchor["window_id"], anchor["created_at"], anchor["created_at"], anchor["_rowid"], before_n),
        )).fetchall())) if before_n > 0 else []
        next_rows = list(await (await db.execute(
            """
            SELECT rowid AS _rowid, id, conv_id AS window_id, role AS sender, content, attachments, created_at
            FROM messages
            WHERE conv_id = ? AND role IN ('user', 'assistant')
              AND (created_at > ? OR (created_at = ? AND rowid > ?))
            ORDER BY created_at ASC, rowid ASC LIMIT ?
            """,
            (anchor["window_id"], anchor["created_at"], anchor["created_at"], anchor["_rowid"], after_n),
        )).fetchall()) if after_n > 0 else []
    elif kind == "chatroom":
        anchor = await (await db.execute(
            """
            SELECT m.rowid AS _rowid, m.id, m.room_id AS window_id, m.sender,
                   m.content, m.attachments, m.created_at,
                   COALESCE(r.title, '') AS window_title, COALESCE(r.type, '') AS room_type
            FROM chatroom_messages m
            LEFT JOIN chatroom_rooms r ON r.id = m.room_id
            WHERE m.id = ?
            """,
            (msg_id,),
        )).fetchone()
        if not anchor:
            return {"ok": False, "ref": ref, "status": "not_found", "available": False, "reason": "未在聊天室库中找到该消息 ID"}
        # 角色权限隔离：主居民只读自己在场的群聊，第二居民可读自己在场的群聊和自己的单聊；单聊与群聊在场均以成员表为准。
        if anchor["room_type"] == scenes.DIRECT and not await scenes.owns_direct(db, anchor["window_id"], pid):
            return {"ok": False, "ref": ref, "status": "forbidden", "available": False, "reason": "无权读取他人私聊窗口"}
        member_clause = ""
        if await scenes.has_members(db):
            member_clause = f" AND {scenes.history_filter(pid)}"
            visible_anchor = await (await db.execute(
                "SELECT 1 FROM chatroom_messages m JOIN chatroom_rooms r ON r.id = m.room_id "
                f"WHERE m.id = ?{member_clause}",
                (msg_id,),
            )).fetchone()
            if not visible_anchor:
                return {"ok": False, "ref": ref, "status": "forbidden", "available": False, "reason": "无权读取不在场期间的聊天室消息"}
        prev_rows = list(reversed(await (await db.execute(
            f"""
            SELECT m.rowid AS _rowid, m.id, m.room_id AS window_id, m.sender, m.content, m.attachments, m.created_at
            FROM chatroom_messages m
            JOIN chatroom_rooms r ON r.id = m.room_id
            WHERE m.room_id = ? AND m.sender IN ('user', ?, ?){member_clause}
              AND (m.created_at < ? OR (m.created_at = ? AND m.rowid < ?))
            ORDER BY m.created_at DESC, m.rowid DESC LIMIT ?
            """,
            (
                anchor["window_id"], residents.PRIMARY, residents.COMPANION,
                anchor["created_at"], anchor["created_at"], anchor["_rowid"], before_n,
            ),
        )).fetchall())) if before_n > 0 else []
        next_rows = list(await (await db.execute(
            f"""
            SELECT m.rowid AS _rowid, m.id, m.room_id AS window_id, m.sender, m.content, m.attachments, m.created_at
            FROM chatroom_messages m
            JOIN chatroom_rooms r ON r.id = m.room_id
            WHERE m.room_id = ? AND m.sender IN ('user', ?, ?){member_clause}
              AND (m.created_at > ? OR (m.created_at = ? AND m.rowid > ?))
            ORDER BY m.created_at ASC, m.rowid ASC LIMIT ?
            """,
            (
                anchor["window_id"], residents.PRIMARY, residents.COMPANION,
                anchor["created_at"], anchor["created_at"], anchor["_rowid"], after_n,
            ),
        )).fetchall()) if after_n > 0 else []
    else:
        return {"ok": False, "ref": ref, "status": "unsupported", "available": False, "reason": f"不支持的来源类型：{kind}"}

    ordered = [*prev_rows, anchor, *next_rows]
    messages = [
        {
            "source_id": f"{kind}:{r['id']}",
            "sender": r["sender"],
            "time": format_local_ts(r["created_at"]),
            "content": clean_chat_text(r["content"], role=str(r["sender"] or ""), attachments=r["attachments"]),
            "is_anchor": str(r["id"]) == str(anchor["id"]),
        }
        for r in ordered
    ]
    return {
        "ok": True,
        "ref": ref,
        "status": "resolved",
        "available": True,
        "kind": kind,
        "window_id": anchor["window_id"],
        "window_title": anchor["window_title"] or ("私聊" if kind == "private" else "聊天室"),
        "messages": messages,
    }


async def expand_memory_source(
    db: aiosqlite.Connection,
    *,
    actor_id: str,
    mem_id: str,
    before_n: int = 3,
    after_n: int = 3,
) -> dict[str, Any]:
    """按 `mem_id` 读取本人记忆卡详情，并按权限展开其溯源聊天原文。"""
    pid = str(actor_id or "").strip().lower()
    if pid not in residents.LEGACY_IDS:
        return {"ok": False, "id": mem_id, "status": "forbidden", "available": False, "reason": "当前成员无独立记忆库"}

    d = await memory_store.fetch_actor_memory_detail(db, pid, mem_id)
    if not d:
        return {"ok": False, "id": mem_id, "status": "not_found", "available": False, "reason": "未找到该记忆记录"}
    if not await memory_audience.can_read_owned_card(db, pid, d):
        return {"ok": False, "id": mem_id, "status": "forbidden", "available": False, "reason": "这张记忆卡含不可见来源"}

    store_name = str(d.get("_store") or "main")
    default_prefix = (
        "chatroom"
        if (store_name == "chatroom" or str(d.get("source_conv") or "").startswith("chatroom:"))
        else "private"
    )
    raw_src_ids = _parse_source_msg_ids(d.get("source_msg_id"), default_prefix=default_prefix)
    if not raw_src_ids:
        try:
            from memory import _resolve_lineage_source_groups

            lineage_scope = "main" if store_name == "main" else residents.COMPANION
            exact_ids, _approx = await _resolve_lineage_source_groups(lineage_scope, d, get_db)
            raw_src_ids.extend(exact_ids[:6])
        except Exception:
            pass

    resolved_segments: list[dict[str, Any]] = []
    for sid in raw_src_ids[:4]:
        if ":" in sid:
            k, mid = sid.split(":", 1)
            seg = await expand_single_chat_source(
                db, actor_id=pid, kind=k, msg_id=mid, before_n=before_n, after_n=after_n
            )
            resolved_segments.append(seg)

    return {
        "ok": True,
        "id": d["id"],
        "status": "resolved",
        "available": True,
        "content": str(d.get("content") or ""),
        "type": str(d.get("type") or ""),
        "archive_state": str(d.get("archive_state") or "active"),
        "created_at": format_local_ts(d.get("created_at")),
        "source_start": format_local_ts(d.get("source_start_ts")),
        "source_end": format_local_ts(d.get("source_end_ts")),
        "source_segments": resolved_segments,
    }


async def search_memory(actor_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """只读搜索本人历史记忆、聊天全文或书房共读（复用 `active_memory_search`）。"""
    from active_memory_search import MAX_QUERY_CHARS, MAX_RESULTS, MemorySearchRequest, search_actor_memories

    pid = str(actor_id or "").strip().lower()
    args = arguments if isinstance(arguments, dict) else {}
    if pid not in residents.LEGACY_IDS:
        return {"ok": False, "error": "当前成员无独立记忆库"}
    query = str(args.get("query") or "").strip()[:MAX_QUERY_CHARS]
    date_text = str(args.get("date") or "").strip()
    range_text = str(args.get("range") or "").strip()
    if not (query or date_text or range_text):
        return {"ok": False, "error": "请填写 query、date 或 range"}
    mode = str(args.get("mode") or "relevant").strip().lower()
    if mode not in ("relevant", "latest", "earliest"):
        mode = "relevant"
    req = MemorySearchRequest(
        query=query,
        mode=mode,  # type: ignore[arg-type]
        date_text=date_text,
        range_text=range_text,
        include_detail=bool(args.get("detail", True)),
        history=bool(args.get("history", False)),
        source_id=str(args.get("open") or "").strip()[:160],
        study=bool(args.get("study", False)),
    )
    results = await search_actor_memories(pid, [req], study_audience=(pid,), verify_owned_sources=True)
    return {
        "ok": True,
        "count": len(results),
        "items": [
            {
                "id": r.memory_id if r.raw.get("history") else f"memory:{r.memory_id}",
                "store": r.store,
                "content": str(r.content or ""),
                "occurred_at": format_local_ts(r.occurred_at),
                "sources": [str(s) for s in (r.sources or [])[:4]],
            }
            for r in results[:MAX_RESULTS]
        ],
        "tip": "如需查看某条记忆或聊天记录的完整上下文，请调用 open_source。",
    }


async def open_source(actor_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """只读查看记忆卡或聊天原文及其前后文（支持 `private:ID` / `chatroom:ID` / `memory:ID`）。"""
    pid = str(actor_id or "").strip().lower()
    args = arguments if isinstance(arguments, dict) else {}
    source_id = str(args.get("source_id") or args.get("id") or "").strip()
    if ":" not in source_id:
        return {"ok": False, "error": "source_id 需为 private:ID / chatroom:ID / memory:ID 格式"}
    kind, raw_id = source_id.split(":", 1)
    kind = kind.strip().lower()
    raw_id = raw_id.strip()
    if not raw_id:
        return {"ok": False, "error": "source_id 缺少具体编号"}
    before_n = _bounded_int(args.get("before_n", 5), 5)
    after_n = _bounded_int(args.get("after_n", 5), 5)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if kind == "memory":
            return await expand_memory_source(
                db, actor_id=pid, mem_id=raw_id, before_n=before_n, after_n=after_n
            )
        return await expand_single_chat_source(
            db, actor_id=pid, kind=kind, msg_id=raw_id, before_n=before_n, after_n=after_n
        )


async def execute_readonly_memory_tool(
    actor_id: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """统一执行受控只读记忆探索工具（`search_memory` / `open_source`）。"""
    name = str(tool_name or "").strip()
    if name == "search_memory":
        return await search_memory(actor_id, arguments)
    if name == "open_source":
        return await open_source(actor_id, arguments)
    return {"ok": False, "error": f"不支持的只读查询工具：{name}"}
