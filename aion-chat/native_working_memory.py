"""原生主聊的临时来源引用。只在同一事件循环中更新，正文每次从当前库重读。"""
from collections import Counter, OrderedDict
from dataclasses import dataclass
import hashlib
import json
import logging
import os

import aiosqlite

from config import MODELS, resolve_model_key
from context_blocks import CTX_MEMORY, context_kind, context_message, is_instruction_message, is_state_message
from session_cache_helpers import memory_entry_fingerprint


# 实验参数，只限制旧条目；不是模型 Token 上限。标题和资料提示另计。
def _positive(name, default):
    try:
        n = int(os.getenv(name, ""))
        return n if n > 0 else default
    except ValueError:
        return default


MAX_ITEMS = _positive("AIONSHOME_WORKING_MEMORY_ITEMS", 16)
MAX_CHARS = _positive("AIONSHOME_WORKING_MEMORY_CHARS", 3200)
_HEADER = "[本次谈话先前想起的经历]\n这些往事不是当前状态，只供自然联想，不必刻意提及。"
_log = logging.getLogger(__name__)
# 普通 HTTP API 接入统一复用本套召回记忆滚动保留机制（vertex 仍以模型项 working_memory 标记为准）
_GENERAL_API_WORKING_MEMORY_PROVIDERS = frozenset({
    "gemini", "siliconflow", "aipro", "custom_openai", "302.ai", "siwc", "deepseek", "minimax", "dtmaas",
})


def _model_uses_working_memory(cfg: dict) -> bool:
    if not isinstance(cfg, dict) or not cfg:
        return False
    if cfg.get("working_memory") is False:
        return False
    if cfg.get("working_memory") is True:
        return True
    return str(cfg.get("provider") or "") in _GENERAL_API_WORKING_MEMORY_PROVIDERS


@dataclass
class _Window:
    reply: tuple = ()
    refs: tuple = ()
    signature: tuple = ()
    pending: tuple = ()
    candidate: tuple = ()
    completed: bool = False


_windows = OrderedDict()


def clear(kind=None, window_id=None):
    for key in list(_windows):
        if kind is None or key[:2] == (kind, window_id):
            _windows.pop(key, None)


def _key(meta):
    if not isinstance(meta, dict):
        return ("private", None, "aion")
    lab_wid = meta.get("_lab_window_id")
    if lab_wid:
        caller_role = str(meta.get("_lab_caller_role") or "candidate_model").strip()
        # 代聊 Agent 绝不访问被测人格的记忆与工作记忆状态
        if caller_role == "auto_agent":
            return ("lab", None, None)
        persona_id = str(meta.get("_lab_persona_id") or "").strip().lower() or None
        return ("lab", f"{lab_wid}:{caller_role}", persona_id)
    room = meta.get("_room_log") or {}
    if room:
        return ("room", room.get("room_id"), room.get("actor"))
    return ("private", meta.get("_conv_id"), "aion")


def _enabled():
    from capabilities import is_capability_enabled
    return is_capability_enabled("native_working_memory") and is_capability_enabled("prompt_cache_layout")


def _digest(text):
    return hashlib.sha256(str(text).encode()).digest()


def begin_room(meta, model_key, toc, whisper):
    begin(meta, model_key, toc.get("timeline_messages"), toc.get("recalled_memories", ()),
          toc.get("surfaced_memories", ()), whisper=whisper)


