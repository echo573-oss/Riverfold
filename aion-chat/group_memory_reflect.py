"""群聊话题结束后的「各自整理记忆」：每位居民基于本人可见原文与在场滚动摘要独立反思并落入各自记忆库。

核心边界：
1. 不使用公共总结模型复制同一份会议纪要；每位居民用自己的模型线路、自己的人格与自己的视角独立整理。
2. 严格遵守成员在场区间（Stint）、匿名未揭晓状态与私密信息边界。
3. 允许居民判断本次交流没有值得长期保留的内容（返回空数组），仍登记来源覆盖避免重复消耗。
4. 归属严格走 memory_store.owner_binding / memory_coverage：
   - 岚 (aion) -> memories 表（coverage key = main）
   - Lumi (connor) -> chatroom_memories scope='connor'（coverage key = second）
   - 新居民 -> chatroom_memories scope=<uuid>（coverage key = resident:<uuid>）
5. 逐人容错：某位居民整理失败不登记覆盖、不影响其他居民已成功保存的记忆，支持仅重试失败成员。
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from typing import Any

import aiosqlite

import group_anonymous
import group_room_options
import memory_audience
import memory_store
import resident_runtime
import resident_scenes as scenes
import residents
from config import DEFAULT_MODEL
from database import get_db
from memory import (
    LONG_TERM_MEMORY_TYPE,
    _normalize_digest_memory_items,
    _pack_embedding,
    _parse_json_response,
    get_embedding,
)
from memory_coverage import covered_message_ids, ensure_coverage_schema, mark_covered
from memory_vectors import current_embedding_model_key, embedding_model_of

MAX_RANGE_MESSAGES = 200
DEFAULT_RECENT_COUNT = 40


class ReflectError(RuntimeError):
    """单居民整理失败：不登记覆盖，可重试，不牵连其他居民。"""


def _memory_id(actor: str, sources: list[str], content: str, index: int) -> str:
    payload = json.dumps(["group_reflect", actor, sorted(sources), content, index], ensure_ascii=False)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    if actor == residents.PRIMARY:
        return "gr_" + digest
    if actor == residents.COMPANION:
        return "crm_gr_" + digest
    return "rm_gr_" + digest


def _is_reply_failure(raw_attachments: Any) -> bool:
    try:
        atts = json.loads(raw_attachments) if isinstance(raw_attachments, str) else raw_attachments
    except (TypeError, ValueError):
        return False
    return isinstance(atts, list) and any(
        isinstance(a, dict) and a.get("type") == "chatroom_reply_failure" for a in atts
    )


def _anonymous_cap(room_options: dict[str, Any]) -> int | None:
    anon = room_options.get("anonymous")
    if isinstance(anon, dict) and anon.get("active"):
        return max(0, int(anon.get("started_seq") or 0))
    return None


def _resolve_actor_route(
    actor: str,
    room_roster: scenes.Roster,
    *,
    aion_model: str = "",
    connor_model: str = "",
) -> str:
    from chatroom import load_chatroom_config

    cfg = load_chatroom_config()
    stint = room_roster.stint(actor)
    if actor not in residents.LEGACY_IDS:
        return resident_runtime.resident_route(room_roster, actor)
    if actor == residents.PRIMARY:
        selected = (stint.model or aion_model or cfg.get("aion_model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    else:
        selected = (stint.model or connor_model or cfg.get("connor_model") or "Codex").strip() or "Codex"
    if not resident_runtime.legacy_scene(room_roster):
        return resident_runtime.require_scene_route(selected)
    return selected


def _actor_persona_text(actor: str) -> str:
    from chatroom import _read_connor_persona
    from config import load_worldbook

    source = residents.persona_source(actor)
    if source == residents.WORLDBOOK_PERSONA:
        return str(load_worldbook().get("ai_persona") or "").strip()
    if source == residents.CHATROOM_PERSONA:
        return str(_read_connor_persona() or "").strip()
    return str(residents.persona_text(actor) or "").strip()


async def _load_room_messages_in_range(
    db: aiosqlite.Connection,
    room_id: str,
    *,
    scope_mode: str = "since_last",
    recent_count: int = DEFAULT_RECENT_COUNT,
    start_msg_id: str | None = None,
    end_msg_id: str | None = None,
    chapter_ids: list[str] | None = None,
    last_reflect_seq: int = 0,
    anon_cap: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """anon_cap 是进行中匿名讨论的起点 seq：匿名未揭晓的发言一律不在本次整理范围内，揭晓后再整理。"""
    db.row_factory = aiosqlite.Row
    cap_sql = " AND COALESCE(seq, 0) < ?" if anon_cap is not None else ""
    cap_params: tuple = (int(anon_cap),) if anon_cap is not None else ()
    mode = str(scope_mode or "since_last").strip().lower()
    if mode not in ("since_last", "recent", "range"):
        mode = "since_last"

    if chapter_ids:
        clean_ch = [str(cid).strip() for cid in chapter_ids if str(cid).strip()]
        if clean_ch:
            ph = ",".join("?" for _ in clean_ch)
            ch_rows = await (await db.execute(
                f"SELECT start_msg_id, end_msg_id, start_rowid, end_rowid FROM window_toc_chapters "
                f"WHERE scope_type='chatroom' AND scope_id=? AND id IN ({ph}) ORDER BY start_ts ASC, start_rowid ASC",
                (room_id, *clean_ch),
            )).fetchall()
            if ch_rows:
                start_msg_id = ch_rows[0]["start_msg_id"]
                end_msg_id = ch_rows[-1]["end_msg_id"]
                mode = "range"

    if mode == "range" and (start_msg_id or end_msg_id):
        start_seq = 0
        end_seq = None
        if start_msg_id:
            r = await (await db.execute(
                "SELECT seq FROM chatroom_messages WHERE room_id=? AND id=?", (room_id, start_msg_id),
            )).fetchone()
            if not r:
                raise ValueError("起始消息不存在于当前群聊")
            start_seq = int(r["seq"] or 0)
        if end_msg_id:
            r = await (await db.execute(
                "SELECT seq FROM chatroom_messages WHERE room_id=? AND id=?", (room_id, end_msg_id),
            )).fetchone()
            if not r:
                raise ValueError("结束消息不存在于当前群聊")
            end_seq = int(r["seq"] or 0)
        if end_seq is not None and end_seq < start_seq:
            start_seq, end_seq = end_seq, start_seq
        sql = (
            "SELECT id, room_id, sender, content, created_at, seq, attachments FROM chatroom_messages "
            "WHERE room_id=? AND ("
            "  sender != 'system'"
            "  OR (sender = 'system' AND (attachments LIKE '%\"cellar_session_open\"%' OR attachments LIKE '%\"cellar_session_close\"%'))"
            ") AND COALESCE(seq, 0) >= ?" + cap_sql
        )
        params: list[Any] = [room_id, start_seq, *cap_params]
        if end_seq is not None:
            sql += " AND COALESCE(seq, 0) <= ?"
            params.append(end_seq)
        sql += " ORDER BY seq ASC, created_at ASC LIMIT ?"
        params.append(MAX_RANGE_MESSAGES)
        rows = await (await db.execute(sql, tuple(params))).fetchall()
    elif mode == "recent":
        limit = max(1, min(int(recent_count or DEFAULT_RECENT_COUNT), MAX_RANGE_MESSAGES))
        rows = await (await db.execute(
            "SELECT id, room_id, sender, content, created_at, seq, attachments FROM chatroom_messages "
            "WHERE room_id=? AND ("
            "  sender != 'system'"
            "  OR (sender = 'system' AND (attachments LIKE '%\"cellar_session_open\"%' OR attachments LIKE '%\"cellar_session_close\"%'))"
            ")" + cap_sql + " ORDER BY seq DESC, created_at DESC LIMIT ?",
            (room_id, *cap_params, limit),
        )).fetchall()
        rows = list(reversed(rows))
    else:
        rows = await (await db.execute(
            "SELECT id, room_id, sender, content, created_at, seq, attachments FROM chatroom_messages "
            "WHERE room_id=? AND ("
            "  sender != 'system'"
            "  OR (sender = 'system' AND (attachments LIKE '%\"cellar_session_open\"%' OR attachments LIKE '%\"cellar_session_close\"%'))"
            ") AND COALESCE(seq, 0) > ?" + cap_sql +
            " ORDER BY seq ASC, created_at ASC LIMIT ?",
            (room_id, max(0, int(last_reflect_seq or 0)), *cap_params, MAX_RANGE_MESSAGES),
        )).fetchall()

    try:
        from cellar import is_memory_eligible_cellar_message
    except Exception:
        def is_memory_eligible_cellar_message(_raw) -> bool:
            return False

    messages = []
    for row in rows:
        item = dict(row)
        attachments_raw = item.pop("attachments", None)
        if _is_reply_failure(attachments_raw):
            # 回复失败提示不是对话内容，不送去整理，也不登记覆盖。
            continue
        if item["sender"] == "system" and not is_memory_eligible_cellar_message(attachments_raw):
            continue
        scenes.require_known_author(item["sender"])
        item["_source_id"] = f"chatroom:{item['id']}"
        messages.append(item)
    meta = {
        "scope_mode": mode,
        "message_count": len(messages),
        "start_seq": int(messages[0]["seq"]) if messages else 0,
        "end_seq": int(messages[-1]["seq"]) if messages else 0,
        "start_msg_id": messages[0]["id"] if messages else "",
        "end_msg_id": messages[-1]["id"] if messages else "",
    }
    return messages, meta


async def _load_actor_toc_summaries(
    db: aiosqlite.Connection,
    room_id: str,
    actor: str,
    batch: list[dict[str, Any]],
    *,
    anon_active: bool,
) -> list[str]:
    """加载与当前话题范围相关且该居民整段在场的滚动压缩章节摘要（匿名未揭晓时不加载）。"""
    if anon_active or not batch:
        return []
    try:
        import window_toc
        if not await window_toc._toc_tables_exist(db):
            return []
        all_rows = await window_toc._load_chapters(db, "chatroom", room_id, ai_only=False, include_stale=False)
        if not all_rows:
            return []
        present_ids = await window_toc._reader_chapter_ids(db, room_id, actor, all_rows)
        min_ts = min(float(m.get("created_at") or 0.0) for m in batch)
        max_ts = max(float(m.get("created_at") or 0.0) for m in batch)
        matched = [
            ch for ch in all_rows
            if int(ch.get("level") or 0) == 0
            and ch.get("status") == "active"
            and str(ch.get("id")) in present_ids
            and float(ch.get("end_ts") or 0.0) >= (min_ts - 3600)
            and float(ch.get("start_ts") or 0.0) <= (max_ts + 60)
        ]
        lines = []
        for ch in matched[-6:]:
            title = str(ch.get("title") or "").strip()
            summary = str(ch.get("summary") or "").strip()
            if title or summary:
                lines.append(f"- {title}：{summary}" if summary else f"- {title}")
        return lines
    except Exception:
        return []


def _format_speaker_for_reflect(
    actor: str,
    msg: dict[str, Any],
    room_options: dict[str, Any],
    display_names: dict[str, str],
) -> str:
    sender = str(msg.get("sender") or "")
    if sender == "system":
        return "不知归酒窖"
    seq = msg.get("seq")
    active_alias = group_anonymous.alias_for_seq(room_options, sender, seq)
    if active_alias:
        return f"{active_alias}（你自己）" if residents.is_self(sender, actor) else active_alias
    return display_names.get(sender) or sender


def _build_reflection_prompt(
    actor: str,
    batch: list[dict[str, Any]],
    *,
    room_options: dict[str, Any],
    toc_lines: list[str],
    display_names: dict[str, str],
) -> str:
    from chatroom import get_chatroom_names

    user_name, ai_name, connor_name = get_chatroom_names()
    actor_name = display_names.get(actor) or residents.display_name(actor)
    persona = _actor_persona_text(actor)
    scene_context = str(room_options.get("scene_context") or "").strip()

    msg_lines = []
    for m in batch:
        ts_label = datetime.fromtimestamp(float(m.get("created_at") or 0.0)).strftime("%Y-%m-%d %H:%M")
        speaker = _format_speaker_for_reflect(actor, m, room_options, display_names)
        msg_lines.append(f"[{ts_label}][id={m['_source_id']}] {speaker}: {m.get('content', '')}")

    parts = []
    if persona:
        parts.append(f"[{actor_name}的人设]\n{persona}\n")
    parts.append(
        f"你是{actor_name}。刚刚结束了一段群聊交流，请以你自己独立的视角回顾下面你亲身在场的对话记录，决定是否要沉淀为你的个人记忆卡片。\n"
        "你可以从这些角度思考：\n"
        "- 哪些内容、事实或共同经历值得你长期记住？\n"
        "- 哪些观点或争论影响了你自己的看法？\n"
        "- 你对其他人（或群聊里的互动关系）产生了什么新的认识？\n"
        "- 你自己的想法、感受或关注点发生了什么变化，或者有什么值得以后继续聊的问题？\n"
        "- 如果你觉得这段聊天只是轻松闲聊、没有值得长期保留的内容，完全可以直接输出空数组 {\"memories\": []}，不要硬凑记忆。\n"
    )
    if scene_context:
        parts.append(
            f"[本次群聊的背景说明]\n{scene_context}\n"
            "特别提醒：如果这段群聊包含角色扮演、故事演绎或设定游戏，这些共同经历可以记下来，但写进记忆正文时"
            "必须明确标明这是「角色扮演 / 故事游戏」语境，绝不能把虚构剧情写成现实中发生过的事实。\n"
        )
    if toc_lines:
        parts.append("[相关讨论脉络摘要（仅作辅助参考，来源 ID 仍必须引用下方原始消息）]\n" + "\n".join(toc_lines) + "\n")

    ignored = [n for n in {actor_name, user_name, ai_name, connor_name} if n]
    parts.append(
        "输出规则：\n"
        "1. 每条记忆的 content 必须以绝对日期开头，格式固定为「YYYY-MM-DD，……」（取自对应消息时间），尽量避免使用“今天/昨天/最近”等相对时间。\n"
        "2. 用清晰具体的第三人称姓名叙述（记忆所属角色写自己名字），每条只记录一个独立可召回的主题，写出具体观点、结论、感受或共同经历。\n"
        "3. source_message_ids 必须填入 1–6 个来自下方对话记录的真实 id（如 \"chatroom:...\"），严禁编造。\n"
        "4. type 取 \"daily\"（普通事件、观点交流、互动心得、角色扮演经历等）或 \"important\"（极少数真正长期重大的事实/约定）。\n"
        f"5. keywords 填 1–5 个稀缺关键词（包含 YYYY-MM-DD 日期，过滤高频称呼如 {'、'.join(ignored)}）；importance 取 0.25–0.65（important >= 0.75）；unresolved 固定 false。\n"
        "6. 如果没有值得长期保留的内容，严格返回 {\"memories\": []}。\n"
        "严格只输出 JSON，不要解释或 Markdown 代码块：\n"
        "{\"memories\": [{\"content\": \"YYYY-MM-DD，...\", \"type\": \"daily\", \"keywords\": [\"YYYY-MM-DD\", \"词\"], \"importance\": 0.45, \"unresolved\": false, \"source_message_ids\": [\"chatroom:...\"]}]}\n\n"
        "[你在场看到的群聊原文]\n"
        + "\n".join(msg_lines)
    )
    return "\n".join(parts)


async def _call_actor_model(route: str, prompt: str) -> str:
    from ai_providers import simple_ai_call

    return await simple_ai_call(
        [{"role": "user", "content": prompt}],
        route,
        trace_label="group_memory_reflect",
        include_device_context=False,
        usage={"_isolated_companion": True, "_ephemeral_session": True},
    )


def _parse_reflection_items(raw: str, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = _parse_json_response(raw or "")
    if not isinstance(result, dict) or not isinstance(result.get("memories"), list):
        raise ReflectError("模型没有返回可解析的 JSON 记忆列表")
    if not result["memories"]:
        return []
    valid_source_ids = {m["_source_id"] for m in batch}
    items = []
    unsourced = 0
    for item in _normalize_digest_memory_items(result, batch):
        filtered_sources = [sid for sid in item.get("source_message_ids") or [] if sid in valid_source_ids]
        if not filtered_sources:
            unsourced += 1
            continue
        item["source_message_ids"] = filtered_sources
        item["memory_kind"] = "long_term" if item["memory_type"] == LONG_TERM_MEMORY_TYPE else "daily"
        items.append(item)
    if unsourced:
        raise ReflectError(f"整理结果中有 {unsourced} 条缺少有效来源消息引用，本次未写入，请重试")
    return items


async def _insert_actor_memory(
    db: aiosqlite.Connection,
    actor: str,
    *,
    memory_id: str,
    room_id: str,
    item: dict[str, Any],
    blob: bytes | None,
    emb_model: str,
    now: float,
) -> bool:
    return await memory_store.insert_actor_memory(
        db,
        actor,
        memory_id=memory_id,
        room_id=room_id,
        content=item["content"],
        created_at=now,
        source_msg_id=json.dumps(item["source_message_ids"]),
        keywords=json.dumps(item.get("keywords") or [], ensure_ascii=False),
        importance=float(item.get("importance") or 0.45),
        memory_kind=item.get("memory_kind") or "daily",
        embedding=blob,
        embedding_model=emb_model,
        source_start_ts=item.get("source_start_ts") or now,
        source_end_ts=item.get("source_end_ts") or now,
    )


async def _reflect_single_actor(
    actor: str,
    room_id: str,
    room_roster: scenes.Roster,
    range_messages: list[dict[str, Any]],
    *,
    room_options: dict[str, Any],
    display_names: dict[str, str],
    aion_model: str = "",
    connor_model: str = "",
    call_model=None,
    after_seq: int | None = None,
) -> dict[str, Any]:
    actor_name = display_names.get(actor) or residents.display_name(actor)
    owner = memory_store.coverage_key(actor)
    visible_batch = [
        m for m in range_messages
        if room_roster.visible(actor, m) and (after_seq is None or int(m.get("seq") or 0) > after_seq)
    ]
    if not visible_batch:
        return {
            "ok": True, "actor": actor, "name": actor_name,
            "status": "skipped", "reason": "no_visible_messages",
            "processed": 0, "created": 0, "memories": [],
        }

    async with get_db() as db:
        await ensure_coverage_schema(db)
        already = await covered_message_ids(db, owner, [m["_source_id"] for m in visible_batch])
        pending = [m for m in visible_batch if m["_source_id"] not in already]
        if not pending:
            return {
                "ok": True, "actor": actor, "name": actor_name,
                "status": "skipped", "reason": "already_covered",
                "processed": 0, "created": 0, "memories": [],
            }
        anon_active = isinstance(room_options.get("anonymous"), dict) and bool(room_options["anonymous"].get("active"))
        toc_lines = await _load_actor_toc_summaries(db, room_id, actor, pending, anon_active=anon_active)

    route = _resolve_actor_route(actor, room_roster, aion_model=aion_model, connor_model=connor_model)
    prompt = _build_reflection_prompt(
        actor, pending, room_options=room_options, toc_lines=toc_lines, display_names=display_names,
    )
    raw = await (call_model or _call_actor_model)(route, prompt)
    items = _parse_reflection_items(raw, pending)

    expected_emb_model = current_embedding_model_key()
    vectors: list[tuple[bytes | None, str]] = []
    for item in items:
        vec = await get_embedding(item["content"])
        vectors.append((_pack_embedding(vec), embedding_model_of(vec, expected_emb_model)) if vec else (None, ""))

    sources = [m["_source_id"] for m in pending]
    msg_ids = [m["id"] for m in pending]
    saved_preview: list[dict[str, Any]] = []
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            residents.DIRECTORY.require(actor)
            await ensure_coverage_schema(db)
            late = await covered_message_ids(db, owner, sources)
            if late:
                # 等模型期间别的通道（对话里主动记下、自动摘要、另一次整理）已经覆盖了其中几条：
                # 引用到这几条的卡片按来源重叠视为重复不再写，其余来源照常写入并登记，不能整批跳过后被进度越过。
                kept = [(item, vec) for item, vec in zip(items, vectors)
                        if not set(item["source_message_ids"]) & late]
                items = [item for item, _ in kept]
                vectors = [vec for _, vec in kept]
                sources = [sid for sid in sources if sid not in late]
                msg_ids = [m["id"] for m in pending if m["_source_id"] not in late]
            if not sources:
                await db.rollback()
                return {
                    "ok": True, "actor": actor, "name": actor_name,
                    "status": "skipped", "reason": "already_covered",
                    "processed": 0, "created": 0, "memories": [],
                }
            if await memory_audience.visible_ids(db, actor, msg_ids) != set(msg_ids):
                await db.rollback()
                raise ReflectError("整理期间部分消息可见性发生变化，未写入")

            now = time.time()
            created = 0
            for idx, (item, (blob, emb_model)) in enumerate(zip(items, vectors)):
                mem_id = _memory_id(actor, sources, item["content"], idx)
                inserted = await _insert_actor_memory(
                    db, actor, memory_id=mem_id, room_id=room_id, item=item,
                    blob=blob, emb_model=emb_model, now=now,
                )
                if inserted:
                    created += 1
                    saved_preview.append({
                        "id": mem_id,
                        "content": item["content"],
                        "memory_kind": item.get("memory_kind") or "daily",
                        "source_count": len(item["source_message_ids"]),
                    })
                await mark_covered(
                    db, owner, item["source_message_ids"],
                    memory_id=mem_id, origin="group_reflect", now=now,
                )
            # 无论是否生成卡片，整批已审阅来源均登记覆盖，防止重复整理同一段对话。
            await mark_covered(db, owner, sources, origin="group_reflect", now=now)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

    return {
        "ok": True,
        "actor": actor,
        "name": actor_name,
        "status": "saved" if created > 0 else "none_worth_keeping",
        "processed": len(sources),
        "created": created,
        "memories": saved_preview,
    }


async def preview_reflection(room_id: str) -> dict[str, Any]:
    """返回本次「各自整理记忆」的范围预览、章节选项与每位在场居民的待整理消息数。"""
    from chatroom import member_labels

    room_opt = group_room_options.get_room_options(room_id)
    anon_active = isinstance(room_opt.get("anonymous"), dict) and bool(room_opt["anonymous"].get("active"))

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        room_roster = await scenes.roster(db, room_id)
        if room_roster.kind != scenes.GROUP:
            raise ValueError("只有群聊支持各自整理记忆")
        await ensure_coverage_schema(db)
        try:
            from cellar import is_memory_eligible_cellar_message
        except Exception:
            def is_memory_eligible_cellar_message(_raw) -> bool:
                return False

        rows = await (await db.execute(
            "SELECT id, room_id, sender, content, created_at, seq, attachments FROM chatroom_messages "
            "WHERE room_id=? AND ("
            "  sender != 'system'"
            "  OR (sender = 'system' AND (attachments LIKE '%\"cellar_session_open\"%' OR attachments LIKE '%\"cellar_session_close\"%'))"
            ") ORDER BY seq ASC, created_at ASC",
            (room_id,),
        )).fetchall()
        anon_cap = _anonymous_cap(room_opt)
        all_msgs = []
        anonymous_pending = 0
        for r in rows:
            item = dict(r)
            att_raw = item.pop("attachments", None)
            if _is_reply_failure(att_raw):
                continue
            if item["sender"] == "system" and not is_memory_eligible_cellar_message(att_raw):
                continue
            if anon_cap is not None and int(item.get("seq") or 0) >= anon_cap:
                anonymous_pending += 1
                continue
            all_msgs.append(item)
        anchors = {a: group_room_options.actor_reflect_anchor(room_opt, a) for a in room_roster.speakers}
        last_seq = min(anchors.values()) if anchors else int(room_opt.get("last_reflect_seq") or 0)
        since_msgs = [m for m in all_msgs if int(m.get("seq") or 0) > last_seq]
        labels = member_labels(room_roster.speakers)

        speaker_stats = []
        for actor in room_roster.speakers:
            owner = memory_store.coverage_key(actor)
            vis_all = [m for m in all_msgs if room_roster.visible(actor, m)]
            vis_since = [m for m in vis_all if int(m.get("seq") or 0) > anchors[actor]]
            cov_all = await covered_message_ids(db, owner, [f"chatroom:{m['id']}" for m in vis_all]) if vis_all else set()
            uncov_all = sum(1 for m in vis_all if f"chatroom:{m['id']}" not in cov_all)
            uncov_since = sum(1 for m in vis_since if f"chatroom:{m['id']}" not in cov_all)
            speaker_stats.append({
                "id": actor,
                "name": labels.get(actor, actor),
                "is_legacy": actor in residents.LEGACY_IDS,
                "uncovered_since_last": uncov_since,
                "uncovered_total": uncov_all,
            })

        chapters = []
        try:
            import window_toc
            if await window_toc._toc_tables_exist(db):
                raw_chapters = await window_toc._load_chapters(db, "chatroom", room_id, ai_only=False, include_stale=False)
                for ch in [c for c in raw_chapters if int(c.get("level") or 0) == 0 and c.get("status") == "active"][-12:]:
                    chapters.append({
                        "id": ch["id"],
                        "chapter_no": ch.get("chapter_no") or 0,
                        "title": ch.get("title") or "",
                        "summary": ch.get("summary") or "",
                        "start_msg_id": ch.get("start_msg_id") or "",
                        "end_msg_id": ch.get("end_msg_id") or "",
                        "message_count": ch.get("message_count") or 0,
                    })
        except Exception:
            pass

    return {
        "room_id": room_id,
        "last_reflect_seq": last_seq,
        "total_messages": len(all_msgs),
        "since_last_messages": len(since_msgs),
        "anonymous_active": anon_active,
        "anonymous_pending": anonymous_pending,
        "scene_context": room_opt.get("scene_context") or "",
        "speakers": speaker_stats,
        "chapters": chapters,
    }


async def reflect_room_memories(
    room_id: str,
    *,
    scope_mode: str = "since_last",
    recent_count: int = DEFAULT_RECENT_COUNT,
    start_msg_id: str | None = None,
    end_msg_id: str | None = None,
    chapter_ids: list[str] | None = None,
    actors: list[str] | None = None,
    aion_model: str = "",
    connor_model: str = "",
    call_model=None,
) -> dict[str, Any]:
    """为群聊中每位目标居民独立执行「各自整理记忆」，逐人容错并汇总结果。"""
    from chatroom import member_labels

    room_opt = group_room_options.get_room_options(room_id)
    async with get_db() as db:
        room_roster = await scenes.roster(db, room_id)
        if room_roster.kind != scenes.GROUP:
            raise ValueError("只有群聊支持各自整理记忆")
        wanted_targets = room_roster.speakers if actors is None else tuple(
            a for a in room_roster.speakers if a in {str(x).strip() for x in actors})
        anchors = {a: group_room_options.actor_reflect_anchor(room_opt, a) for a in wanted_targets}
        range_messages, range_meta = await _load_room_messages_in_range(
            db,
            room_id,
            scope_mode=scope_mode,
            recent_count=recent_count,
            start_msg_id=start_msg_id,
            end_msg_id=end_msg_id,
            chapter_ids=chapter_ids,
            last_reflect_seq=min(anchors.values()) if anchors else int(room_opt.get("last_reflect_seq") or 0),
            anon_cap=_anonymous_cap(room_opt),
        )

    speakers = room_roster.speakers
    targets = wanted_targets
    # 「上次整理以来」按居民各自推进：只有本人按这一口径整理成功才前移本人进度；失败、只重试别人、
    # 按最近条数或章节挑选范围都不动他的进度，未整理的消息不会被越过（重复部分由来源覆盖登记跳过）。
    since_last = range_meta.get("scope_mode") == "since_last"

    all_ids = list(dict.fromkeys([*room_roster.ids, *(m["sender"] for m in range_messages if m.get("sender"))]))
    display_names = member_labels(all_ids)

    if not range_messages or not targets:
        return {
            "ok": True,
            "partial_failure": False,
            "range": range_meta,
            "failed_actors": [],
            "total_created": 0,
            "results": {},
            "message": "所选范围内没有需要整理的消息",
        }

    results: dict[str, dict[str, Any]] = {}
    failed_actors: list[str] = []
    total_created = 0
    for actor in targets:
        try:
            outcome = await _reflect_single_actor(
                actor,
                room_id,
                room_roster,
                range_messages,
                room_options=room_opt,
                display_names=display_names,
                aion_model=aion_model,
                connor_model=connor_model,
                call_model=call_model,
                after_seq=anchors.get(actor) if since_last else None,
            )
            results[actor] = outcome
            total_created += int(outcome.get("created") or 0)
        except Exception as exc:
            failed_actors.append(actor)
            results[actor] = {
                "ok": False,
                "actor": actor,
                "name": display_names.get(actor, actor),
                "status": "failed",
                "error": str(exc) or type(exc).__name__,
                "processed": 0,
                "created": 0,
                "memories": [],
            }

    end_seq = int(range_meta.get("end_seq") or 0)
    succeeded = [a for a in targets if a not in failed_actors]
    if since_last and succeeded and end_seq:
        group_room_options.advance_reflect_anchors(room_id, succeeded, end_seq, speakers)

    succeeded_count = len(targets) - len(failed_actors)
    if failed_actors and succeeded_count:
        summary_msg = f"已完成 {succeeded_count}/{len(targets)} 位居民的记忆整理（共记下 {total_created} 条），{len(failed_actors)} 位失败可单独重试"
    elif failed_actors:
        summary_msg = f"整理未完成，{len(failed_actors)} 位居民生成失败，可点击重试"
    elif total_created > 0:
        summary_msg = f"各位居民已各自整理记忆，共新增 {total_created} 条个人记忆"
    else:
        summary_msg = "各位居民已回顾本段对话，本次没有需要长期保留的新记忆"

    return {
        "ok": len(failed_actors) == 0,
        "partial_failure": bool(failed_actors and succeeded_count > 0),
        "range": range_meta,
        "failed_actors": failed_actors,
        "total_created": total_created,
        "results": results,
        "message": summary_msg,
    }
