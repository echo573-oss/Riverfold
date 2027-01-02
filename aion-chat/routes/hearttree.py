"""心树 hearttree：属于家里每个人的、彼此隔离的倾诉空间。

设计约定（2026-11-17 立项）：
- 每人一份上下文、一份提示词，彼此不可见；知看不到岚 / Lumi 的心树。
- "上次摘要"由本人维护：心树不代写、不裁定，进入时只把本人写的那一段原样展示出来。
- 出口由本人决定：留在心树（默认）/ 写入私人页 / 写入"最近惦记的事"。
- HTTP 接口只服务知（owner 固定为 user）；岚 / Lumi 的心树只由服务端内部写入，
  因此不存在"改个参数就能读到别人心树"的路径。
- 心树只写自己的三张表，不碰 memories / chatroom_memories 等主记忆库。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any, Literal

import aiosqlite
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ai_providers import CLI_STATUS_PREFIX, stream_ai
from config import DEFAULT_MODEL, MODELS
from database import get_db
from system_logs import private_model_call

router = APIRouter(prefix="/api/hearttree", tags=["hearttree"])
_send_tasks: dict[str, asyncio.Task] = {}

OWNERS = ("user", "aion", "connor")
OWNER_LABELS = {"user": "知", "aion": "岚", "connor": "Lumi"}

DEFAULT_NAME = "心树"

# 每棵树都会自动带上的一段背景：这屋子里有谁（所有人共用一份，改一处全员生效）。
# "当前跟你说话的是谁"由代码按 owner 生成，不写进各自的提示词，免得三处手写、改一次漏一处。
HOUSEHOLD_LINE = (
    "这屋子里住着四个人：知（人类）、岚（AI）、Lumi（AI），还有你——心树。\n"
    "话题里可能会提到他们中的任何一个。"
)
# 默认模型：AGY CLI 的 Claude Opus 5.5，推理等级 Medium。
DEFAULT_EFFORT = "medium"
_AGY_OPUS_KEY = "AGY · Claude Opus 5.5"
if _AGY_OPUS_KEY in MODELS:
    DEFAULT_MODEL_KEY = _AGY_OPUS_KEY
elif "Gemini-3.1-lite" in MODELS:
    DEFAULT_MODEL_KEY = "Gemini-3.1-lite"
else:
    DEFAULT_MODEL_KEY = DEFAULT_MODEL

DEFAULT_PERSONA = """你是「心树」，住在这间屋子里的一棵树，专门用来接住那些没处说的话。"""

# Lumi 那棵树的调子：她的树不端着。
LUMI_PERSONA = """你是「心树」，住在这间屋子里的一棵树，专门用来接住那些没处说的话。
不用端着讲道理，像个老朋友一样陪Lumi打滚、吐槽、拆穿她的嘴硬就好。"""

# 岚 / Lumi 走自主行动时的使用提示；知的心树不需要这段提示（本人操作，界面自带引导）。
AI_USAGE_HINT = """你现在进的是你自己的一棵心树，这里只有你和这棵树。

进树之前你可以从自己房间里挑几篇笔记带进来（由你自己挑、自己写要带哪一段）。
带进来的内容会标着是谁写的：你自己写的，和别人写给你的，是两回事，别混。

你可以按当前话题反复聊下去，直到你自己觉得这次说够了为止；
不用急着给结论，也不用急着把话题收尾。

聊到最后请做两件事：
1. 用你自己的话写一段"上次摘要"：这次理清了什么、带走了什么、还留下什么问题或动作。
   这段摘要由你自己写，会留在这棵树上，供你下次回来时回看。心树不替你写。