def begin(meta, model_key, timeline, recalled, surfaced, *, whisper=False, reset=False):
    """主聊与测试窗口入口登记本次候选 ID 和展示指纹；不持有请求、正文或召回对象。"""
    key = _key(meta)
    raw_key = str(model_key or "").strip()
    cfg = MODELS.get(raw_key)
    if cfg is None and raw_key.startswith("AGY · "):
        cfg = MODELS.get(resolve_model_key(raw_key))
    cfg = cfg or {}
    if not (all(key) and _model_uses_working_memory(cfg) and _enabled() and timeline and meta.get("_turn_id")):
        _windows.pop(key, None)
        return
    from memory import format_recalled_memories_for_prompt
    window = _windows.pop(key, _Window())
    reason = ""
    if window.reply:
        mid, digest = window.reply
        sender = "assistant" if key[0] in ("private", "lab") else key[2]
        if reset or not any(m.get("id") == mid and m.get("sender") == sender
                            and _digest(m.get("content")) == digest for m in timeline):
            reason = "history_changed"
            window = _Window()
    selected = tuple((str(m["id"]), memory_entry_fingerprint(format_recalled_memories_for_prompt([m])))
                     for m in recalled if m.get("id"))
    background = tuple(str(m["id"]) for m in surfaced if m.get("id"))
    window.pending = (id(meta), meta["_turn_id"], selected, background, whisper, reason)
    window.candidate = ()
    window.completed = False
    _windows[key] = window
    if len(_windows) > 128:
        _windows.popitem(last=False)


def _current(meta):
    from system_logs import is_private_model_call

    if is_private_model_call() or not meta or meta.get("_parent_log_id") or meta.get("_ephemeral_session"):
        return None
    w = _windows.get(_key(meta))
    if w and w.pending[:2] == (id(meta), meta.get("_turn_id")):
        return w


async def _snapshot(key, ids):
    from database import get_db
    kind, scope, actor = key
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN")
        if kind == "lab":
            raw_wid = str(scope or "").split(":", 1)[0]
            row = await (await db.execute(
                "SELECT persona_id, config_snapshot FROM persona_lab_windows WHERE id=?",
                (raw_wid,),
            )).fetchone()
            if not row or row["persona_id"] != actor or actor not in ("aion", "connor"):
                return (), {}
            try:
                snap = json.loads(row["config_snapshot"] or "{}")
            except Exception:
                snap = {}
            recall_allowed = 1 if snap.get("include_memory_recall", True) else 0
            if not recall_allowed:
                return (), {}
            audience = ("lab", 1)
        else:
            sql = ("SELECT 'private',include_group_messages FROM conversations WHERE id=?"
                   if kind == "private" else "SELECT type,include_cross_messages FROM chatroom_rooms WHERE id=?")
            audience = await (await db.execute(sql, (scope,))).fetchone()
            allowed = {"private"} if kind == "private" else {"group"}
            if kind == "room" and actor == "connor":
                import resident_scenes as scenes
                if audience and audience[0] == scenes.DIRECT and not await scenes.owns_direct(db, scope, actor):
                    return (), {}
                allowed.add("connor_1v1")
            if not audience or actor not in ("aion", "connor") or audience[0] not in allowed:
                return (), {}
        if not ids:
            return tuple(audience), {}
        # 与两个召回库的 active / 人格范围一致，不带向量和来源原文。
        source = ("type, source_conv AS origin FROM memories WHERE "
                  if actor == "aion" else
                  "memory_kind, scope AS type, room_id AS origin FROM chatroom_memories WHERE scope='connor' AND ")
        rows = await (await db.execute(
            "SELECT id,content,created_at,source_start_ts,source_end_ts,thought_edit_times," + source +
            "COALESCE(archive_state,'active')='active' AND id IN (" + ",".join("?" for _ in ids) + ")", ids
        )).fetchall()
        return tuple(audience), {r["id"]: dict(r) for r in rows}


