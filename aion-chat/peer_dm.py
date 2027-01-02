"""岚与 Lumi 的双人会话；闭门正文只在本次任务内存里流转。"""

import residents
import resident_scenes as scenes
import asyncio
import contextvars
import json
import logging
import sqlite3
import time
import uuid
from contextlib import aclosing
from datetime import datetime

from database import get_db

MAX_TURNS = 20 * 2
RECENT_LIMIT = 30
RECALL_TOP_K = 5
SHARING_HINT = "背景里带入了你和知的私聊原文，供你理解。请自行把握这次要和对方分享的内容和尺度。"
CLOSED_MEMORY_WARNING = "**不带回＝离开后失去这段记忆**"
DECLINE_TAKEAWAY = "我知道出去就忘，仍然不带回。"
_running = None
_start_lock = asyncio.Lock()
log = logging.getLogger(__name__)


async def init_storage(db):
    await db.execute("""
        CREATE TABLE IF NOT EXISTS peer_dm_exchanges (
            id TEXT PRIMARY KEY, opener TEXT NOT NULL,
            mode TEXT NOT NULL DEFAULT 'pending' CHECK (mode IN ('pending','open','closed')),
            sign TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'running' CHECK (state IN ('running','done','failed','interrupted')),
            messages_json TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            CHECK (mode = 'open' OR messages_json = '[]')
        )
    """)
    await db.execute("UPDATE peer_dm_exchanges SET state='interrupted' WHERE state='running'")


def _other(actor):
    return residents.other(actor)