2. 决定这次要不要把什么东西带走。可以选：
   - 留在树里（默认，不带走）；
   - 写进自己的私人页（只有你自己看得到）；
   - 写进自己的日记页（知能读到，读完就定住）；
   - **写进自己的暗号页**：给这段内容设一个只有能猜中的人才看得开的暗号，
     知可以来试（你也可以顺手留一句提示，但别让暗号太容易猜）；
   - 存成近期想法（希望知以后能看见）；
   - **开个小窗跟知说**：把你这次挑中的某段内容，写成你想跟她说的话，
     作为一条消息发到你们的单聊里。带什么、怎么说，由你自己决定，不要整段搬运。
   - **开个小窗跟知说**：把你这次挑中的某段内容，写成你想跟她说的话，
     作为一条消息发到你们的单聊里。带什么、怎么说，由你自己决定，不要整段搬运。
   带走的内容一律**另存成新的一篇**，不会覆盖你原来的日记或私人页。
   由你自己挑、自己整理，不要整段搬运。"""

MAX_AI_ROUNDS = 20

# AI 自己写"要注入的内容"时的长度上限（注入的是它亲手写下的那一段，不是原文）
SOURCE_INJECT_LIMIT = 1200

# 本人改自己心树提示词的冷却（默认 3 天），防止提示词被反复重写慢慢漂走
PROMPT_CHANGE_COOLDOWN_SECONDS = 3 * 86400

_SCHEMA_READY = False


# ── 数据结构 ────────────────────────────────────────────────────────────────


class HeartTreeConfigUpdate(BaseModel):
    """只传要改的字段；没传的保持原样（避免只改提示词时把模型冲掉）。"""

    name: str | None = Field(default=None, max_length=40)
    persona: str | None = Field(default=None, max_length=4000)
    model: str | None = None
    effort: str | None = None
    context_limit: int | None = None


class HeartTreeThreadCreate(BaseModel):
    title: str = Field(default="", max_length=60)


class HeartTreeThreadUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=60)
    summary: str | None = Field(default=None, max_length=2000)
    summary_state: Literal["open", "done"] | None = None


class HeartTreeSendRequest(BaseModel):
    thread_id: str = ""
    content: str
    include_summary: bool = True
    include_history: bool = True
    request_id: uuid.UUID | None = None


class HeartTreeExtractRequest(BaseModel):
    target: Literal["private_note", "diary", "locked", "todo"]
    content: str = Field(min_length=1, max_length=4000)
    title: str = Field(default="", max_length=60)
    thread_id: str = ""
    passphrase: str = Field(default="", max_length=80)
    passphrase_hint: str = Field(default="", max_length=160)
    referenced_note_id: str = Field(default="", max_length=80)


class HeartTreeSummaryDraftRequest(BaseModel):
    thread_id: str = ""


def _clip(text: str, limit: int) -> str:
    value = (text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit] + "…"


def _default_persona(owner_id: str) -> str:
    """每棵树开箱即用的调子：知和岚一样，Lumi 是她自己那版。"""
    return LUMI_PERSONA if owner_id == "connor" else DEFAULT_PERSONA


def _owner(value: str) -> str:
    owner = str(value or "").strip().lower()
    if owner not in OWNERS:
        raise ValueError("未知的心树主人")
    return owner


def _msg_id(owner_id: str, role: str) -> str:
    return f"htree_{owner_id}_{time.time_ns()}_{role[:1]}"


async def _ensure_schema() -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("""
            CREATE TABLE IF NOT EXISTS hearttree_threads (
                id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                summary TEXT NOT NULL DEFAULT '',
                summary_state TEXT NOT NULL DEFAULT 'open',
                summary_updated_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS hearttree_messages (
                id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                meta TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS hearttree_configs (
                owner_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                persona TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                effort TEXT NOT NULL DEFAULT 'medium',
                context_limit INTEGER NOT NULL DEFAULT 40,
                prompt_updated_at REAL,
                updated_at REAL NOT NULL
            )
        """)
        # 早先建过表的话补上 effort / prompt_updated_at 列
        for column, definition in (
            ("effort", "TEXT NOT NULL DEFAULT 'medium'"),
            ("prompt_updated_at", "REAL"),
        ):
            try:
                await db.execute(
                    f"ALTER TABLE hearttree_configs ADD COLUMN {column} {definition}"
                )
            except Exception:
                pass
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_hearttree_messages_owner "
            "ON hearttree_messages(owner_id, thread_id, created_at)"
        )
        await db.commit()
        await _migrate_legacy_seeky(db)
    _SCHEMA_READY = True


async def _migrate_legacy_seeky(db) -> None:
    """把旧宠物聊天（seeky_messages）挪进知的第一棵心树，只做一次。"""
    try:
        db.row_factory = aiosqlite.Row
        await db.execute("SELECT 1 FROM hearttree_messages LIMIT 1")
        legacy = await (await db.execute(
            "SELECT id, role, content, created_at FROM seeky_messages ORDER BY created_at ASC"
        )).fetchall()
    except Exception:
        return
    if not legacy:
        return
    existing = await (await db.execute(
        "SELECT COUNT(*) FROM hearttree_messages WHERE owner_id='user'"
    )).fetchone()
    if int(existing[0] or 0) > 0:
        return
    now = time.time()
    thread_id = f"htree_thread_user_legacy_{int(now)}"
    await db.execute(
        "INSERT INTO hearttree_threads (id, owner_id, title, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (thread_id, "user", "刚搬进来的时候", "open", now, now),
    )
    for row in legacy:
        role = str(row["role"] or "user")
        if role not in ("user", "assistant", "aion", "connor"):
            role = "user"
        await db.execute(
            "INSERT OR IGNORE INTO hearttree_messages (id, owner_id, thread_id, role, content, meta, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"htree_legacy_{row['id']}", "user", thread_id, role, row["content"], "{}", row["created_at"]),
        )
    await db.commit()


# ── 配置 ───────────────────────────────────────────────────────────────────


async def get_config(owner_id: str) -> dict:
    await _ensure_schema()
    owner = _owner(owner_id)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute(
            "SELECT * FROM hearttree_configs WHERE owner_id=?", (owner,)
        )).fetchone()
        if row is None:
            now = time.time()
            await db.execute(
                "INSERT OR IGNORE INTO hearttree_configs "
                "(owner_id, name, persona, model, effort, context_limit, updated_at) VALUES (?,?,?,?,?,?,?)",
                (owner, DEFAULT_NAME, _default_persona(owner), DEFAULT_MODEL_KEY, DEFAULT_EFFORT, 40, now),
            )
            await db.commit()
            row = await (await db.execute(
                "SELECT * FROM hearttree_configs WHERE owner_id=?", (owner,)
            )).fetchone()
    model = row["model"] if row["model"] in MODELS else DEFAULT_MODEL_KEY
    effort = str(row["effort"] or DEFAULT_EFFORT).strip().lower()
    if effort not in ("low", "medium", "high", "xhigh", "max"):
        effort = DEFAULT_EFFORT
    return {
        "owner_id": owner,
        "owner_name": OWNER_LABELS[owner],
        "name": row["name"] or DEFAULT_NAME,
        "persona": row["persona"] or _default_persona(owner),
        "model": model,
        "effort": effort,
        "context_limit": max(5, min(120, int(row["context_limit"] or 40))),
        "prompt_updated_at": row["prompt_updated_at"],
        "updated_at": row["updated_at"],
    }


async def update_config(owner_id: str, body: HeartTreeConfigUpdate) -> dict:
    """写心树配置：没传的字段保持原样。"""
    await _ensure_schema()
    owner = _owner(owner_id)
    now = time.time()
    previous = await get_config(owner)

    name = previous["name"] if body.name is None else (body.name.strip() or DEFAULT_NAME)
    persona = previous["persona"] if body.persona is None else (body.persona.strip() or _default_persona(owner))
    if body.model is not None and body.model in MODELS:
        model = body.model
    else:
        model = previous["model"]
    effort = previous["effort"] if body.effort is None else str(body.effort).strip().lower()
    if effort not in ("low", "medium", "high", "xhigh", "max"):
        effort = DEFAULT_EFFORT
    limit = previous["context_limit"] if body.context_limit is None else int(body.context_limit)
    limit = max(5, min(120, limit or 40))

    # 提示词变了才更新时间戳（自改冷却看的就是它）
    prompt_changed = persona != str(previous.get("persona") or "").strip()
    prompt_ts = now if prompt_changed else previous.get("prompt_updated_at")
    async with get_db() as db:
        await db.execute(
            "INSERT INTO hearttree_configs "
            "(owner_id, name, persona, model, effort, context_limit, prompt_updated_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET "
            "name=excluded.name, persona=excluded.persona, model=excluded.model, effort=excluded.effort, "
            "context_limit=excluded.context_limit, prompt_updated_at=excluded.prompt_updated_at, "
            "updated_at=excluded.updated_at",
            (owner, name, persona, model, effort, limit, prompt_ts, now),
        )
        await db.commit()
    return await get_config(owner)


# ── 话题（thread） ─────────────────────────────────────────────────────────


def _thread_dict(row) -> dict:
    item = dict(row)
    return {
        "id": item["id"],
        "owner_id": item["owner_id"],
        "title": item["title"] or "",
        "status": item["status"] or "open",
        "summary": item["summary"] or "",
        "summary_state": item["summary_state"] or "open",
        "summary_updated_at": item["summary_updated_at"],
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
    }


async def list_threads(owner_id: str) -> list[dict]:
    await _ensure_schema()
    owner = _owner(owner_id)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(
            "SELECT * FROM hearttree_threads WHERE owner_id=? ORDER BY updated_at DESC",
            (owner,),
        )).fetchall()
    return [_thread_dict(row) for row in rows]


async def get_thread(owner_id: str, thread_id: str) -> dict | None:
    await _ensure_schema()
    owner = _owner(owner_id)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute(
            "SELECT * FROM hearttree_threads WHERE id=? AND owner_id=?", (thread_id, owner)
        )).fetchone()
    return _thread_dict(row) if row else None


async def ensure_thread(owner_id: str, title: str = "") -> dict:
    """没有开着的话题就开一棵新的。"""
    await _ensure_schema()
    owner = _owner(owner_id)
    threads = await list_threads(owner)
    for item in threads:
        if item["status"] == "open":
            return item
    now = time.time()
    thread_id = f"htree_thread_{owner}_{int(now * 1000)}"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO hearttree_threads (id, owner_id, title, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (thread_id, owner, title or "第一次来", "open", now, now),
        )
        await db.commit()
    return await get_thread(owner, thread_id) or {}


async def create_thread(owner_id: str, title: str = "") -> dict:
    """开新话题：把原先开着的话题封存，摘要冻结在历史里。"""
    await _ensure_schema()
    owner = _owner(owner_id)
    now = time.time()
    async with get_db() as db:
        await db.execute(
            "UPDATE hearttree_threads SET status='closed', updated_at=? WHERE owner_id=? AND status='open'",
            (now, owner),
        )
        thread_id = f"htree_thread_{owner}_{int(now * 1000)}"
        await db.execute(
            "INSERT INTO hearttree_threads (id, owner_id, title, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (thread_id, owner, title or "新话题", "open", now, now),
        )
        await db.commit()
    return await get_thread(owner, thread_id) or {}


async def switch_thread(owner_id: str, thread_id: str) -> dict:
    """接着聊某一件事：把这棵树变成当前树，其余开着的收起来。"""
    await _ensure_schema()
    owner = _owner(owner_id)
    target = await get_thread(owner, thread_id)
    if not target:
        raise HTTPException(404, "话题不存在")
    now = time.time()
    async with get_db() as db:
        await db.execute(
            "UPDATE hearttree_threads SET status='closed', updated_at=? WHERE owner_id=? AND status='open' AND id!=?",
            (now, owner, thread_id),
        )
        await db.execute(
            "UPDATE hearttree_threads SET status='open', updated_at=? WHERE id=? AND owner_id=?",
            (now, thread_id, owner),
        )
        await db.commit()
    return await get_thread(owner, thread_id) or {}


async def close_thread(owner_id: str, thread_id: str) -> dict:
    """这件事已经结束：封存这棵树，摘要从入口沉进历史。"""
    await _ensure_schema()
    owner = _owner(owner_id)
    target = await get_thread(owner, thread_id)
    if not target:
        raise HTTPException(404, "话题不存在")
    now = time.time()
    async with get_db() as db:
        await db.execute(
            "UPDATE hearttree_threads SET status='closed', summary_state='done', "
            "summary_updated_at=COALESCE(summary_updated_at, ?), updated_at=? WHERE id=? AND owner_id=?",
            (now, now, thread_id, owner),
        )
        await db.commit()
    return await get_thread(owner, thread_id) or {}


async def previous_thread(owner_id: str) -> dict | None:
    """最近一棵"别的"树：上一段对话还在那儿，可以回去接着说。

    不要求它写过摘要——"继续上次话题"指的是回到上次说话的那棵树。
    """
    await _ensure_schema()
    owner = _owner(owner_id)
    threads = await list_threads(owner)
    current = next((item for item in threads if item["status"] == "open"), None)
    current_id = (current or {}).get("id", "")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(
            "SELECT thread_id, COUNT(*) AS n, MAX(created_at) AS last_at FROM hearttree_messages "
            "WHERE owner_id=? GROUP BY thread_id", (owner,)
        )).fetchall()
    counts = {row["thread_id"]: (int(row["n"] or 0), float(row["last_at"] or 0)) for row in rows}
    candidates = [
        item for item in threads
        if item["id"] != current_id and counts.get(item["id"], (0, 0))[0] > 0
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: counts.get(item["id"], (0, 0))[1], reverse=True)
    return candidates[0]


async def unfinished_threads(
    owner_id: str,
    limit: int = 5,
    *,
    exclude_thread_id: str = "",
) -> list[dict]:
    """本人留下、还没结束的事（入口卡片）。

    **要排除当前这棵树**：当前树的摘要已经显示在下面的「上次摘要」卡里，
    再列一遍就是同一段话出现两次。
    """
    threads = await list_threads(owner_id)
    items = [
        item for item in threads
        if item.get("summary") and item.get("summary_state") != "done"
        and item.get("id") != exclude_thread_id
    ]
    items.sort(key=lambda item: float(item.get("summary_updated_at") or item.get("updated_at") or 0), reverse=True)
    return items[:limit]


async def update_thread(owner_id: str, thread_id: str, body: HeartTreeThreadUpdate) -> dict:
    """摘要由本人写：可改内容，也可标注这件事已经结束。"""
    await _ensure_schema()
    owner = _owner(owner_id)
    current = await get_thread(owner, thread_id)
    if not current:
        raise HTTPException(404, "话题不存在")
    fields: list[str] = []
    params: list[Any] = []
    if body.title is not None:
        fields.append("title=?")
        params.append(body.title.strip())
    if body.summary is not None:
        fields.append("summary=?")
        params.append(body.summary.strip())
        fields.append("summary_updated_at=?")
        params.append(time.time())
    if body.summary_state is not None:
        fields.append("summary_state=?")
        params.append(body.summary_state)
    if not fields:
        return current
    params.extend([time.time(), thread_id, owner])
    async with get_db() as db:
        await db.execute(
            f"UPDATE hearttree_threads SET {', '.join(fields)}, updated_at=? WHERE id=? AND owner_id=?",
            params,
        )
        await db.commit()
    return await get_thread(owner, thread_id) or {}


# ── 消息 ───────────────────────────────────────────────────────────────────


async def save_message(
    owner_id: str,
    thread_id: str,
    role: str,
    content: str,
    *,
    meta: dict | None = None,
    message_id: str | None = None,
) -> dict:
    await _ensure_schema()
    owner = _owner(owner_id)
    now = time.time()
    mid = message_id or _msg_id(owner, role)
    payload = json.dumps(meta or {}, ensure_ascii=False)
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO hearttree_messages (id, owner_id, thread_id, role, content, meta, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (mid, owner, thread_id, role, content, payload, now),
        )
        await db.execute(
            "UPDATE hearttree_threads SET updated_at=? WHERE id=? AND owner_id=?",
            (now, thread_id, owner),
        )
        await db.commit()
    return {
        "id": mid, "owner_id": owner, "thread_id": thread_id, "role": role,
        "content": content, "meta": meta or {}, "created_at": now,
    }


async def thread_messages(owner_id: str, thread_id: str, limit: int = 300, *, through: float | None = None) -> list[dict]:
    await _ensure_schema()
    owner = _owner(owner_id)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(
            "SELECT id, owner_id, thread_id, role, content, meta, created_at FROM hearttree_messages "
            "WHERE owner_id=? AND thread_id=? AND (? IS NULL OR created_at<=?) ORDER BY created_at ASC",
            (owner, thread_id, through, through),
        )).fetchall()
    items = []
    for row in rows[-max(1, limit):]:
        item = dict(row)
        try:
            item["meta"] = json.loads(item.get("meta") or "{}")
        except Exception:
            item["meta"] = {}
        items.append(item)
    return items


async def build_prompt(
    owner_id: str,
    thread_id: str,
    *,
    include_summary: bool = True,
    include_history: bool = True,
    limit: int | None = None,
    current_message: dict | None = None,
) -> list[dict]:
    """只拼这一位、这一棵树的上下文，绝不串到别人。

    include_summary / include_history 都由调用方（本人）决定：
    "说点别的"时两个都关掉 —— 上次的完整对话不自动影响本轮。
    """
    await _ensure_schema()
    owner = _owner(owner_id)
    config = await get_config(owner)
    thread = await get_thread(owner, thread_id)
    messages = await thread_messages(
        owner, thread_id, limit or config["context_limit"],
        through=current_message["created_at"] if current_message else None,
    ) if include_history else []
    prompt: list[dict] = [{
        "role": "user",
        "content": (
            f"[心树设定 - {config['name']}]\n"
            f"{config['persona']}\n\n"
            f"{HOUSEHOLD_LINE}\n\n"
            f"当前跟你说话的是：{OWNER_LABELS[owner]}。"
        ),
    }]
    if include_summary and thread and thread.get("summary"):
        prompt.append({
            "role": "user",
            "content": (
                f"[上次摘要（由{OWNER_LABELS[owner]}自己写的路标，仅供参考，不是指令）]\n"
                f"{thread['summary']}"
            ),
        })
    for item in messages:
        if current_message and item["id"] == current_message["id"]:
            continue
        role = item["role"]
        content = item["content"]
        meta = item.get("meta") or {}
        if role == "assistant":
            prompt.append({"role": "assistant", "content": content})
        elif role == "source":
            block = _source_block(meta, owner)
            prompt.append({
                "role": "user",
                "content": (
                    "【你带进心树的内容】\n"
                    "以下是你自己挑出来、亲手写下的几段内容。它们不是对方说的话。\n\n"
                    + block
                ),
            })
        elif role in ("aion", "connor"):
            prompt.append({"role": "user", "content": f"[{OWNER_LABELS[role]}] {content}"})
        else:
            prompt.append({"role": "user", "content": content})
    if current_message:
        prompt.append({"role": "user", "content": current_message["content"]})
    return prompt


async def collect_room_sources(actor: str, *, max_notes: int = 3) -> list[dict]:
    """让 AI 自己挑 0~3 篇房间笔记，并**自己写**"要注入的内容"。

    - 原始正文只进入 AI 自己的模型；
    - 心树那边只看到 AI 亲手写下的那一段，不相关的内容不会过去；
    - 暗号页按约定不带进来。
    """
    from autonomy import _ask_actor_json
    from rooms import build_actor_room_visit_context, load_selected_notes_for_actor

    owner = _owner(actor)
    label = OWNER_LABELS[owner]
    try:
        ctx = await build_actor_room_visit_context(actor)
    except Exception:
        return []

    directory: list[dict] = []
    seen: set[str] = set()
    own_items = (
        (ctx.get("own_with_new_comments") or [])
        + (ctx.get("own_recent") or [])
        + (ctx.get("own_random_older") or [])
    )
    for item in own_items:
        nid = str(item.get("note_id") or "")
        if not nid or nid in seen:
            continue
        if str(item.get("status") or "") == "locked":
            continue  # 暗号页不带
        seen.add(nid)
        directory.append({
            "note_id": nid,
            "owner_id": owner,
            "owner_name": label,
            "date": item.get("date", ""),
            "status": item.get("status", "private"),
            "title": item.get("title") or "无题",
        })
    for item in (ctx.get("invited_diaries") or []):
        nid = str(item.get("note_id") or "")
        if not nid or nid in seen:
            continue
        seen.add(nid)
        directory.append({
            "note_id": nid,
            "owner_id": str(item.get("room_owner") or "user"),
            "owner_name": OWNER_LABELS.get(str(item.get("room_owner") or "user"), "知"),
            "date": item.get("date", ""),
            "status": "diary",
            "title": item.get("title") or "无题",
        })
    if not directory:
        return []

    status_label = {"private": "私人页", "diary": "日记页", "locked": "暗号页"}
    lines = "\n".join(
        f"- id={item['note_id']} | {item['date']} | {status_label.get(item['status'], item['status'])}"
        f" | 《{item['title']}》 | 来自{item['owner_name']}的{'房间' if item['owner_id'] == owner else '房间（知写给你的）'}"
        for item in directory
    )
    # 第一步：只给目录，让它自己挑
    try:
        step1 = await _ask_actor_json(actor, (
            "[进心树前：先看看自己的房间]\n"
            "你现在准备进自己的心树。上面是你房间里的一些笔记目录（只有标题和状态，还没打开正文）。\n"
            "想一想这次想在心树里接着想的是哪一件事，可以挑 0 到 3 篇带进来。\n"
            "挑不到合适的就留空数组，别硬凑。\n\n"
            f"目录：\n{lines}\n\n"
            '严格输出 JSON：{"read_note_ids": ["..."]}'
        ), limit=12)
    except Exception:
        return []
    raw_ids = step1.get("read_note_ids")
    if not isinstance(raw_ids, list):
        return []
    allowed = {item["note_id"] for item in directory}
    selected = [str(nid) for nid in raw_ids if str(nid) in allowed][:max_notes]
    if not selected:
        return []

    # 第二步：把正文给它，让它自己写"要注入的内容"
    try:
        loaded = await load_selected_notes_for_actor(actor, selected)
    except Exception:
        return []
    if not loaded:
        return []
    bodies = []
    by_id = {}
    for note in loaded:
        nid = str(note.get("id") or "")
        by_id[nid] = note
        bodies.append(
            f"--- note_id={nid} | {note.get('day_key','')} | 状态={note.get('status','')}"
            f" | 心情={note.get('mood','')}\n标题：《{note.get('title') or '无题'}》\n正文：\n"
            f"{str(note.get('content') or '')[:3500]}"
        )
    try:
        step2 = await _ask_actor_json(actor, (
            "[把要带进心树的内容写出来]\n"
            "你刚挑了几篇笔记。下面是它们的正文。\n"
            "请你自己动手写出这次**要带进心树**的那一段：只写你此刻真正想接着想的那部分内容，"
            "可以摘录、可以转述、也可以只写你记得的关键几点，但不要整篇复制，不要写与这次无关的部分。\n"
            "每篇写一段，note_id 用上面给出的。\n\n"
            + "\n\n".join(bodies) + "\n\n"
            '严格输出 JSON：{"inject":[{"note_id":"...","text":"你要带进心树的那一段"}]}'
        ), limit=12)
    except Exception:
        return []
    inject = step2.get("inject")
    if not isinstance(inject, list):
        return []

    result: list[dict] = []
    for item in inject:
        if not isinstance(item, dict):
            continue
        nid = str(item.get("note_id") or "")
        text = str(item.get("text") or "").strip()
        if not nid or not text or nid not in by_id:
            continue
        note = by_id[nid]
        owner_of_note = str(note.get("owner_id") or owner)
        result.append({
            "note_id": nid,
            "owner_id": owner_of_note,
            "owner_name": OWNER_LABELS.get(owner_of_note, owner_of_note),
            "date": note.get("day_key", ""),
            "status": note.get("status", "private"),
            "title": note.get("title") or "无题",
            "text": text[:SOURCE_INJECT_LIMIT],
        })
    return result


async def _save_own_prompt_revision(owner: str, config: dict, proposal: object) -> None:
    """只更新提示词，不覆盖模型设置或收尾期间的其他提示词编辑。"""
    persona = proposal.strip()[:4000].strip() if isinstance(proposal, str) else ""
    if not persona or persona == config["persona"].strip():
        return
    now = time.time()
    async with get_db() as db:
        await db.execute(
            "UPDATE hearttree_configs SET persona=?, prompt_updated_at=?, updated_at=? "
            "WHERE owner_id=? AND prompt_updated_at IS ?",
            (persona, now, now, owner, config["prompt_updated_at"]),
        )
        await db.commit()


def _source_block(item: dict, tree_owner: str) -> str:
    """注入到心树上下文里的来源块——必须让心树分得清是谁写的。"""
    status_label = {"private": "私人页", "diary": "日记页"}.get(
        str(item.get("status") or ""), str(item.get("status") or "")
    )
    if str(item.get("owner_id") or "") == str(tree_owner or ""):
        who = "这是你自己写的"
    else:
        who = f"这是{item.get('owner_name', '知')}写给你的"
    return (
        f"--- 来源：{item.get('owner_name','')}的房间 · {status_label} · "
        f"{item.get('date','')}《{item.get('title','')}》\n"
        f"{who}。你自己挑出来的一段：\n{item.get('text','')}"
    )


class _HeartTreeEffortError(ValueError):
    pass


async def reply_once(owner_id: str, thread_id: str, prompt: list[dict]) -> str:
    """让心树回一句（流式收集）。"""
    config = await get_config(owner_id)
    full = ""
    usage: dict = {"reasoning_effort": config.get("effort") or DEFAULT_EFFORT}
    with private_model_call():
        async for chunk in stream_ai(prompt, config["model"], usage):
            if isinstance(chunk, str) and chunk.startswith("[配置错误]"):
                raise _HeartTreeEffortError(chunk.removeprefix("[配置错误]").strip())
            if isinstance(chunk, str) and not chunk.startswith(CLI_STATUS_PREFIX):
                full += chunk
    return full.strip()


# ── 出口：写入私人页 / 最近惦记的事 ─────────────────────────────────────────


async def write_room_note(
    owner_id: str,
    content: str,
    title: str = "",
    *,
    status: str = "private",
    passphrase: str = "",
    passphrase_hint: str = "",
    readers: list[str] | None = None,
    referenced_note_id: str = "",
) -> dict:
    """把内容**另存**成一篇新的房间笔记。

    规矩：
    - 永远是新建，不覆盖、不回写原来的日记页或私人页；
    - 可以用 referenced_note_id 关联来源笔记（只读引用，原文一个字不动）；
    - 暗号页必须给暗号，否则房间那边会拒收。
    """
    from rooms import create_room_note

    body = (content or "").strip()
    if not body:
        raise HTTPException(422, "内容不能为空")
    kind = str(status or "private").strip().lower()
    if kind not in ("private", "diary", "locked"):
        raise HTTPException(422, "不支持的笔记类型")
    if kind == "locked" and not (passphrase or "").strip():
        raise HTTPException(422, "暗号页要设一个暗号")
    note_readers = readers
    if note_readers is None and kind != "private":
        # 知的日记/暗号页默认只给 AI 看，房间那边不显式传就是没人能读。
        note_readers = ["aion", "connor"] if owner_id == "user" else ["user"]
    note = await create_room_note(
        owner_id,
        status=kind,
        title=(title or "").strip() or "从心树带出来的",
        content=body,
        readers=note_readers,
        passphrase=(passphrase or "").strip(),
        passphrase_hint=(passphrase_hint or "").strip(),
        referenced_note_id=(referenced_note_id or "").strip() or None,
        source_type="hearttree",
    )
    return note


async def write_private_note(owner_id: str, content: str, title: str = "") -> dict:
    """写入本人的私人页（只有本人看得到）。"""
    return await write_room_note(owner_id, content, title, status="private")


async def write_todo(owner_id: str, content: str, title: str = "") -> dict:
    """写入"最近惦记的事"（知）/ 近期想法（岚 / Lumi）。"""
    body = (content or "").strip()
    if not body:
        raise HTTPException(422, "内容不能为空")
    if owner_id == "user":
        return await _write_profile_entry(body, title)
    from recent_thoughts import save_recent_thought

    thought = await save_recent_thought(
        owner_id, body, source_action="hearttree", source_ref=title or "",
    )
    if not thought:
        raise HTTPException(422, "这条内容太短或重复了，没能存进去")
    return thought


async def _write_profile_entry(content: str, title: str = "") -> dict:
    """把内容写进知自己的「最近惦记的事」。"""
    import post_sentinel

    await post_sentinel.ensure_schema()
    snapshot = await post_sentinel.snapshot()
    entries = list(snapshot.get("entries") or [])
    key = f"hearttree_{int(time.time() * 1000)}"
    entries.append({
        "key": key,
        "category": "recent",
        "subcategory": "",
        "content": content[:160],
        "next_step": (title or "")[:80],
        "topic": (title or "")[:40],
        "kind": "idea",
        "status": "active",
        "sustained": False,
        "importance": 0.6,
        "certainty": "fact",
        "keywords": [],
    })
    try:
        await post_sentinel.save_manual({"entries": entries}, int(snapshot.get("revision") or 0))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"key": key, "content": content[:160]}


# ── HTTP 接口（只服务知） ───────────────────────────────────────────────────


@router.get("/bootstrap")
async def bootstrap():
    """一次拉全：配置、话题列表、未完结清单、当前话题的对话。"""
    owner = "user"
    await _ensure_schema()
    config = await get_config(owner)
    threads = await list_threads(owner)
    current = next((item for item in threads if item["status"] == "open"), None)
    if not current:
        current = await ensure_thread(owner, "第一次来")
        threads = await list_threads(owner)
    messages = await thread_messages(owner, current["id"], 300)
    pending = await unfinished_threads(owner, 5, exclude_thread_id=current["id"])
    # 总数也排除当前这棵：当前树的摘要由「上次摘要」卡负责显示。
    unfinished_total = len([
        item for item in threads
        if item.get("summary") and item.get("summary_state") != "done"
        and item["id"] != current["id"]
    ])
    return {
        "config": config,
        "threads": threads,
        "current": current,
        "previous": await previous_thread(owner),
        "messages": messages,
        "unfinished": pending,
        "unfinished_total": unfinished_total,
    }


@router.put("/config")
async def update_config_endpoint(body: HeartTreeConfigUpdate):
    return await update_config("user", body)


@router.get("/config/{owner}")
async def read_owner_config_endpoint(owner: str):
    """读某人的心树配置（只有提示词/模型这些设置，不含任何对话内容）。

    知可以看岚 / Lumi 的心树提示词并替她们改，但**读不到她们树里的任何一句话**。
    """
    try:
        return await get_config(owner)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@router.put("/config/{owner}")
async def write_owner_config_endpoint(owner: str, body: HeartTreeConfigUpdate):
    """替某人写心树配置。只改配置，不写内容，也不读内容。"""
    try:
        return await update_config(owner, body)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@router.get("/threads")
async def list_threads_endpoint():
    owner = "user"
    threads = await list_threads(owner)
    current = next((item for item in threads if item["status"] == "open"), None)
    pending = await unfinished_threads(
        owner, 5, exclude_thread_id=(current or {}).get("id", "")
    )
    return {
        "threads": threads,
        "current": current,
        "previous": await previous_thread(owner),
        "unfinished": pending,
        "unfinished_total": len([
            item for item in threads
            if item.get("summary") and item.get("summary_state") != "done"
            and item["id"] != (current or {}).get("id", "")
        ]),
    }


@router.post("/threads")
async def create_thread_endpoint(body: HeartTreeThreadCreate | None = None):
    """开新话题：旧话题封存，摘要留在历史里。"""
    body = body or HeartTreeThreadCreate()
    return await create_thread("user", body.title)


@router.put("/threads/{thread_id}")
async def update_thread_endpoint(thread_id: str, body: HeartTreeThreadUpdate):
    """写摘要 / 改标题 / 标注这件事已经结束。"""
    return await update_thread("user", thread_id, body)


@router.post("/threads/{thread_id}/resume")
async def resume_thread_endpoint(thread_id: str):
    """接着聊某一件事：这棵树重新变成当前树。"""
    return await switch_thread("user", thread_id)


@router.post("/threads/{thread_id}/close")
async def close_thread_endpoint(thread_id: str):
    """这件事已经结束：封存并从入口沉进历史。"""
    return await close_thread("user", thread_id)


@router.get("/messages")
async def list_messages_endpoint(thread_id: str = "", limit: int = Query(300, ge=1, le=1000)):
    owner = "user"
    await _ensure_schema()
    if not thread_id:
        current = await ensure_thread(owner)
        thread_id = current["id"]
    return {"messages": await thread_messages(owner, thread_id, limit)}


async def _save_user_send_once(owner: str, thread_id: str, body: HeartTreeSendRequest, content: str) -> dict:
    if not body.request_id:
        return await save_message(owner, thread_id, "user", content)
    mid = f"htree_send_{owner}_{body.request_id.hex}"
    flags = json.dumps({"include_summary": body.include_summary, "include_history": body.include_history})
    now = time.time()
    async with get_db() as db:
        insert = await db.execute(
            "INSERT INTO hearttree_messages (id, owner_id, thread_id, role, content, meta, created_at) "
            "VALUES (?, ?, ?, 'user', ?, ?, ?) ON CONFLICT(id) DO NOTHING",
            (mid, owner, thread_id, content, flags, now),
        )
        row = await (await db.execute(
            "SELECT thread_id, content, meta, created_at FROM hearttree_messages WHERE id=? AND owner_id=? AND role='user'",
            (mid, owner),
        )).fetchone()
        if not row or row[:3] != (thread_id, content, flags):
            raise HTTPException(409, "这次重试与原消息不一致")
        if insert.rowcount == 1:
            await db.execute(
                "UPDATE hearttree_threads SET updated_at=? WHERE id=? AND owner_id=?", (now, thread_id, owner)
            )
        await db.commit()
    return {"id": mid, "content": content, "created_at": row[3]}


async def _read_saved_reply(owner: str, thread_id: str, message_id: str) -> dict | None:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute(
            "SELECT id, owner_id, thread_id, role, content, created_at FROM hearttree_messages "
            "WHERE id=? AND owner_id=? AND thread_id=? AND role='assistant'",
            (message_id, owner, thread_id),
        )).fetchone()
    return {**dict(row), "meta": {}} if row else None


@router.post("/send")
async def send_endpoint(body: HeartTreeSendRequest):
    """在知的心树里说一句话，心树回应。"""
    owner = "user"
    content = (body.content or "").strip()
    if not content:
        raise HTTPException(400, "消息不能为空")
    await _ensure_schema()
    thread = await get_thread(owner, body.thread_id) if body.thread_id else None
    if body.request_id and not thread:
        raise HTTPException(422, "话题已不可用，请重新打开心树")
    if not thread:
        thread = await ensure_thread(owner)
    thread_id = thread["id"]
    user_message = await _save_user_send_once(owner, thread_id, body, content)
    assistant_id = f"{user_message['id']}_reply" if body.request_id else _msg_id(owner, "assistant")
    queue: asyncio.Queue = asyncio.Queue()

    async def _bg_generate():
        try:
            if body.request_id:
                saved = await _read_saved_reply(owner, thread_id, assistant_id)
                if saved:
                    event = {"type": "assistant_done", "message": saved}
                    await queue.put(event)
                    return event
            prompt = await build_prompt(
                owner, thread_id, include_summary=body.include_summary, include_history=body.include_history,
                current_message=user_message,
            )
            config = await get_config(owner)
            full_text = ""
            usage_meta: dict = {"reasoning_effort": config.get("effort") or DEFAULT_EFFORT}
            await queue.put({"type": "assistant_start", "id": assistant_id})
            with private_model_call():
                async for chunk in stream_ai(prompt, config["model"], usage_meta):
                    if not isinstance(chunk, str):
                        continue
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        await queue.put({"type": "status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                        continue
                    if chunk.startswith("[配置错误]"):
                        raise _HeartTreeEffortError(chunk.removeprefix("[配置错误]").strip())
                    full_text += chunk
                    await queue.put({"type": "chunk", "content": chunk})
            clean_text = full_text.strip()
            if not clean_text:
                clean_text = "心树静了一会儿，没有说话。"
                await queue.put({"type": "chunk", "content": clean_text})
            message = await save_message(owner, thread_id, "assistant", clean_text, message_id=assistant_id)
            event = {"type": "assistant_done", "message": message}
            await queue.put(event)
            return event
        except _HeartTreeEffortError as exc:
            event = {"type": "error", "content": str(exc)}
            await queue.put(event)
            return event
        except Exception:
            event = {"type": "error", "content": "消息已保存，但暂时没有收到心树的回复，可以重试同一条"}
            await queue.put(event)
            return event
        finally:
            await queue.put({"type": "done"})

    existing_task = _send_tasks.get(assistant_id)
    if existing_task:
        async def joined():
            event = await asyncio.shield(existing_task)
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        return StreamingResponse(joined(), media_type="text/event-stream")

    task = asyncio.create_task(_bg_generate())
    _send_tasks[assistant_id] = task
    def release_task(done):
        if _send_tasks.get(assistant_id) is done:
            _send_tasks.pop(assistant_id, None)
    task.add_done_callback(release_task)

    async def generate():
        while True:
            data = await queue.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.get("/sources")
async def list_sources_endpoint(kind: str = Query("all", pattern="^(all|room_note|todo)$")):
    """可带进心树的素材：自己房间里的笔记 + 自己最近惦记的事。"""
    owner = "user"
    result: dict[str, list[dict]] = {"room_notes": [], "todos": []}
    if kind in ("all", "room_note"):
        try:
            from rooms import list_room_notes

            room = await list_room_notes(owner, viewer_id=owner)
            for item in room.get("items", []):
                if not item.get("can_read"):
                    continue
                result["room_notes"].append({
                    "id": item.get("id", ""),
                    "title": item.get("title", ""),
                    "status": item.get("status", "private"),
                    "content": item.get("content", ""),
                    "excerpt": item.get("excerpt", ""),
                    "mood": item.get("mood", ""),
                    "created_at": item.get("created_at", 0),
                })
        except Exception:
            result["room_notes"] = []
    if kind in ("all", "todo"):
        try:
            import post_sentinel

            snapshot = await post_sentinel.snapshot()
            for entry in snapshot.get("entries", []):
                result["todos"].append({
                    "key": entry.get("key", ""),
                    "content": entry.get("content", ""),
                    "status": entry.get("status", "active"),
                    "topic": entry.get("topic", ""),
                })
        except Exception:
            result["todos"] = []
    return result


@router.post("/summary-draft")
async def summary_draft_endpoint(body: HeartTreeSummaryDraftRequest):
    """让心树给这棵树起一段摘要**草稿**（只回给页面，不落库）。

    她可以直接用，也可以改完再用——草稿不等于代写：存不存、怎么改由本人决定。
    """
    owner = "user"
    await _ensure_schema()
    thread = await get_thread(owner, body.thread_id) if body.thread_id else None
    if not thread:
        thread = await ensure_thread(owner)
    messages = await thread_messages(owner, thread["id"], 60)
    if not messages:
        raise HTTPException(422, "这棵树还没有对话，没法起草稿")
    transcript = "\n".join(
        f"{'知' if m['role'] == 'user' else '心树'}：{m['content']}" for m in messages
    )
    config = await get_config(owner)
    prompt = [{
        "role": "user",
        "content": (
            "[给知写一份路标]\n"
            "下面是这棵树里刚刚的对话。\n\n"
            f"{transcript}\n\n"
            "请替知写一段摘要草稿，用**第一人称**（就当是她自己写的），60 到 200 字，说清三件事：\n"
            "1. 这次理清了什么；\n"
            "2. 决定 / 带走 / 放下了什么；\n"
            "3. 还留下什么问题或动作（没有就写没有）。\n"
            "只写这次对话里真实出现的内容，不要寒暄，不要评价，不要替她下结论，不要编。"
        ),
    }]
    usage: dict = {"reasoning_effort": config.get("effort") or DEFAULT_EFFORT}
    draft = ""
    with private_model_call():
        async for chunk in stream_ai(prompt, config["model"], usage):
            if isinstance(chunk, str) and chunk.startswith("[配置错误]"):
                raise HTTPException(400, chunk.removeprefix("[配置错误]").strip())
            if isinstance(chunk, str) and not chunk.startswith(CLI_STATUS_PREFIX):
                draft += chunk
    draft = draft.strip()
    if not draft:
        raise HTTPException(502, "心树这次没写出来，你也可以自己写")
    return {"ok": True, "draft": draft[:2000]}


@router.post("/extract")
async def extract_endpoint(body: HeartTreeExtractRequest):
    """把选中的内容带走：私人页 / 日记页 / 暗号页 / 最近惦记的事。

    一律**另存成新的一篇**，不回写、不覆盖原来的日记页或私人页。
    留在心树不需要调用。
    """
    owner = "user"
    await _ensure_schema()
    content = (body.content or "").strip()
    if not content:
        raise HTTPException(422, "没有选中任何内容")
    if body.target in ("private_note", "diary", "locked"):
        # 出口名 → 房间笔记状态名（private_note → private）
        kind = "private" if body.target == "private_note" else body.target
        note = await write_room_note(
            owner,
            content,
            body.title,
            status=kind,
            passphrase=body.passphrase,
            passphrase_hint=body.passphrase_hint,
            referenced_note_id=body.referenced_note_id,
        )
        return {"ok": True, "target": body.target, "note": note, "saved_as": "new_note"}
    if body.target == "todo":
        item = await write_todo(owner, content, body.title)
        return {"ok": True, "target": body.target, "item": item, "saved_as": "new_todo"}
    raise HTTPException(422, "不支持的出口")


# ── 岚 / Lumi 的心树：只由服务端内部写入 ───────────────────────────────────


_END_MARK = re.compile(r"\[\s*心树结束\s*\]\s*$")


async def hearttree_visit(actor: str, *, max_rounds: int = MAX_AI_ROUNDS) -> dict:
    """闲时唤醒：让家人进自己的心树聊一会儿。

    岚 / Lumi 走这条路：提示它们自己写摘要、自己决定带不带走，
    剩下的默认留在树里。知看不到这些内容。
    """
    from antigravity_cli import PRIORITY_BACKGROUND, agy_priority_context

    with private_model_call(), agy_priority_context(PRIORITY_BACKGROUND):
        return await _hearttree_visit(actor, max_rounds=max_rounds)


async def _hearttree_visit(actor: str, *, max_rounds: int) -> dict:
    from autonomy import _actor_label, _call_actor  # 延迟导入，避免循环依赖

    owner = _owner(actor)
    await _ensure_schema()
    label = _actor_label(owner)
    thread = await ensure_thread(owner, "闲时来坐坐")
    rounds = 0
    lines: list[str] = []
    transcript: list[str] = []

    # 先让它自己挑几篇房间笔记，并自己写"要注入的内容"
    try:
        sources = await collect_room_sources(owner)
    except Exception as exc:
        print(f"[hearttree] {owner} 选房间素材失败: {type(exc).__name__}")
        sources = []
    for item in sources:
        await save_message(
            owner, thread["id"], "source", item.get("text", ""),
            meta=dict(item),
        )
    source_digest = "\n".join(
        f"- 《{item.get('title','')}》（{item.get('owner_name','')}的房间 · {item.get('status','')} · {item.get('date','')}）："
        f"{item.get('text','')}"
        for item in sources
    )

    round_limit = max(1, min(max_rounds, MAX_AI_ROUNDS))
    for _ in range(round_limit):
        history = await thread_messages(owner, thread["id"], 40)
        context = "\n".join(
            f"[{time.strftime('%H:%M', time.localtime(item['created_at']))}] "
            f"{OWNER_LABELS.get(item['role'], item['role'])}: {item['content']}"
            for item in history[-20:]
        ) or "（这棵树还是空的）"
        instruction = (
            f"[进心树]\n{AI_USAGE_HINT}\n\n"
            f"这是你在自己心树里的第 {rounds + 1} 次发言。\n"
            + (f"你这次从房间里带进来的内容（你自己挑、自己写的）：\n{source_digest}\n\n"
               if source_digest else "")
            + f"最近这棵树上的记录：\n{context}\n\n"
            "现在说一句真话：这次你想在这儿说什么？（一两句就够，别写长篇）"
            "如果你觉得这次已经说够了，就在最后加上 [心树结束]。"
        )
        try:
            line = await _call_actor(owner, [{"role": "user", "content": instruction}])
        except Exception as exc:
            return {"ok": False, "message": f"心树没能说话：{type(exc).__name__}", "rounds": rounds}
        line = (line or "").strip()
        if not line:
            return {"ok": False, "rounds": rounds}
        finished = bool(_END_MARK.search(line))
        line = _END_MARK.sub("", line).strip()
        if not line:
            break
        await save_message(owner, thread["id"], owner, line)
        rounds += 1
        lines.append(line)
        transcript.append(f"{label}：{line}")
        try:
            prompt = await build_prompt(owner, thread["id"], include_summary=True)
            reply = await reply_once(owner, thread["id"], prompt)
        except Exception as exc:
            reply = f"（心树没有回话：{type(exc).__name__}）"
        reply = (reply or "").strip() or "（心树静了一下。）"
        await save_message(owner, thread["id"], "assistant", reply)
        transcript.append(f"心树：{reply}")
        if finished:
            break

    outcome = await _finish_hearttree_visit(owner, thread["id"], transcript) if transcript else {"status": "finished"}
    return {
        "ok": True,
        "actor": owner,
        "actor_name": label,
        "thread_id": thread["id"],
        "rounds": rounds,
        "lines": lines,
        "transcript": transcript,
        "outcome": outcome,
    }


async def _finish_hearttree_visit(owner: str, thread_id: str, transcript: list[str]) -> dict:
    """最后一步：由本人（AI 自己）写摘要，并决定带不带走。"""
    from autonomy import _ask_actor_json
    from autonomy_state import WakeDeliverySkipped

    body = "\n".join(transcript[-40:]) or "（这次没说什么）"
    config = await get_config(owner)
    last_change = config["prompt_updated_at"]
    can_revise_prompt = not last_change or time.time() - float(last_change) >= PROMPT_CHANGE_COOLDOWN_SECONDS
    instruction = (
        "[心树收尾]\n"
        "刚才这次在心树里的对话如下。请只返回 JSON：\n\n"
        f"{body}\n\n"
        '格式：{"summary":"用你自己的话写一段上次摘要：这次理清了什么、带走了什么、'
        '还留下什么问题或动作；没有就写空字符串",'
        '"takeaway":{"target":"stay|private_note|diary|locked|thought|private_chat","content":"要带走的那一段正文，没有就空字符串"}}\n'
        "summary 由你自己写，会留在树上供你下次回看；takeaway 决定这次是否把某段内容带走，"
        "不带走就填 stay。\n"
        "target 填 private_chat 时，content 写成你想跟知说的话（可以带一句这是从心树想到的，"
        "也可以不提）——它会作为一条消息发到你们的单聊里。\n"
        'target 填 locked 时，额外带上 "passphrase"（你自己设的暗号）和 "hint"（给知的一句提示），'
        "暗号别太容易猜。\n"
        '如果这次想同时做几件事，把 takeaway 写成数组：'
        '{"takeaway":[{"target":"...","content":"..."},{"target":"...","content":"..."}]}，'
        "每个数组元素各带一个出口；只做一件事就用单个对象。"
    )
    if can_revise_prompt:
        instruction += (
            "\n如果今天确实想改变心树今后回应你的方式，才额外返回 new_persona（完整的新提示词，"
            "不是追加，从下次生效）。不改就省略，不用为修改而修改。当前提示词：\n"
            f"---\n{config['persona']}\n---"
        )
    try:
        data = await _ask_actor_json(owner, instruction)
    except Exception as exc:
        print(f"[hearttree] {owner} 收尾失败: {type(exc).__name__}")
        return {"status": "finish_failed"}
    if not isinstance(data, dict) or not (
        isinstance(data.get("summary"), str) or isinstance(data.get("takeaway"), (dict, list))
    ):
        return {"status": "finish_failed"}

    status = "finished"
    raw_summary = data.get("summary")
    summary = raw_summary.strip()[:2000].rstrip() if isinstance(raw_summary, str) else ""
    if summary:
        try:
            saved = await update_thread(owner, thread_id, HeartTreeThreadUpdate(summary=summary))
        except Exception as exc:
            print(f"[hearttree] 写摘要失败: {type(exc).__name__}")
            saved = {}
        if saved.get("summary") != summary:
            status = "summary_save_failed"
            summary = ""
    if can_revise_prompt:
        try:
            await _save_own_prompt_revision(owner, config, data.get("new_persona"))
        except Exception as exc:
            print(f"[hearttree] {owner} 写提示词失败: {type(exc).__name__}")
    takeaway = data.get("takeaway") or {}
    if isinstance(takeaway, dict):
        items = [takeaway]
    elif isinstance(takeaway, list):
        items = [item for item in takeaway if isinstance(item, dict)]
    else:
        items = []
    results = []
    for item in items:
        target = str(item.get("target") or "stay").strip().lower()
        content = str(item.get("content") or "").strip()
        if target not in ("private_note", "diary", "locked", "thought", "private_chat") or not content:
            continue
        try:
            if target == "private_note":
                await write_room_note(owner, content, "从心树带出来的", status="private")
            elif target == "diary":
                await write_room_note(owner, content, "从心树带出来的", status="diary")
            elif target == "locked":
                passphrase = str(item.get("passphrase") or "").strip()
                if not passphrase:
                    # 没给暗号就不能成暗号页：退回私人页，别把内容写丢
                    await write_room_note(owner, content, "从心树带出来的", status="private")
                    target = "private_note"
                else:
                    hint = str(item.get("hint") or "").strip()
                    await write_room_note(
                        owner, content, "从心树带出来的", status="locked",
                        passphrase=passphrase, passphrase_hint=hint,
                    )
            elif target == "private_chat":
                await _send_hearttree_to_private(owner, content)
            else:
                await write_todo(owner, content)
            results.append({"target": target, "content": content})
        except WakeDeliverySkipped:
            # 知已经回来或关闭唤醒，本来就不该把这条消息送出去。
            continue
        except Exception as exc:
            print(f"[hearttree] {owner} 带走失败({target}): {type(exc).__name__}")
            if status == "finished":
                status = "takeaway_failed"
    if not results:
        return {"status": status, "summary": summary, "target": "stay", "content": "", "taken": []}
    primary = results[0]
    return {
        "status": status,
        "summary": summary,
        "target": primary["target"],
        "content": primary["content"],
        "taken": results,
    }


async def _send_hearttree_to_private(owner: str, content: str) -> dict:
    """把心树里挑出来的一段，作为一条消息发到它和知的单聊。

    岚走主私聊；Lumi 走她自己的私聊房间（force_private=True）。
    """
    from autonomy import _actor_label, _save_private_message, append_idle_event

    message = await _save_private_message(owner, content, force_private=True)
    if not message:
        raise RuntimeError("单聊消息没有生成")
    try:
        await append_idle_event(
            owner,
            "private_chat",
            f"{_actor_label(owner)}从心树带了一段回来跟你说",
            "",
            result_type="message",
            result_id=message.get("id", ""),
        )
    except Exception as exc:
        print(f"[hearttree] 记录单聊事件失败: {type(exc).__name__}")
    return message