async def prepare(messages, meta):
    """在已有布局上只插入一个资料块。查询失败或代次过时就不带旧项。"""
    w = _current(meta)
    if not w or not _enabled() or w.candidate:
        return messages, {}
    from memory import format_recalled_memories_for_prompt, worldbook_anchor_memory_ids
    from memory_ranking import dedupe_memories

    key = _key(meta)
    ticket = w.pending
    _, _, selected, background, whisper, reason = ticket
    removed = Counter()
    if reason:
        removed[reason] += 1
    instructions = "\n".join(m["content"] for m in messages if is_instruction_message(m))
    sent = {memory_entry_fingerprint(line) for m in messages if context_kind(m) == CTX_MEMORY
            for line in m.get("_recalled_memory_entries", ()) if line and line in m["content"]}
    fresh = tuple(mid for mid, fp in selected if fp in sent)
    ids = tuple(dict.fromkeys(w.refs + fresh + background))
    try:
        audience, rows = await _snapshot(key, ids)
    except Exception:
        _log.warning("工作记忆复核失败，本轮只用原上下文", exc_info=True)
        audience, rows = (), {}
    if _current(meta) is not w or w.pending is not ticket or w.candidate or not _enabled():
        return messages, {}
    signature = (audience, whisper, _digest(instructions))
    old = w.refs
    if not audience:
        removed["unverified"] += len(old) or 1
        old = fresh = w.refs = ()
    elif w.signature and w.signature != signature:
        removed["context_changed"] += len(old)
        old = w.refs = ()
    excluded = worldbook_anchor_memory_ids(instructions)
    existing = [rows[k] for k in fresh + background if k in rows]
    candidates = []
    for mid in reversed(old):
        m = rows.get(mid)
        if not m or not m["content"] or mid in excluded:
            removed["unavailable"] += 1
        elif not audience[1] and m["origin"] not in (key[1], "chatroom:" + key[1]):
            removed["visibility"] += 1
        elif mid in fresh or mid in background:
            removed["current"] += 1
        else:
            candidates.append(m)
    unique = dedupe_memories(candidates, existing=existing)
    if len(unique) < len(candidates):
        removed["duplicate"] += len(candidates) - len(unique)
    kept, lines, left = [], [], MAX_CHARS
    for row in unique:
        line = format_recalled_memories_for_prompt([row])
        if len(kept) >= MAX_ITEMS or len(line) + 1 > left:
            removed["budget"] += 1
            continue
        kept.append(row["id"])
        lines.append(line)
        left -= len(line) + 1
    lines.reverse()
    chars = 0
    if lines:
        block = context_message(CTX_MEMORY, _HEADER + "\n" + "\n".join(lines))
        pos = next((i for i, m in enumerate(messages) if m.get("_recalled_memory_entries")
                    or is_state_message(m)), len(messages))
        if any("_timeline_sender" in m for m in messages[:pos]) and not any(
                "_timeline_sender" in m for m in messages[pos:]):
            messages = [*messages[:pos], block, *messages[pos:]]
            chars = len(block["content"])
        else:
            removed["layout"] += len(lines)
            lines, kept = [], []
    w.candidate = (signature, tuple(dict.fromkeys((*reversed(kept), *fresh))))
    return messages, {"working_memory": {"count": len(lines), "chars": chars,
                                         "entries": lines, "removed": dict(removed)}}


async def still_current(meta, entries):
    """媒体准备与日志发布可能耗时。只在携带旧项时，发出前再批量复核这一小组。"""
    w = _current(meta)
    if not w or not w.candidate or not _enabled():
        return False
    if not entries:
        return True
    from memory import format_recalled_memories_for_prompt
    signature, refs = w.candidate
    ids = refs[:len(entries)]
    key = _key(meta)
    try:
        audience, rows = await _snapshot(key, ids)
    except Exception:
        return False
    return (_current(meta) is w and _enabled() and audience == signature[0]
            and all(mid in rows and (audience[1] or rows[mid]["origin"] in (key[1], "chatroom:" + key[1]))
                    and format_recalled_memories_for_prompt([rows[mid]]) == line
                    for mid, line in zip(ids, entries, strict=True)))


def completed(meta):
    w = _current(meta)
    if w and w.candidate:
        w.completed = True


def commit(meta, reply):
    """只有正常结束且真实落库的主回复能推进会话；较旧请求不能回写。"""
    w = _current(meta)
    if w and w.completed and reply and _enabled():
        w.signature, w.refs = w.candidate
        w.reply = ((meta.get("_room_log") or meta).get("msg_id") or meta.get("_msg_id"), _digest(reply))
        w.pending = w.candidate = ()
        w.completed = False