def _line(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


async def list_exchanges(before=None, limit=12):
    async with get_db() as db:
        query = "SELECT id,opener,mode,sign,state,messages_json,created_at FROM peer_dm_exchanges"
        where = " WHERE created_at < ?" if before is not None else ""
        args = (before, limit + 1) if before is not None else (limit + 1,)
        rows = await db.execute_fetchall(query + where + " ORDER BY created_at DESC LIMIT ?", args)
    return {
        "items": [
            {
                "id": id_, "opener": opener, "mode": mode, "sign": sign, "state": state,
                "messages": json.loads(messages) if mode == "open" else [],
                "created_at": created_at,
            }
            for id_, opener, mode, sign, state, messages, created_at in rows[:limit]
        ],
        "next_before": rows[limit - 1][-1] if len(rows) > limit else None,
    }


async def open_timeline_rows(db, since_ts=None, until_ts=None, limit=None, exclude_id=None):
    """只查询开门正文，时间过滤发生在合并时间线截取前。"""
    filters = ["p.mode='open'"]
    values = []
    if exclude_id is not None:
        filters.append("p.id != ?")
        values.append(exclude_id)
    for bound, op in ((since_ts, ">="), (until_ts, "<=")):
        if bound is not None:
            filters.append(f"m.value ->> '$.created_at' {op} ?")
            values.append(bound)
    sql = """
        SELECT m.value ->> '$.id' AS id, m.value ->> '$.sender' AS sender,
               m.value ->> '$.content' AS content, m.value ->> '$.created_at' AS created_at,
               '[]' AS attachments, p.rowid AS _timeline_rowid
        FROM peer_dm_exchanges p, json_each(p.messages_json) m
    """ + " WHERE " + " AND ".join(filters) + " ORDER BY created_at DESC, p.rowid DESC, m.key DESC"
    if limit is not None:
        sql += " LIMIT ?"
        values.append(limit)
    try:
        rows = await db.execute_fetchall(sql, values)
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: peer_dm_exchanges":
            raise
        # 旧数据库或仅挂载基础聊天表的环境仍可正常聊天。
        return []
    return [{**dict(row), "source": "peer_dm"} for row in rows]


async def _save(id_, mode, sign, state, transcript):
    # 决不把闭门正文交给数据库、同步、消息索引或聊天日志。
    visible = json.dumps(transcript, ensure_ascii=False) if mode == "open" else "[]"
    async with get_db() as db:
        await db.execute(
            "UPDATE peer_dm_exchanges SET mode=?,sign=?,state=?,messages_json=?,updated_at=? WHERE id=?",
            (mode, sign, state, visible, time.time(), id_),
        )
        await db.commit()
    from ws import manager
    await manager.broadcast({"type": "peer_dm_updated"})


def _model_for_actor(actor, room):
    from routes.chatroom import _resolve_aion_model, _resolve_connor_model

    residents.require_actor(actor)
    return _resolve_aion_model(room=room) if actor == residents.PRIMARY else _resolve_connor_model(room=room)


def _session_scope(id_, actor):
    return f"peer-dm:{id_}:{actor}"


async def _ask(actor, messages, room, *, model=None, meta=None):
    residents.require_actor(actor)
    from ai_providers import CLI_STATUS_PREFIX, stream_ai
    from chatroom import stream_connor_cli
    from model_json import extract_json_object
    from system_logs import private_model_call

    model = model or _model_for_actor(actor, room)
    meta = {"_ephemeral_session": True} if meta is None else meta
    with private_model_call():
        source = (stream_connor_cli(messages=messages, meta=meta, include_device_context=False)
                  if actor == "connor" and model == "Codex"
                  else stream_ai(messages, model, meta, include_device_context=False))
        parts = []
        size = 0
        async with asyncio.timeout(180), aclosing(source):
            async for chunk in source:
                if isinstance(chunk, str) and not chunk.startswith(CLI_STATUS_PREFIX):
                    size += len(chunk)
                    if size > 24_000:
                        return {}
                    parts.append(chunk)
        result = extract_json_object("".join(parts))
        return result if isinstance(result, dict) else {}


def _transcript(transcript, names):
    return "\n".join(f"{names[m['sender']]}：{m['content']}" for m in transcript)


def _memory_block(header, entries, **metadata):
    from context_blocks import CTX_MEMORY, context_message

    message = context_message(CTX_MEMORY, header + "\n" + "\n".join(entries))
    return {**message, "_recalled_memory_header": header, "_recalled_memory_entries": entries, **metadata}


def _carry_memory_block(messages, model, remembered, current):
    from document_attachments import CONTEXT_OUTPUT_RESERVE_TOKENS, estimate_tokens, model_context_tokens
    from session_cache_helpers import RECALLED_MEMORIES_HEADER

    header = RECALLED_MEMORIES_HEADER + "\n这次对话前几轮已经想起的记忆："
    remaining = (
        model_context_tokens(model) - CONTEXT_OUTPUT_RESERVE_TOKENS
        - sum(estimate_tokens(m["content"]) for m in messages)
        - estimate_tokens(_memory_block(header, [])["content"])
    )
    carried = []
    for fingerprint, entry in reversed(remembered.items()):
        if fingerprint in current:
            continue
        cost = estimate_tokens("\n" + entry)
        if cost <= remaining:
            carried.append(entry)
            remaining -= cost
    return _memory_block(header, carried[::-1], _cold_start_only=True) if carried else None


async def _turn(actor, room, names, transcript, *, id_, mode, opener_context="", remembered=None):
    from autonomy import _actor_context
    from chatroom import recall_chatroom_memories, recall_main_chat_memories
    from context_blocks import CTX_EXTERNAL, CTX_RULES, CTX_RUNTIME, context_message
    from context_builder import fetch_merged_timeline, render_merged_timeline, render_transcript_note
    from memory import format_recalled_memories_for_prompt
    from session_cache_helpers import RECALLED_MEMORIES_HEADER, memory_entry_fingerprint
    from system_logs import private_model_call

    if remembered is None:
        remembered = {}
    model = _model_for_actor(actor, room)
    meta = {"_private_cli_scope": _session_scope(id_, actor)}
    # 首轮尚未决定门的状态，任何一轮也可能触及用户私聊；不写共享模型日志。
    with private_model_call():
        messages = await _actor_context(actor, include_history=False)
        recent = await fetch_merged_timeline(actor, RECENT_LIMIT, include_peer_dm=True, exclude_peer_id=id_)
        messages.append(render_transcript_note())
        messages.extend(render_merged_timeline(recent, actor, include_image_attachments=False, include_note=False))
        peer = _other(actor)
        messages.append({"role": "user", "content": "[本次双人对话从这里开始]"})
        messages.extend(
            {
                "role": "assistant" if m["sender"] == actor else "user",
                "_timeline_sender": m["sender"],
                "content": m["content"] if m["sender"] == actor else f"{names[peer]}：{m['content']}",
            }
            for m in transcript
        )
        # 发起背景只交给发起者；热轮沿用原线程，冷重连仍可找回开场缘由。
        if opener_context.strip() and (not transcript or transcript[0]["sender"] == actor):
            messages.append(context_message(
                CTX_EXTERNAL, "[你刚刚完成的行动，仅供你决定要聊什么]\n" + opener_context,
            ) | {"_cold_start_only": True})
        if transcript:
            topic = transcript[-1]["content"]
        else:
            topic = opener_context.strip() or next(
                (m["content"] for m in reversed(recent) if m["sender"] == "user"), "",
            )
        memories, candidates = [], []
        if topic:
            try:
                memories = (
                    await recall_main_chat_memories(topic, top_k=RECALL_TOP_K, extra_matches=candidates)
                    if actor == residents.PRIMARY else
                    await recall_chatroom_memories(topic, "", actor, top_k=RECALL_TOP_K, extra_matches=candidates)
                )
            except Exception as exc:
                log.warning("双人对话记忆召回失败：%s", type(exc).__name__)
        entries = [format_recalled_memories_for_prompt([m]) for m in memories]
        backups = [format_recalled_memories_for_prompt([m]) for m in candidates] if entries else []
        current = {memory_entry_fingerprint(entry): entry for entry in entries}
        if entries:
            messages.append(_memory_block(
                RECALLED_MEMORIES_HEADER + "\n你脑海中与当前话题相关的记忆：",
                entries, _backup_memory_lines=backups,
            ))
        now_str = datetime.now().strftime("%Y年%m月%d日  %H:%M:%S")
        time_message = context_message(CTX_RUNTIME, f"系统当前的准确时间是 {now_str}")
        if time_message is not None:
            messages.append(time_message)
        cellar_prompt = ""
        try:
            from cellar import build_peer_dm_cellar_prompt
            cellar_prompt = await build_peer_dm_cellar_prompt(actor, id_)
            if cellar_prompt:
                messages.append(context_message(CTX_RUNTIME, cellar_prompt))
        except Exception:
            pass
        messages.append(context_message(
            CTX_RULES,
            f"你是{names[actor]}，正在单独和{names[peer]}说话，知没有参与。"
            + SHARING_HINT
            + "只输出 JSON，message 是你要直接对对方说的话。"
            + "酒窖状态允许点酒或喝酒时才用 cellar_actions 字段；不要输出其他工具指令。"
            + '尚未开门时由你决定开门（知能看到正文）或闭门（知只能看到简短门牌），不能中途改门。'
            + '开场返回 {"mode":"open 或 closed","sign":"闭门时自己填，不要暴露正文","message":"开场的话"}。'
            + '接话返回 {"message":"要说的话","end":false}；想结束就把 end 设为 true，可以留一句或不说。',
        ))
        if not transcript:
            turn_state = f"请你决定开门或闭门。闭门离场前可另存私人页摘要。{CLOSED_MEMORY_WARNING}。"
        else:
            turn_state = f"本次是{'闭门' if mode == 'closed' else '开门'}。请接对方最新的话。"
            if mode == "closed":
                turn_state += f"\n{CLOSED_MEMORY_WARNING}。结束后你可以选择是否把自己写的摘要存进私人页。"
            if len(transcript) == MAX_TURNS - 1:
                turn_state += "这是最后一条发言，请收尾。"
        messages.append(context_message(CTX_RUNTIME, turn_state))

        carry = _carry_memory_block(messages, model, remembered, current)
        if carry:
            messages.append(carry)
        result = await _ask(actor, messages, room, model=model, meta=meta)
        if result:
            sent = meta.get("_private_cli_turn", {}).get("sent_memory_fps", current)
            for entry in entries + backups:
                fingerprint = memory_entry_fingerprint(entry)
                if fingerprint in sent:
                    remembered[fingerprint] = entry
        return result


async def _takeaway(actor, room, names, transcript, id_):
    from context_blocks import CTX_EXTERNAL, context_message
    from rooms import create_room_note

    decline_json = json.dumps({"save": False, "confirm": DECLINE_TAKEAWAY}, ensure_ascii=False)
    messages = [
        {"role": "system", "content": f"你是{names[actor]}。这次闭门对话已经结束，这不是下一轮对话。"},
        context_message(CTX_EXTERNAL, _transcript(transcript, names)),
        {"role": "user", "content": (
            f"{CLOSED_MEMORY_WARNING}\n\n"
            "离开后，这段闭门原文不会再给你看，也不会进入后续聊天。"
            "你可以现在把自己写的一小段摘要存进自己的私人页；只写摘要，不存原文。"
            "也可以明确选择不带回，不需要照顾另一位的决定。\n\n"
            '「带回自己的私人页」：只输出 {"save":true,"title":"标题","summary":"摘要"}。\n'
            f"「{DECLINE_TAKEAWAY}」：只输出 {decline_json}。"
        )},
    ]
    try:
        for _ in range(2):
            result = await _ask(actor, messages, room)
            summary = result.get("summary")
            if result.get("save") is True and isinstance(summary, str) and summary.strip():
                await create_room_note(
                    actor, status="private", title=_line(result.get("title"), 80),
                    content=summary.strip()[:1600], source_type="peer_dm", source_ref=id_,
                )
                return
            if result.get("save") is False and result.get("confirm") == DECLINE_TAKEAWAY:
                return
            # 没有摘要、也没有明确确认时，不把格式错误当作角色决定。
            messages = [*messages, {"role": "user", "content": "未收到完整选择，请按上面的两个选项重新确认。"}]
        log.warning("双人对话私人页收尾未收到有效选择")
    except Exception as exc:
        log.warning("双人对话私人页收尾失败：%s", type(exc).__name__)


async def _close_sessions(id_, participants):
    from antigravity_acp import close_sessions as close_acp_sessions
    from antigravity_cli import close_antigravity_sessions
    from codex_app_server import close_codex_sessions

    for actor in participants:
        scope = _session_scope(id_, actor)
        for close, key in (
            (close_codex_sessions, f"codex:{scope}"),
            (close_antigravity_sessions, f"agy:{scope}"),
            (close_acp_sessions, scope),
        ):
            try:
                await close(key)
            except Exception as exc:
                log.warning("双人对话会话清理失败：%s", type(exc).__name__)


async def _run(id_, opener, room, opener_context):
    from chatroom import get_chatroom_names

    mode, sign, state = "pending", "", "done"
    transcript = []
    actor = opener
    remembered = {}
    try:
        _, aion, connor = get_chatroom_names()
        names = {"aion": aion, "connor": connor}
        for pos in range(MAX_TURNS):
            result = await _turn(
                actor, room, names, transcript, id_=id_, mode=mode,
                opener_context=opener_context if actor == opener else "",
                remembered=remembered.setdefault(actor, {}),
            )
            if pos == 0:
                mode = result.get("mode")
                if mode not in ("open", "closed"):
                    mode, state = "pending", "failed"
                    break
                sign = (_line(result.get("sign"), 36) or "私人谈话") if mode == "closed" else ""
                try:
                    from cellar import set_session_privacy_for_space
                    await set_session_privacy_for_space("peer_dm", id_, "public" if mode == "open" else "closed")
                except Exception:
                    pass
            body = result.get("message")
            if not isinstance(body, str):
                state = "failed"
                break
            extra_cellar = result.get("cellar_actions") if isinstance(result.get("cellar_actions"), list) else None
            try:
                from cellar import process_reply_commands
                body, _ = await process_reply_commands(
                    body,
                    actor_id=actor,
                    space_type="peer_dm",
                    space_id=id_,
                    source_msg_id=f"{id_}_{pos:02d}",
                    extra_actions=extra_cellar,
                    redact_note=(mode == "closed"),
                )
            except Exception:
                pass
            if body.strip():
                transcript.append({
                    "id": f"{id_}_{pos:02d}", "sender": actor,
                    "content": body.strip()[:3500], "created_at": time.time(),
                })
                if pos == 0 or mode == "open":
                    await _save(id_, mode, sign, "running", transcript)
            if not body.strip() or (pos and result.get("end") is not False):
                break
            actor = _other(actor)
        if mode == "closed" and transcript:
            for participant in (opener, _other(opener)):
                await _takeaway(participant, room, names, transcript, id_)
    except asyncio.CancelledError:
        state = "interrupted"
        raise
    except Exception as exc:
        state = "failed"
        log.warning("双人对话停止：%s", type(exc).__name__)
    finally:
        remembered.clear()
        await _close_sessions(id_, (opener, _other(opener)))
        try:
            from cellar import end_session_for_space
            await end_session_for_space("peer_dm", id_, ended_by="system")
        except Exception:
            pass
        try:
            await _save(id_, mode, sign, state, transcript)
        finally:
            transcript.clear()


async def start_exchange(*, opener=None, opener_context="", before_start=None):
    """邀请入口轮换开场；自主行动由选中该行动的角色自己开场。"""
    global _running
    if opener is not None and opener not in ("aion", "connor"):
        raise ValueError("无效的双人私聊发起者")
    async with _start_lock:
        if _running is not None and not _running.done():
            return None
        now, id_ = time.time(), "peer_" + uuid.uuid4().hex
        autonomous = opener is not None
        async with get_db() as db:
            db.row_factory = sqlite3.Row
            if autonomous:
                from autonomy_state import check_wake_delivery

                await check_wake_delivery(db, lock_for_write=True)
            else:
                previous = await db.execute_fetchall("SELECT opener FROM peer_dm_exchanges ORDER BY created_at DESC LIMIT 1")
                opener = _other(previous[0]["opener"]) if previous else "aion"
            rooms = await db.execute_fetchall(
                "SELECT id FROM chatroom_rooms WHERE type='group' ORDER BY updated_at DESC LIMIT 1"
            )
            # 两人私下对话沿用最近群聊里两人的线路覆盖；覆盖从成员表翻译，不读冻结的成对列。
            room = {}
            if rooms:
                try:
                    room = scenes.legacy_room_fields(await scenes.roster(db, rooms[0]["id"]))
                except residents.IdentityError:
                    room = {}
            await db.execute(
                "INSERT INTO peer_dm_exchanges(id,opener,created_at,updated_at) VALUES (?,?,?,?)",
                (id_, opener, now, now),
            )
            if before_start is not None:
                await before_start(db, id_)
            await db.commit()
        clean = contextvars.Context()
        if autonomous:
            from antigravity_cli import PRIORITY_BACKGROUND, agy_priority_context

            # 后台模型调用沿用低优先级，不继承唤醒的设备、日志或聊天上下文。
            def start_background():
                with agy_priority_context(PRIORITY_BACKGROUND):
                    return asyncio.create_task(_run(id_, opener, room, opener_context))

            _running = clean.run(start_background)
        else:
            _running = asyncio.create_task(_run(id_, opener, room, opener_context), context=clean)
        return id_


async def stop():
    if _running is not None and not _running.done():
        _running.cancel()
        await asyncio.gather(_running, return_exceptions=True)
