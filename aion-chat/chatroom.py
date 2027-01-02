"""
聊天室核心逻辑：Connor 代理调用、跨窗口上下文构建、AI 互聊控制、聊天室记忆管理
"""

from contextlib import aclosing

import memory_store
import residents
import resident_scenes as scenes
from reply_timing import timed
import json, time, struct, asyncio, uuid, os, threading, re
from datetime import datetime
from typing import Optional
from pathlib import Path

import aiosqlite, httpx

from http_pool import acquire_http_client

from config import DATA_DIR, DEFAULT_MODEL, MODELS, load_worldbook, load_codex_custom_instructions
from database import get_db
from model_json import extract_digest_json_object, extract_json_object
from memory import (
    get_embedding, cosine_similarity, batch_cosine_similarities, _pack_embedding, _unpack_embedding,
    _memory_time_payload, _format_raw_evidence_block, _table_columns,
    _select_lineage_source_rows, _resolve_lineage_source_groups, _evidence_filter_keywords,
    memory_within_cutoff,
)
from memory_fts import _is_locked_error, _temporary_busy_timeout, search_records_fts, search_records_fts_readonly
from memory_recall_budget import RecallBudget, run_recall
from memory_ranking import (
    DEFAULT_RECALL_THRESHOLD,
    _CHATROOM_SELF_EN_TOKENS,
    _MAIN_SELF_EN_TOKENS,
    _build_keyword_df,
    _filter_salient_recall,
    _keyword_match_score,
    any_memory_overlap,
    clean_timeline_query_text,
    dedupe_memories,
    sanitize_fts_query_for_recall,
    score_and_rank_memories,
)
from memory_vectors import (
    backfill_missing_vectors,
    current_embedding_model_key,
    embedding_model_compatible,
    embedding_model_of,
    get_vector_index,
)
from memory_coverage import (
    OWNER_SECOND,
    filter_uncovered_messages as _filter_uncovered_messages,
    mark_covered,
)
from ai_providers import (
    CLI_STATUS_PREFIX,
    _build_cli_prompt,
    _codex_session_scope_key,
    call_codex_cli,
    stream_ai,
    with_current_device_context,
)
from context_builder import (
    build_context_segments,
    build_memory_blocks,
    recalled_work_hint,
    fetch_merged_timeline,
    render_merged_timeline,
    render_transcript_note,
    split_memory_blocks,
)
from context_blocks import (
    CTX_ABILITY,
    CTX_MEMORY,
    CTX_RULES,
    CTX_RUNTIME,
    INSTRUCTION_KINDS,
    STATE_KINDS,
    apply_prompt_cache_layout,
    build_persona_prefix,
    context_message,
    format_current_time_text,
)
from intimacy_skill import build_play_prompt
from music_presence import build_now_playing_block
from voice_call_context import append_voice_call_runtime_state
from ws import manager

# ── Connor-Codex 服务配置 ──
CHATROOM_CONFIG_PATH = DATA_DIR / "chatroom_config.json"
_CHATROOM_CONFIG_LOCK = threading.Lock()

_DEFAULT_CONFIG = {
    "connor_url": "http://127.0.0.1:8787",
    "connor_poll_interval": 1.0,
    "connor_poll_timeout": 480,  # 8 分钟，与 Connor 后端 CODEX_TIMEOUT_MS 保持一致
    "connor_name": "第二AI",
    "connor_persona": "",
    "connor_persona_sections": {},
    "connor_persona_evolution_enabled": False,
    "connor_persona_micro_anchor_enabled": False,
    "tts_enabled": False,
    "tts_aion_voice": "",
    "tts_connor_voice": "",
    "reply_order": "random",
    "connor_model": "Codex",
    "aion_model": "",
    "ambient_voice_enabled": False,
    "ambient_voice_wake_word": "现在立刻唤醒",
    "ambient_voice_stop_word": "结束立刻唤醒",
    "ambient_voice_min_chars": 500,
    "ambient_voice_interval_seconds": 120,
    "ambient_voice_cooldown_seconds": 180,
}


def load_chatroom_config() -> dict:
    if CHATROOM_CONFIG_PATH.exists():
        try:
            return {**_DEFAULT_CONFIG, **json.loads(CHATROOM_CONFIG_PATH.read_text(encoding="utf-8"))}
        except Exception:
            pass
    return dict(_DEFAULT_CONFIG)


def save_chatroom_config(data: dict):
    """Atomically replace config so a killed/slow client cannot leave partial JSON."""
    CHATROOM_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = CHATROOM_CONFIG_PATH.with_suffix(CHATROOM_CONFIG_PATH.suffix + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with _CHATROOM_CONFIG_LOCK:
        temp_path.write_text(payload, encoding="utf-8")
        os.replace(temp_path, CHATROOM_CONFIG_PATH)


async def resolve_room_member_model(room_id: str | None, member: str) -> str:
    """读取聊天室成员当前生效的模型覆盖；房间不存在或未单独设置时返回空串。"""
    rid = (room_id or "").strip()
    if not rid:
        return ""
    try:
        async with get_db() as db:
            current = await scenes.roster(db, rid)
        stint = next((s for s in current.current if s.member == member), None)
        return (stint.model or "").strip() if stint else ""
    except Exception:
        return ""


def get_chatroom_names() -> tuple[str, str, str]:
    wb = load_worldbook()
    cfg = load_chatroom_config()
    user_name = wb.get("user_name") or "用户"
    ai_name = wb.get("ai_name") or residents.DIRECTORY.history(residents.PRIMARY).name
    connor_name = cfg.get("connor_name") or residents.DIRECTORY.history(residents.COMPANION).name
    return user_name, ai_name, connor_name


def member_labels(ids=()) -> dict:
    """房内显示名：只用于展示与点名消歧，不参与身份判断。旧两人读原配置，其余读居民目录。"""
    labels = dict(zip(("user", *residents.LEGACY_IDS), get_chatroom_names()))
    for key in ids:
        if key not in labels:
            labels[key] = residents.DIRECTORY.history(key).name
    return labels


_MENTION_PREFIX_BLOCKED_RE = re.compile(r"[A-Za-z0-9_.+\-/]")
_MENTION_ASCII_END_RE = re.compile(r"[A-Za-z0-9_]$")


def resolve_group_mentioned_speakers(
    text: str,
    names: tuple[str, str, str] | None = None,
) -> list[str]:
    """解析群聊消息里通过 @名字 点名的 AI 角色，按出现顺序去重返回。"""
    if not text or ("@" not in text and "＠" not in text):
        return []

    user_name, ai_name, connor_name = names or get_chatroom_names()
    user_clean = str(user_name or "").strip()
    ai_clean = str(ai_name or "").strip()
    connor_clean = str(connor_name or "").strip()
    if not ai_clean and not connor_clean:
        return []
    # 两个 AI 名字相同时无法区分点谁，退回默认群聊分发
    if ai_clean and connor_clean and ai_clean.casefold() == connor_clean.casefold():
        return []

    candidates: list[tuple[str, tuple[str, ...] | None]] = []
    for label, key in zip((ai_clean, connor_clean), residents.LEGACY_IDS):
        if label and label.casefold() != user_clean.casefold():
            candidates.append((label, (key,)))
    if user_clean:
        # 让用户名参与最长前缀占位，避免 @用户名 被前缀同名的 AI 误匹配
        candidates.append((user_clean, None))
    return _scan_mentions(text, candidates)


def resolve_mentions(text: str, labels: dict, speakers) -> list[str]:
    """按 @名字 点名当前可发言的居民，按出现顺序返回 ID。

    同名的几位一起算被点到（谁也不能替别人认领名字）；主人的名字只用来占位，
    避免 @主人名 被前缀相同的居民误匹配。原两人同房时仍用 resolve_group_mentioned_speakers。
    """
    if not text or ("@" not in text and "＠" not in text):
        return []
    user_clean = str(labels.get("user") or "").strip()
    grouped: dict[str, tuple[str, list[str]]] = {}
    for key in speakers:
        name = str(labels.get(key) or "").strip()
        if not name or name.casefold() == user_clean.casefold():
            continue
        grouped.setdefault(name.casefold(), (name, []))[1].append(key)
    candidates: list[tuple[str, tuple[str, ...] | None]] = [
        (name, tuple(keys)) for name, keys in grouped.values()]
    if not candidates:
        return []
    if user_clean:
        candidates.append((user_clean, None))
    return _scan_mentions(text, candidates)


def _scan_mentions(text: str, candidates: list[tuple[str, tuple[str, ...] | None]]) -> list[str]:
    """最长名字优先匹配 @名字，按出现顺序去重返回被点到的 ID；None 表示只占位不点人。"""
    candidates = sorted(candidates, key=lambda item: (-len(item[0]), 0 if item[1] is not None else 1))
    branch_targets: dict[str, tuple[str, ...] | None] = {}
    branches: list[str] = []
    for idx, (name, target) in enumerate(candidates):
        group_name = f"m{idx}"
        branch_targets[group_name] = target
        trailing = (
            r"(?![A-Za-z0-9_]|-[A-Za-z0-9]|\.[A-Za-z0-9])"
            if _MENTION_ASCII_END_RE.search(name)
            else r"(?!\.[A-Za-z0-9])"
        )
        branches.append(f"(?P<{group_name}>{re.escape(name)}){trailing}")

    pattern = re.compile(rf"[@＠](?:{'|'.join(branches)})", flags=re.IGNORECASE)

    speakers: list[str] = []
    last_match_end = -1
    for match in pattern.finditer(text):
        start = match.start()
        if start > 0 and start != last_match_end and _MENTION_PREFIX_BLOCKED_RE.match(text[start - 1]):
            continue
        last_match_end = match.end()
        for target in branch_targets.get(match.lastgroup or "") or ():
            if target not in speakers:
                speakers.append(target)
    return speakers


def append_intimacy_prompt(
    history: list[dict],
    room_id: str,
    mode: str,
    actor: str,
    names: tuple[str, str, str],
) -> None:
    """注入互动玩法提示。

    玩法提示属于规则通道，用带标记的上下文消息下发，不再配一条伪造的确认回复。
    """
    user_name, ai_name, connor_name = names
    play_prompt = build_play_prompt(
        "room",
        room_id,
        mode,
        actor=actor,
        user_name=user_name,
        actor_names=(ai_name, connor_name),
    )
    if not play_prompt:
        return
    message = context_message(CTX_RULES, play_prompt)
    if message is not None:
        history.append(message)


def _json_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        return []
    text = value.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return [text]


def _source_ids_for_chatroom_memory(mem: dict) -> list[str]:
    ids = []
    for raw in _json_list(mem.get("source_msg_id")):
        source_id = str(raw).strip()
        if not source_id:
            continue
        if ":" not in source_id:
            source_id = f"chatroom:{source_id}"
        ids.append(source_id)
    return ids


def display_name_for_sender(sender: str) -> str:
    user_name, ai_name, connor_name = get_chatroom_names()
    legacy = {"user": user_name, "assistant": ai_name, "aion": ai_name, "connor": connor_name}
    if sender in legacy:
        return legacy[sender]
    try:
        # 新居民按目录里的显示名；停用后历史发言仍按原名显示。
        return residents.DIRECTORY.history(sender).name
    except residents.IdentityError:
        return sender


# ══════════════════════════════════════════════════
#  Connor 代理调用
# ══════════════════════════════════════════════════

async def send_to_connor(text: str, images: list[dict] = None) -> Optional[str]:
    """发送消息给 Connor-Codex 服务并通过 SSE /api/stream 等待回复。
    只有 POST 失败或 health 检测失败才返回 None（代表服务不可用）。
    任务超时（8分钟）仍返回 None，调用方可据此提示"任务仍在处理"。
    """
    cfg = load_chatroom_config()
    base = cfg["connor_url"].rstrip("/")
    timeout = cfg.get("connor_poll_timeout", 480)

    # 1. 发送用户消息，拿到 task_id
    payload = {"text": text}
    if images:
        payload["images"] = images
    try:
        async with acquire_http_client(httpx, timeout=10) as client:
            resp = await client.post(f"{base}/api/messages", json=payload)
            if resp.status_code != 200:
                return None
            sent = resp.json().get("message", {})
            task_id = sent.get("id")
    except Exception:
        return None

    # 2. 连接 SSE /api/stream，监听 message 事件等待 assistant 回复
    try:
        async with acquire_http_client(httpx, timeout=httpx.Timeout(10, read=timeout + 30)) as client:
            async with client.stream("GET", f"{base}/api/stream") as sse_resp:
                buffer = ""
                deadline = asyncio.get_event_loop().time() + timeout
                async for raw_bytes in sse_resp.aiter_bytes():
                    buffer += raw_bytes.decode("utf-8", errors="replace")
                    # 按 SSE 协议解析：事件以双换行分隔
                    while "\n\n" in buffer:
                        block, buffer = buffer.split("\n\n", 1)
                        event_type = ""
                        data_lines = []
                        for line in block.split("\n"):
                            if line.startswith("event: "):
                                event_type = line[7:].strip()
                            elif line.startswith("data: "):
                                data_lines.append(line[6:])
                        if not data_lines:
                            continue
                        try:
                            data = json.loads("".join(data_lines))
                        except (json.JSONDecodeError, ValueError):
                            continue

                        # 监听 message 事件：匹配 taskId 的 assistant 回复
                        if event_type == "message" and data.get("role") == "assistant":
                            if data.get("taskId") == task_id:
                                return data.get("text", "")

                    # 检查超时
                    if asyncio.get_event_loop().time() > deadline:
                        return _CONNOR_TIMEOUT_SENTINEL
    except Exception:
        pass

    # 3. SSE 连接断开后，回退到单次查询，可能任务已经完成了
    try:
        async with acquire_http_client(httpx, timeout=10) as client:
            resp = await client.get(f"{base}/api/messages")
            msgs = resp.json().get("messages", [])
            for m in reversed(msgs):
                if m.get("role") == "assistant" and m.get("taskId") == task_id:
                    if m.get("status") != "running":
                        return m.get("text", "")
    except Exception:
        pass

    return _CONNOR_TIMEOUT_SENTINEL


# 超时哨兵值：区分"服务不可用(None)"和"任务仍在处理(超时)"
_CONNOR_TIMEOUT_SENTINEL = "__CONNOR_STILL_PROCESSING__"


async def check_connor_online() -> bool:
    """检查 Connor-Codex 服务是否在线"""
    cfg = load_chatroom_config()
    base = cfg["connor_url"].rstrip("/")
    try:
        async with acquire_http_client(httpx, timeout=3) as client:
            resp = await client.get(f"{base}/api/health")
            return resp.status_code == 200
    except Exception:
        return False


# ══════════════════════════════════════════════════
#  Connor Codex CLI 直接调用
# ══════════════════════════════════════════════════

_CONNOR_PERSONA_PATH = Path(__file__).parent.parent / "Connor-Codex" / "persona.md"
_CONNOR_PERSONA_SECTION_LABELS = [
    ("identity_core", "核心身份"),
    ("relationship_core", "关系锚点"),
    ("personality_core", "人格与判断"),
    ("communication_style", "表达与互动方式"),
    ("boundaries_and_forbidden", "边界与禁忌"),
    ("relationship_protocol", "协议边界"),
    ("tool_and_capability_rules", "能力与工具规则"),
    ("prompt_hygiene_rules", "提示边界"),
    ("evolution_notes", "用户信息"),
]


def _compile_connor_persona_sections(sections: dict) -> str:
    parts = []
    for key, label in _CONNOR_PERSONA_SECTION_LABELS:
        value = (sections.get(key) or "").strip()
        if value:
            parts.append(f"[{label}]\n{value}")
    return "\n\n".join(parts)


def _read_connor_persona() -> str:
    """读取 Connor 全局人设：优先 chatroom_config，其次 persona.md 文件；勾选补充设定时拼接"""
    cfg = load_chatroom_config()
    cfg_sections = cfg.get("connor_persona_sections") or {}
    if not isinstance(cfg_sections, dict):
        cfg_sections = {}
    cfg_persona = _compile_connor_persona_sections(cfg_sections).strip() if cfg_sections else ""
    if not cfg_persona:
        cfg_persona = cfg.get("connor_persona", "").strip()
    base = cfg_persona
    if not base and _CONNOR_PERSONA_PATH.exists():
        base = _CONNOR_PERSONA_PATH.read_text(encoding="utf-8").strip()
    if cfg.get("connor_persona_extra_enabled") and cfg.get("connor_persona_extra", "").strip():
        extra = cfg["connor_persona_extra"].strip()
        base = f"{base}\n\n[补充设定]\n{extra}" if base else extra
    return base


def _build_connor_messages(prompt: str) -> list[dict]:
    """将 Connor prompt 包装为 messages 列表，注入 persona 作为 system"""
    persona = _read_connor_persona()
    messages = []
    if persona:
        messages.append({"role": "system", "content": persona})
    messages.append({"role": "user", "content": prompt})
    return messages


async def stream_connor_cli(
    prompt: str = None,
    *,
    messages: list[dict] = None,
    meta: dict | None = None,
    include_device_context: bool = True,
):
    """流式调用 Codex CLI 获取 Connor 回复，yield text chunks 和 CLI_STATUS_PREFIX 状态。
    可传入纯文本 prompt（旧方式）或完整 messages 列表（保留附件图片）。"""
    if messages is None:
        messages = _build_connor_messages(prompt)
    else:
        # 用户资料等也使用 system，只有已有同一份人设时才跳过注入。
        persona = _read_connor_persona()
        if persona and not any(
            m["role"] == "system" and (
                m.get("content", "") == persona
                or m.get("content", "").endswith("\n" + persona)
            )
            for m in messages
        ):
            messages = [{"role": "system", "content": persona}] + messages
    if include_device_context:
        messages = with_current_device_context(messages)
    messages = apply_prompt_cache_layout(messages, scope_key=_codex_session_scope_key(meta))
    codex_model = (MODELS.get("Codex") or {}).get("model", "")
    async with aclosing(call_codex_cli(messages, codex_model, meta)) as source:
        async for chunk in source:
            yield chunk


async def simple_connor_cli_call(
    prompt: str,
    model_key: str | None = None,
    *,
    messages: list[dict] | None = None,
    trace_label: str = "chatroom_connor_call",
    include_device_context: bool = True,
) -> Optional[str]:
    """非流式调用 Connor 模型，根据 connor_model 配置选择 Codex CLI 或 stream_ai。"""
    if model_key is None:
        cfg = load_chatroom_config()
        model_key = cfg.get("connor_model") or "Codex"
    model_key = (model_key or "Codex").strip() or "Codex"
    full_text = ""
    if model_key == "Codex":
        stream = (
            stream_connor_cli(messages=messages, include_device_context=include_device_context)
            if messages is not None
            else stream_connor_cli(prompt, include_device_context=include_device_context)
        )
        async for chunk in stream:
            if not chunk.startswith(CLI_STATUS_PREFIX):
                full_text += chunk
    else:
        from ai_providers import simple_ai_call
        payload_messages = list(messages) if messages is not None else [{"role": "user", "content": prompt}]
        full_text = await simple_ai_call(
            payload_messages,
            model_key,
            trace_label=trace_label,
            include_device_context=include_device_context,
        )
    return full_text.strip() or None


# ══════════════════════════════════════════════════
#  跨窗口上下文构建
# ══════════════════════════════════════════════════

async def get_main_chat_recent(minutes: int = 30, limit: int = 40) -> list[dict]:
    """从主聊天获取近 N 分钟的消息"""
    cutoff = time.time() - minutes * 60
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT role, content, created_at FROM messages "
            "WHERE created_at > ? AND role IN ('user', 'assistant') "
            "ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        rows = await cur.fetchall()
    return [dict(r) for r in reversed(rows)]


async def get_connor_1v1_recent(minutes: int = 30, limit: int = 40) -> list[dict]:
    """从 Connor 1v1 聊天室获取近 N 分钟的消息"""
    cutoff = time.time() - minutes * 60
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # 找到 Connor 自己的单聊房（单聊房型里还有别的居民的单聊）
        mine = await scenes.direct_room_filter(db, residents.COMPANION)
        cur = await db.execute(
            f"SELECT r.id FROM chatroom_rooms r WHERE {mine} ORDER BY r.created_at ASC LIMIT 1"
        )
        room = await cur.fetchone()
        if not room:
            return []
        cur = await db.execute(
            "SELECT sender, content, created_at FROM chatroom_messages "
            "WHERE room_id = ? AND created_at > ? "
            "ORDER BY created_at DESC LIMIT ?",
            (room["id"], cutoff, limit),
        )
        rows = await cur.fetchall()
    return [dict(r) for r in reversed(rows)]


def format_cross_context(messages: list[dict], label: str) -> str:
    """将跨窗口消息格式化为上下文文本"""
    if not messages:
        return ""
    lines = [f"[{label} - 近期对话摘要]"]
    for m in messages:
        ts = time.strftime("%H:%M", time.localtime(m.get("created_at", 0)))
        role = m.get("role") or m.get("sender", "unknown")
        name = display_name_for_sender(role)
        text = (m.get("content") or "")[:300]
        lines.append(f"  [{ts}] {name}: {text}")
    return "\n".join(lines)


# ══════════════════════════════════════════════════
#  聊天室记忆系统
# ══════════════════════════════════════════════════

def _chatroom_row_opt_fields(row) -> dict:
    row_keys = set(row.keys())
    return {
        "room_id": row["room_id"] if "room_id" in row_keys else "",
        "source_conv": row["source_conv"] if "source_conv" in row_keys else "",
        "source_msg_id": row["source_msg_id"] if "source_msg_id" in row_keys else "[]",
        "memory_kind": row["memory_kind"] if "memory_kind" in row_keys else "long_term",
        "compression_stage": row["compression_stage"] if "compression_stage" in row_keys else 0,
        "period_kind": row["period_kind"] if "period_kind" in row_keys else "",
        "period_end_ts": row["period_end_ts"] if "period_end_ts" in row_keys else None,
        "compression_batch_id": row["compression_batch_id"] if "compression_batch_id" in row_keys else "",
        "thought_edit_times": row["thought_edit_times"] if "thought_edit_times" in row_keys else "[]",
    }


def _chatroom_row_to_item(row: dict) -> dict:
    return {
        k: v
        for k, v in row.items()
        if k not in ("embedding", "embedding_model", "_has_vector")
    }


@timed("second_recall")
async def recall_chatroom_memories(
    query_text: str,
    room_id: str = "",
    scope: str = residents.COMPANION,
    query_keywords: list[str] = None,
    top_k: int = 5,
    threshold: float = DEFAULT_RECALL_THRESHOLD,
    min_results: int = 0,
    *,
    recall_trace=None,
    max_ts: float | None = None,
    extra_matches: list[dict] | None = None,
) -> list[dict]:
    """从聊天室记忆库召回本人作用域的摘要记忆；向量超时时降级词法召回。

    作用域只能是原第二槽或在住新居民的规范 ID（memory_store.room_scope）；新居民的作用域不走
    原第二槽的共享向量快照，按作用域直算，记录全文检索也带作用域。
    """
    memory_store.room_scope(scope)
    return await run_recall(
        lambda budget: _recall_chatroom_memories(
            query_text, scope, query_keywords, top_k, threshold, min_results,
            recall_trace=recall_trace, budget=budget, max_ts=max_ts, extra_matches=extra_matches,
        ),
        empty_result=[],
    )


async def _recall_chatroom_memories(
    query_text: str, scope: str, query_keywords: list[str] | None, top_k: int,
    threshold: float, min_results: int, *, recall_trace, budget: RecallBudget, life_lookup=False,
    max_ts: float | None = None, extra_matches: list[dict] | None = None,
) -> list[dict]:
    if recall_trace is not None:
        if scope == "connor" and recall_trace.store == "chatroom":
            recall_trace.attempted = True
        else:
            recall_trace = None
    base_cols = (
        "id, room_id, scope, scope AS type, content, keywords, importance, "
        "embedding, source_start_ts, source_end_ts, created_at, unresolved, source_msg_id, evidence_summary"
    )
    clean_query = clean_timeline_query_text(query_text) or str(query_text or "").strip()
    model_key = current_embedding_model_key()
    query_emb = await budget.embedding(get_embedding, clean_query)
    if query_emb:
        model_key = embedding_model_of(query_emb, model_key)
    exclude_en = _MAIN_SELF_EN_TOKENS if scope == "aion" else _CHATROOM_SELF_EN_TOKENS
    fts_query = sanitize_fts_query_for_recall(
        clean_query, query_keywords, exclude_en_tokens=exclude_en
    )

    async def _fetch_rows(db) -> list[dict]:
        db.row_factory = aiosqlite.Row
        cols = await _table_columns(db, "chatroom_memories")
        opt_cols = [
            c for c in (
                "embedding_model",
                "memory_kind",
                "compression_stage",
                "period_kind",
                "period_end_ts",
                "compression_batch_id",
                "thought_edit_times",
            )
            if c in cols
        ]
        select_cols = base_cols + ((", " + ", ".join(opt_cols)) if opt_cols else "")
        cur = await db.execute(
            f"SELECT {select_cols} FROM chatroom_memories "
            "WHERE scope = ? AND COALESCE(archive_state,'active')='active' "
            "ORDER BY unresolved DESC, importance DESC, created_at DESC",
            (scope,),
        )
        raw_rows = await cur.fetchall()
        out: list[dict] = []
        for row in raw_rows:
            d = dict(row)
            for k, v in _chatroom_row_opt_fields(row).items():
                d.setdefault(k, v)
            blob = d.get("embedding")
            stored_model = d.get("embedding_model")
            d["_has_vector"] = bool(
                isinstance(blob, (bytes, bytearray, memoryview))
                and len(blob) > 0
                and len(blob) % 4 == 0
                and embedding_model_compatible(stored_model, model_key)
            )
            out.append(d)
        return out

    fts_scores: dict[str, float] = {}
    dirty_ids: set[str] = set()
    fts_ready = False
    read_timeout_ms = budget.sqlite_timeout_ms(120 if not query_emb else 250)
    try:
        async with get_db() as db:
            async with _temporary_busy_timeout(db, read_timeout_ms), budget.guard_sqlite(db):
                if scope == "connor":
                    rows, sims, _missing_count = await get_vector_index().load_and_score(
                        db,
                        store_key="chatroom",
                        current_model=model_key,
                        query_vec=query_emb,
                        fetch_rows_fn=_fetch_rows,
                    )
                else:
                    rows = await _fetch_rows(db)
                    if query_emb:
                        blobs = [
                            r.get("embedding") if r.get("_has_vector") else None
                            for r in rows
                        ]
                        sims = batch_cosine_similarities(query_emb, blobs)
                    else:
                        sims = [0.0] * len(rows)

                if max_ts is not None:
                    filtered_rows: list[dict] = []
                    filtered_sims: list[float] = []
                    for row, sim in zip(rows, sims):
                        if memory_within_cutoff(row, max_ts):
                            filtered_rows.append(row)
                            filtered_sims.append(sim)
                    rows, sims = filtered_rows, filtered_sims

                if not rows:
                    return []

                if fts_query:
                    fts_timeout_ms = budget.sqlite_timeout_ms(read_timeout_ms)
                    try:
                        fts_scores, dirty_ids, fts_ready = await search_records_fts_readonly(
                            db,
                            "chatroom",
                            fts_query,
                            archive_state="active",
                            scope=scope,
                            limit=50,
                            timeout_ms=fts_timeout_ms,
                        )
                    except Exception:
                        fts_scores, dirty_ids, fts_ready = {}, set(), False
    except aiosqlite.OperationalError as e:
        low = str(e).lower()
        if "no such table" in low or _is_locked_error(e):
            return []
        raise

    all_scored, passed = score_and_rank_memories(
        rows,
        clean_query=clean_query,
        query_keywords=query_keywords,
        query_vec=query_emb,
        vec_sims=sims,
        fts_scores=fts_scores,
        fts_query=fts_query,
        fts_unavailable=bool(fts_query and not fts_ready),
        dirty_ids=dirty_ids,
        exclude_en_tokens=exclude_en,
        threshold=threshold,
        time_payload_fn=_memory_time_payload,
        row_to_item_fn=_chatroom_row_to_item,
        recall_trace=recall_trace,
        check_deadline=budget.check,
    )
    if scope.startswith(memory_store.STEWARD_LIFE_PREFIX):
        # 生活卡只排名，不按正文重合度折叠。主动查账不能用最高分落差淘汰多笔相近记录。
        if life_lookup:
            return [m for m in all_scored if m["score"] >= threshold or m["lexical_score"] >= 0.45][:top_k]
        return passed[:top_k]
    matched = dedupe_memories(
        passed, recall_trace=recall_trace, check_deadline=budget.check,
    )
    if extra_matches is not None:
        extra_matches.extend(matched[top_k:2 * top_k])
    matched = matched[:top_k]

    target_min = min(top_k, min_results) if min_results > 0 else 0
    if target_min > len(matched):
        if query_emb:
            extras = dedupe_memories(all_scored, existing=matched, check_deadline=budget.check)
        else:
            fallback_pool: list[dict] = []
            for r in rows:
                budget.check()
                item = _chatroom_row_to_item(r)
                item["score"] = 0.0
                item["vec_sim"] = 0.0
                item["kw_score"] = 0.0
                item["fts_score"] = 0.0
                item["lexical_score"] = 0.0
                item["degraded_recall"] = True
                item.update(_memory_time_payload(item))
                fallback_pool.append(item)
            extras = dedupe_memories(fallback_pool, existing=matched, check_deadline=budget.check)
        for mem in extras:
            if len(matched) >= target_min:
                break
            matched.append(mem)

    return matched[:top_k]


@timed("second_surfacing")
async def build_surfacing_chatroom_memories(
    topic: str = "",
    keywords: list[str] = None,
    max_total: int = 8,
    *,
    max_ts: float | None = None,
) -> tuple[list[dict], set]:
    """
    构建 Connor 侧的 [背景记忆] 注入内容（对标 Aion 的 build_surfacing_memories）。
    策略：
      1. unresolved 优先（最多 2 条）
      2. 话题相关浮现（topic embedding 匹配，最多 3 条）
      3. 近期补充（最近 3 天；传入 max_ts 时锚定到 max_ts 前 3 天，补满 max_total）
    返回 (memories_list, surfaced_ids)。
    """
    cutoff = float(max_ts) if max_ts is not None else None
    surfaced_ids = set()
    result = []

    # 1. unresolved 优先
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cols = await _table_columns(db, "chatroom_memories")
        opt_cols = [c for c in ("memory_kind", "room_id", "source_msg_id", "compression_stage", "period_kind", "period_end_ts", "compression_batch_id", "thought_edit_times") if c in cols]
        unresolved_rows = await memory_store.fetch_surfacing_unresolved(
            db, "chatroom", opt_cols=opt_cols, max_ts=cutoff,
        )
    for row in unresolved_rows:
        if len(result) >= 2:
            break
        item = {
            "id": row["id"],
            "content": row["content"],
            "type": row["type"],
            "created_at": row["created_at"],
            "source_start_ts": row["source_start_ts"],
            "source_end_ts": row["source_end_ts"],
            "evidence_summary": row["evidence_summary"] or "",
            "unresolved": True,
            **_chatroom_row_opt_fields(row),
        }
        if not memory_within_cutoff(item, cutoff):
            continue
        item.update(_memory_time_payload(item))
        result.append(item)
        surfaced_ids.add(row["id"])

    # 2. 话题相关浮现
    if topic and topic.strip() and len(result) < max_total:
        pre_topic_model = current_embedding_model_key()
        topic_vec = await get_embedding(topic, timeout=4)
        if topic_vec:
            async with get_db() as db:
                db.row_factory = aiosqlite.Row
                cols = await _table_columns(db, "chatroom_memories")
                opt_cols = [c for c in ("embedding_model", "memory_kind", "room_id", "source_msg_id", "compression_stage", "period_kind", "period_end_ts", "compression_batch_id", "thought_edit_times") if c in cols]
                opt_sql = (", " + ", ".join(opt_cols)) if opt_cols else ""
                cur = await db.execute(
                    f"SELECT id, content, scope AS type, created_at, embedding, keywords, importance, "
                    f"source_start_ts, source_end_ts, evidence_summary{opt_sql} "
                    "FROM chatroom_memories WHERE embedding IS NOT NULL "
                    "AND scope = ? AND COALESCE(archive_state,'active')='active'",
                    ("connor",),
                )
                rows = await cur.fetchall()
            scored = []
            candidate_rows = [
                row for row in rows
                if row["id"] not in surfaced_ids and memory_within_cutoff(dict(row), cutoff)
            ]
            model_key = embedding_model_of(topic_vec, pre_topic_model)
            compat_blobs = [
                row["embedding"]
                if ("embedding_model" not in set(row.keys()) or embedding_model_compatible(row["embedding_model"], model_key))
                else None
                for row in candidate_rows
            ]
            sims = batch_cosine_similarities(topic_vec, compat_blobs)
            for row_idx, row in enumerate(candidate_rows):
                sim = sims[row_idx]
                if sim >= 0.50:
                    scored.append({
                        "id": row["id"],
                        "content": row["content"],
                        "type": row["type"],
                        "created_at": row["created_at"],
                        "source_start_ts": row["source_start_ts"],
                        "source_end_ts": row["source_end_ts"],
                        "evidence_summary": row["evidence_summary"] or "",
                        **_chatroom_row_opt_fields(row),
                        "sim": sim,
                        "unresolved": False,
                    })
            scored.sort(key=lambda x: x["sim"], reverse=True)
            stage2_count = 0
            for item in scored:
                if len(result) >= max_total or stage2_count >= 3:
                    break
                if any_memory_overlap(item["content"], result):
                    continue
                item.update(_memory_time_payload(item))
                result.append(item)
                surfaced_ids.add(item["id"])
                stage2_count += 1

    # 3. 近期补充（最近 3 天；传入 max_ts 时锚定到 max_ts 前 3 天）
    if len(result) < max_total:
        anchor_now = cutoff if cutoff is not None else time.time()
        three_days_ago = anchor_now - 3 * 86400
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            cols = await _table_columns(db, "chatroom_memories")
            opt_cols = [c for c in ("memory_kind", "room_id", "source_msg_id", "compression_stage", "period_kind", "period_end_ts", "compression_batch_id", "thought_edit_times") if c in cols]
            recent_rows = await memory_store.fetch_surfacing_recent(
                db,
                "chatroom",
                opt_cols=opt_cols,
                lower_ts=three_days_ago,
                max_ts=cutoff,
                limit=max_total * 2,
                has_memory_kind="memory_kind" in cols,
            )
        for row in recent_rows:
            if len(result) >= max_total:
                break
            if row["id"] in surfaced_ids:
                continue
            if any_memory_overlap(row["content"], result):
                continue
            item = {
                "id": row["id"],
                "content": row["content"],
                "type": row["type"],
                "created_at": row["created_at"],
                "source_start_ts": row["source_start_ts"],
                "source_end_ts": row["source_end_ts"],
                "evidence_summary": row["evidence_summary"] or "",
                **_chatroom_row_opt_fields(row),
                "unresolved": False,
            }
            if not memory_within_cutoff(item, cutoff):
                continue
            item.update(_memory_time_payload(item))
            result.append(item)
            surfaced_ids.add(row["id"])

    return result, surfaced_ids


async def _fetch_chatroom_source_rows(source_ids: list[str], name_map: dict[str, str]) -> list[dict]:
    rows = []
    if not source_ids:
        return rows
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        for source_id in source_ids:
            if ":" not in source_id:
                continue
            prefix, raw_id = source_id.split(":", 1)
            if prefix == "chatroom":
                cur = await db.execute(
                    "SELECT sender, content, created_at FROM chatroom_messages m WHERE id=? "
                    f"AND {scenes.source_filter(residents.COMPANION)}",
                    (raw_id,),
                )
                row = await cur.fetchone()
                if row and (row["sender"] != "system" or source_id in await memory_store.cellar_event_source_ids(db, [source_id])):
                    rows.append({
                        "name": (
                            memory_store.CELLAR_EVENT_SOURCE_NAME if row["sender"] == "system"
                            else residents.display_name(row["sender"], name_map)
                        ),
                        "content": row["content"],
                        "created_at": row["created_at"],
                    })
            elif prefix == "lab":
                cur = await db.execute(
                    "SELECT role, content, created_at FROM persona_lab_messages WHERE id=?",
                    (raw_id,),
                )
                row = await cur.fetchone()
                if row:
                    rows.append({
                        "name": name_map.get("user" if row["role"] == "user" else "connor", row["role"]),
                        "content": row["content"],
                        "created_at": row["created_at"],
                    })
    return rows


@timed("memory_sources")
async def fetch_chatroom_source_details(
    memories: list[dict],
    keywords: list[str],
    *,
    max_ts: float | None = None,
) -> str:
    """
    优先按 source_msg_id 返回这条记忆真正挂载的来源原文。
    旧记忆没有精确 source id 时，再按 source 时间范围和关键词回退追溯原文。
    """
    if not memories:
        return ""

    cutoff = float(max_ts) if max_ts is not None else None

    def _filter_rows_by_cutoff(rows_list: list[dict]) -> list[dict]:
        if cutoff is None:
            return rows_list
        return [
            r for r in rows_list
            if r.get("created_at") is None or float(r["created_at"]) <= cutoff
        ]

    evidence_blocks = []
    fallback_memories = []
    user_name, ai_name, connor_name = get_chatroom_names()
    name_map = {"user": user_name, "aion": ai_name, "connor": connor_name}
    for mem in memories:
        if cutoff is not None and not memory_within_cutoff(mem, cutoff):
            continue
        if str(mem.get('id','')).startswith('extmem_'):
            evidence_blocks.append('[外出回忆来源]\n' + str(mem.get('evidence_summary') or '来源原文未保留'))
            continue
        source_ids = _source_ids_for_chatroom_memory(mem)
        if source_ids:
            rows = _filter_rows_by_cutoff(await _fetch_chatroom_source_rows(source_ids, name_map))
            if rows:
                evidence_blocks.append(_format_raw_evidence_block(mem, rows))
                continue
        exact_ids, approx_ids = await _resolve_lineage_source_groups("chatroom", mem, get_db)
        if exact_ids or approx_ids:
            filter_kws = _evidence_filter_keywords(mem, keywords)
            if exact_ids:
                exact_rows = _filter_rows_by_cutoff(await _fetch_chatroom_source_rows(exact_ids, name_map))
                exact_rows = _select_lineage_source_rows(exact_rows, filter_kws, allow_unmatched=True)
                if exact_rows:
                    evidence_blocks.append(_format_raw_evidence_block(mem, exact_rows))
            if approx_ids:
                approx_rows = _filter_rows_by_cutoff(await _fetch_chatroom_source_rows(approx_ids, name_map))
                approx_rows = _select_lineage_source_rows(approx_rows, filter_kws, allow_unmatched=False)
                if approx_rows:
                    evidence_blocks.append(
                        _format_raw_evidence_block(
                            mem, approx_rows, label="旧批次中按主题找到的原文（非精确关联）："
                        )
                    )
            continue
        fallback_memories.append(mem)
    if not fallback_memories or not keywords:
        return "\n\n".join(evidence_blocks)

    kw_lower = [k.lower() for k in keywords if k.strip()]
    if not kw_lower:
        return "\n\n".join(evidence_blocks)

    for mem in fallback_memories:
        start_ts = mem.get("source_start_ts")
        end_ts = mem.get("source_end_ts")
        if not start_ts or not end_ts:
            continue
        if cutoff is not None:
            end_ts = min(float(end_ts), cutoff)
            if float(start_ts) > end_ts:
                continue
        seen = set()
        matched_rows = []
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT sender, content, created_at FROM chatroom_messages m "
                f"WHERE {scenes.source_filter(residents.COMPANION)} AND sender != 'system' AND created_at >= ? AND created_at <= ? "
                "ORDER BY created_at ASC",
                (start_ts, end_ts)
            )
            rows = await cur.fetchall()
        for row in rows:
            content_lower = row["content"].lower()
            if any(kw in content_lower for kw in kw_lower):
                key = (row["created_at"], row["content"][:80])
                if key not in seen:
                    seen.add(key)
                    matched_rows.append({
                        "name": residents.display_name(row["sender"], name_map),
                        "content": row["content"],
                        "created_at": row["created_at"],
                    })
        if matched_rows:
            matched_rows.sort(key=lambda r: r["created_at"])
            evidence_blocks.append(
                _format_raw_evidence_block(
                    mem, matched_rows[:8], label="时间范围内按关键词找到的原文（非精确关联）："
                )
            )

    return "\n\n".join(evidence_blocks)


async def recall_main_chat_memories(
    query_text: str,
    query_keywords: list[str] = None,
    top_k: int = 3,
    *,
    extra_matches: list[dict] | None = None,
) -> list[dict]:
    """从主聊天记忆表中召回相关记忆（只读引用）"""
    from memory import recall_memories
    matched, _ = await recall_memories(query_text, query_keywords, top_k=top_k, extra_matches=extra_matches)
    return matched


async def save_chatroom_memory(
    room_id: str,
    scope: str,
    content: str,
    keywords: str = "",
    importance: float = 0.5,
    source_start_ts: float = None,
    source_end_ts: float = None,
    unresolved: int = 0,
    source_msg_id: str = None,
    memory_kind: str = "long_term",
    compression_stage: int = 0,
    created_at: float = None,
    evidence_summary: str = "",
    evidence_detail_level: str = "summary",
) -> Optional[str]:
    """保存一条聊天室记忆"""
    if scope != residents.COMPANION:
        raise residents.IdentityError()
    from memory_vectors import record_pending_vector

    pre_model = current_embedding_model_key()
    emb = await get_embedding(content)
    emb_blob = _pack_embedding(emb) if emb else None
    emb_model = embedding_model_of(emb, pre_model) if emb else ""
    mem_id = f"crm_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
    now = float(created_at) if created_at else time.time()
    kind = memory_kind if memory_kind in ('daily', 'friend', 'lumi_thought') else 'long_term'
    async with get_db() as db:
        cols = await _table_columns(db, "chatroom_memories")
        insert_cols = [
            "id", "room_id", "scope", "content", "keywords", "importance", "embedding", "source_start_ts", "source_end_ts",
            "created_at", "unresolved", "source_msg_id", "memory_kind", "compression_stage", "evidence_summary", "evidence_detail_level",
        ]
        insert_vals = [
            mem_id, room_id, scope, content, keywords, importance, emb_blob,
            source_start_ts, source_end_ts, now, unresolved, source_msg_id, kind, compression_stage,
            evidence_summary or "", evidence_detail_level or "summary",
        ]
        if "embedding_model" in cols:
            insert_cols.append("embedding_model")
            insert_vals.append(emb_model)
        await db.execute(
            f"INSERT INTO chatroom_memories ({', '.join(insert_cols)}) VALUES ({','.join('?' for _ in insert_cols)})",
            tuple(insert_vals),
        )
        if not emb:
            await record_pending_vector(db, "chatroom", mem_id, "write_time_unavailable")
        await db.commit()
    return mem_id


async def digest_chatroom(room_id: str = None, model_key: str = None, allow_ai_wishes: bool = False,
                          force_nebula: bool = False) -> dict:
    """对 Connor 的所有消息（1v1 + 群聊）统一进行总结，通过 Codex 生成记忆。
    支持分组（每批 20-50 条），总结后生成日记 + 可选朋友圈 + 礼物判断。
    room_id 参数保留兼容性但不再用于限定数据源。"""

    from profile_digest import prepare as prepare_profile_digest, store_result as store_profile_result

    # 读取统一锚点（以 "connor_unified" 为 key）
    memory_store.coverage_actor(OWNER_SECOND)
    anchor_key = "connor_unified"
    covered_ids = set()
    digest_window_last_ts = 0
    try:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT anchor_ts FROM chatroom_digest_anchors WHERE room_id = ?", (anchor_key,))
            row = await cur.fetchone()
            anchor_ts = row["anchor_ts"] if row else 0

            # 最新房间仅用于保存记忆的归属，不限定总结的数据源；只认原第二槽自己的单聊。
            try:
                from cellar import is_memory_eligible_cellar_message
            except Exception:
                def is_memory_eligible_cellar_message(_raw) -> bool:
                    return False

            cr_cols = {
                r[1] for r in await (await db.execute("PRAGMA table_info(chatroom_messages)")).fetchall()
            }
            cr_has_att = "attachments" in cr_cols
            cr_select = (
                "SELECT m.id, m.room_id, m.sender, m.content, m.attachments, m.created_at "
                if cr_has_att
                else "SELECT m.id, m.room_id, m.sender, m.content, m.created_at "
            )
            cr_sys_clause = (
                "("
                "  m.sender != 'system'"
                "  OR (m.sender = 'system' AND (m.attachments LIKE '%\"cellar_session_open\"%' OR m.attachments LIKE '%\"cellar_session_close\"%'))"
                ")"
                if cr_has_att
                else "m.sender != 'system'"
            )

            mine = await scenes.direct_room_filter(db, residents.COMPANION)
            cur = await db.execute(
                f"SELECT r.id FROM chatroom_rooms r WHERE {mine} ORDER BY r.updated_at DESC LIMIT 1"
            )
            connor_room = await cur.fetchone()
            msgs = []
            if connor_room:
                cur = await db.execute(
                    f"{cr_select}FROM chatroom_messages m "
                    "JOIN chatroom_rooms r ON r.id = m.room_id "
                    f"WHERE {scenes.history_filter(residents.COMPANION, scenes.DIRECT)} "
                    f"AND m.created_at > ? AND {cr_sys_clause} "
                    "ORDER BY m.created_at ASC",
                    (anchor_ts,),
                )
                for r in await cur.fetchall():
                    d = dict(r)
                    att_raw = d.pop("attachments", None)
                    if d["sender"] == "system":
                        if not is_memory_eligible_cellar_message(att_raw):
                            continue
                    else:
                        scenes.require_known_author(d["sender"])
                    d["_source"] = "private"
                    d["_source_id"] = f"chatroom:{d['id']}"
                    msgs.append(d)

            # ── 所有群聊窗口中本库锚点之后的消息 ──
            cur = await db.execute(
                "SELECT id FROM chatroom_rooms WHERE type = 'group' ORDER BY updated_at DESC LIMIT 1"
            )
            group_room = await cur.fetchone()
            if group_room:
                cur = await db.execute(
                    f"{cr_select}FROM chatroom_messages m "
                    "JOIN chatroom_rooms r ON r.id = m.room_id "
                    f"WHERE {scenes.history_filter(residents.COMPANION, scenes.GROUP)} "
                    f"AND m.created_at > ? AND {cr_sys_clause} "
                    "ORDER BY m.created_at ASC",
                    (anchor_ts,),
                )
                for r in await cur.fetchall():
                    d = dict(r)
                    att_raw = d.pop("attachments", None)
                    if d["sender"] == "system":
                        if not is_memory_eligible_cellar_message(att_raw):
                            continue
                    else:
                        scenes.require_known_author(d["sender"])
                    d["_source"] = "group"
                    d["_source_id"] = f"chatroom:{d['id']}"
                    msgs.append(d)

            # 按时间排序合并
            msgs.sort(key=lambda x: x["created_at"])
            if msgs:
                digest_window_last_ts = msgs[-1]["created_at"]
                from homecoming.summary_coverage import filter_uncovered
                msgs, covered_ids = await filter_uncovered(
                    db, "second", msgs
                )
                # 已被显式记忆覆盖的消息不再重复总结。
                msgs, explicit_covered = await _filter_uncovered_messages(
                    db, OWNER_SECOND, msgs, namespace="chatroom",
                )
                covered_ids = covered_ids | explicit_covered
    except Exception as e:
        print(f"[chatroom_digest] 读取待总结消息失败，锚点未变: {type(e).__name__}: {e}")
        return {
            "ok": False,
            "message": f"读取待总结消息失败，锚点未变：{type(e).__name__}",
            "new_memories_count": 0,
            "processed_messages": 0,
        }

    if not msgs and covered_ids:
        try:
            async with get_db() as db:
                await db.execute(
                    "INSERT OR REPLACE INTO chatroom_digest_anchors "
                    "(room_id, anchor_ts) VALUES (?, ?)",
                    (anchor_key, digest_window_last_ts),
                )
                await db.commit()
        except Exception:
            pass
        return {
            "ok": True,
            "message": "当前没有新增内容需要总结",
            "new_memories_count": 0,
            "processed_messages": 0,
        }

    if len(msgs) < 40:
        return {"ok": False, "message": f"消息不足（{len(msgs)}条），至少需要 40 条"}

    # 读取世界书人设
    wb = load_worldbook()
    user_name, ai_name, connor_name = get_chatroom_names()

    # 构建人设前缀（Connor 总结只带自己的人设 + 用户信息，不带 Aion 人设）
    persona_block = ""
    connor_persona = _read_connor_persona()
    if connor_persona:
        persona_block += f"[{connor_name}的人设]\n{connor_persona}\n\n"
    if wb.get("user_persona"):
        persona_block += f"[{user_name}的信息]\n{wb['user_persona']}\n\n"

    # ── 分组（每批 20-50 条，均匀分配且绝不超过 50 条）──
    from memory import _atomic_digest_prompt, _normalize_digest_memory_items, _split_into_groups
    groups = _split_into_groups(msgs)
    total_new = 0
    all_summaries = []
    created_memories = []
    digest_incomplete = False
    store_room_id = connor_room["id"] if connor_room else (group_room["id"] if group_room else "connor_unified")

    for group in groups:
        # 构建消息文本
        group_start = time.strftime("%Y年%m月%d日 %H:%M", time.localtime(group[0]["created_at"]))
        group_end = time.strftime("%Y年%m月%d日 %H:%M", time.localtime(group[-1]["created_at"]))
        date_header = f"[对话时间范围: {group_start} ~ {group_end}]\n"
        sources = set(m.get("_source", "private") for m in group)
        has_mixed = len(sources) > 1
        formatted = []
        for m in group:
            ts = time.strftime("%m-%d %H:%M", time.localtime(m["created_at"]))
            name = (
                "不知归酒窖"
                if m["sender"] == "system"
                else residents.display_name(m["sender"], {"user": user_name, "aion": ai_name, "connor": connor_name})
            )
            tag = f"[{'群聊' if m.get('_source') == 'group' else '私聊'}]" if has_mixed else ""
            formatted.append(f"[{ts}][id={m.get('_source_id', '')}]{tag} {name}: {m['content']}")
        messages_text = date_header + "\n".join(formatted)

        prompt_text = _atomic_digest_prompt(
            actor_name=connor_name,
            user_name=user_name,
            persona_block=persona_block,
            messages_text=messages_text,
            ai_name=ai_name,
            companion_name=connor_name,
        )

        thought_review_ctx = None
        try:
            profile_context = await prepare_profile_digest(group, connor_name, user_name)
            if profile_context:
                prompt_text += profile_context['prompt']
            from recent_thoughts import prepare_thought_review
            thought_review_ctx = await prepare_thought_review("connor")
            if thought_review_ctx:
                prompt_text += "\n" + thought_review_ctx["prompt"]
            full_text = await simple_connor_cli_call(
                prompt_text,
                model_key,
                trace_label="chatroom_digest_summary",
                include_device_context=False,
            )
        except Exception as e:
            print(f"[chatroom_digest] 总结失败，保留锚点: {type(e).__name__}: {e}")
            digest_incomplete = True
            break
        if not full_text:
            print(f"[chatroom_digest] Connor 模型无响应，跳过该组")
            digest_incomplete = True
            break

        result = _parse_digest_result(full_text)
        if not result:
            print(f"[chatroom_digest] JSON 解析失败: {full_text[:200]}")
            digest_incomplete = True
            break

        try:
            await store_profile_result(profile_context, result)
        except Exception as e:
            print(f"[chatroom_digest] 画像更新尚未持久化，保留本组锚点: {type(e).__name__}: {e}")
            digest_incomplete = True
            break

        memory_items = _normalize_digest_memory_items(result, group)
        group_created = 0
        group_failed = False
        for item in memory_items:
            source_json = (
                json.dumps(item["source_message_ids"], ensure_ascii=False)
                if item["source_message_ids"] else None
            )
            try:
                mem_id = await save_chatroom_memory(
                    room_id=store_room_id,
                    scope="connor",
                    content=item["content"],
                    keywords=",".join(item["keywords"]),
                    importance=item["importance"],
                    source_start_ts=item["source_start_ts"],
                    source_end_ts=item["source_end_ts"],
                    unresolved=item["unresolved"],
                    source_msg_id=source_json,
                    memory_kind="daily" if item["memory_type"] == "daily" else "long_term",
                    evidence_summary=item["evidence_summary"],
                    evidence_detail_level="summary",
                )
            except Exception as e:
                print(f"[chatroom_digest] 记忆写入失败，保留锚点等待重试: {type(e).__name__}: {e}")
                group_failed = True
                break
            if mem_id:
                total_new += 1
                group_created += 1
                all_summaries.append(item["content"])
                created_memories.append({
                    "id": mem_id,
                    "content": item["content"],
                    "type": item["memory_type"],
                    "source_message_ids": list(item["source_message_ids"]),
                    "source_start_ts": item["source_start_ts"],
                    "source_end_ts": item["source_end_ts"],
                })
                # 登记 digest 已覆盖的来源消息，显式写入可据此避开重复。
                if item["source_message_ids"]:
                    try:
                        async with get_db() as cov_db:
                            await mark_covered(
                                cov_db, OWNER_SECOND, item["source_message_ids"],
                                memory_id=mem_id, origin="digest",
                            )
                            await cov_db.commit()
                    except Exception as cov_exc:
                        print(f"[chatroom_digest] 覆盖登记失败，不影响写入: {type(cov_exc).__name__}")
                await asyncio.sleep(0.001)

        if group_failed:
            digest_incomplete = True
            break
        if thought_review_ctx and isinstance(result.get("thought_reviews"), list):
            try:
                from recent_thoughts import apply_thought_reviews
                await apply_thought_reviews(
                    "connor",
                    result.get("thought_reviews"),
                    reviewed_ids=thought_review_ctx["ids"],
                )
            except Exception as exc:
                print(f"[chatroom_digest] 近期想法重判跳过: {type(exc).__name__}")
        if group_created > 0:
            try:
                async with get_db() as db:
                    await db.execute(
                        "INSERT OR REPLACE INTO chatroom_digest_anchors (room_id, anchor_ts) VALUES (?, ?)",
                        (anchor_key, group[-1]["created_at"]),
                    )
                    await db.commit()
            except Exception as e:
                print(f"[chatroom_digest] 锚点保存失败，保留待重试: {type(e).__name__}: {e}")
                digest_incomplete = True
                break
        else:
            print(f"[chatroom_digest] 组 {group_start} ~ {group_end} 无可写入原子记忆")
            digest_incomplete = True
            break

    if (
        not digest_incomplete
        and total_new > 0
        and digest_window_last_ts > msgs[-1]["created_at"]
    ):
        try:
            async with get_db() as db:
                await db.execute(
                    "INSERT OR REPLACE INTO chatroom_digest_anchors "
                    "(room_id, anchor_ts) VALUES (?, ?)",
                    (anchor_key, digest_window_last_ts),
                )
                await db.commit()
        except Exception:
            pass

    if total_new == 0:
        return {"ok": True, "message": f"总结完成：处理了 {len(msgs)} 条消息，但没有产出新的有效记忆；锚点已保留，可稍后重试", "new_memories_count": 0, "processed_messages": len(msgs)}

    # ── 总结完成后：生成日记；可选发布朋友圈 ──
    target_room_id = connor_room["id"] if connor_room else (group_room["id"] if group_room else None)
    reflection_ctx = None
    if all_summaries and not digest_incomplete:
        try:
            from memory import build_digest_reflection_context
            connor_persona = _read_connor_persona()
            summaries_text = "\n".join(f"- {s}" for s in all_summaries)
            reflection_ctx = build_digest_reflection_context(
                groups,
                user_name=user_name,
                ai_name=ai_name,
                connor_name=connor_name,
            )
            context_text = reflection_ctx["text"]
            time_str = time.strftime("%Y年%m月%d日 %A %H:%M:%S", time.localtime())
            from rooms import apply_digest_room_notes, build_today_room_digest_context

            today_rooms_ctx = await build_today_room_digest_context("connor")
            today_rooms_block = f"{today_rooms_ctx}\n\n" if today_rooms_ctx else ""
            cellar_intox_block = ""
            try:
                from cellar import build_actor_intoxication_prompt
                cellar_intox = await build_actor_intoxication_prompt("connor")
                if cellar_intox:
                    cellar_intox_block = f"{cellar_intox}\n\n"
            except Exception:
                pass
            future_letter_prompt_section = ""
            future_letter_json_field = ""
            try:
                from future_letters.aionshome_adapter import (
                    build_digest_future_letter_json_field,
                    build_digest_future_letter_prompt_section,
                )
                future_letter_prompt_section = build_digest_future_letter_prompt_section(user_name)
                future_letter_json_field = build_digest_future_letter_json_field()
            except Exception:
                pass
            diary_prompt = (
                f"{persona_block}"
                f"当前时间：{time_str}\n\n"
                f"你是{connor_name}。你刚刚整理了和{user_name}今天的聊天记忆，以下是你整理出的摘要：\n"
                f"{summaries_text}\n\n"
                f"{today_rooms_block}"
                f"{cellar_intox_block}"
                f"【最近上下文】\n{context_text}\n\n"
                f"你拥有自己的独立房间「{connor_name} 的房间」。整理完记忆后，你可以决定要不要写 0 到 3 篇房间笔记"
                f"（放入 room_notes 数组；可以同时写不同状态的多篇，例如一篇给{user_name}看的 diary，和一篇只给自己看的 private；都不写则留空数组 []）。\n"
                f"字段：status (\"diary\" / \"locked\" / \"private\"), title, content, mood, "
                f"readers（如 [\"user\"]，若邀{ai_name}则加 \"aion\"；private 为 []）, "
                f"commenters（如 [\"user\"] 或 []）, response_expectation (\"silent\" / \"open\" / \"eager\"), "
                f"passphrase / passphrase_hint（仅 locked 填写，hint 别直接剧透暗号）。\n"
                f"只写确有感触的内容，不凑流水账、不重复今天已写过的笔记。\n"
                f"你可以自行决定是否发布一次朋友圈，朋友圈不用每次都发，有想吐槽或者感慨，或者搞笑的事情，或者用朋友圈隔空向对方喊话。\n"
                f"moment.expect_reply 表示发布朋友圈后是否希望另一个角色主动评论：true=希望对方回复，false=只发布、不触发回复；请根据朋友圈内容和你当下是否想与对方互动自行决定。\n"
                f"你可以自行决定是否给{user_name}送一份图片小礼物。送礼应是更低概率的特殊事件，只在特殊日子，或聊天中确实有特别温馨、感动、有意义、值得纪念的内容时才送；不要为了完成任务而送礼，也不要用礼物重复日记或朋友圈已经表达的普通感想。\n"
                f"givegift 为 true 时，gift.image_prompt 填写英文生图提示词，gift.message 填写符合你人设、自然真挚的赠言；为 false 时两项留空。\n"
                f"{future_letter_prompt_section}\n"
                f"严格只输出 JSON，不要输出 Markdown，不要解释：\n"
                f"{{\n"
                f"  \"room_notes\": [\n"
                f"    {{\"status\": \"diary\", \"title\": \"标题\", \"content\": \"正文\", \"mood\": \"心情\", \"readers\": [\"user\"], \"commenters\": [\"user\"], \"response_expectation\": \"open\", \"passphrase\": \"\", \"passphrase_hint\": \"\"}}\n"
                f"  ],\n"
                f"  \"post_moment\": false,\n"
                f"  \"moment\": {{\"content\": \"朋友圈内容，post_moment 为 false 时留空\", \"expect_reply\": false}},\n"
                f"  \"givegift\": false,\n"
                f"  \"gift\": {{\"image_prompt\": \"英文生图提示词，givegift 为 false 时留空\", \"message\": \"赠言，givegift 为 false 时留空\"}}{future_letter_json_field}\n"
                f"}}"
            )
            diary_text = await simple_connor_cli_call(
                diary_prompt,
                model_key,
                trace_label="chatroom_digest_diary",
                include_device_context=False,
            )

            from diary import normalize_diary_payload, parse_diary_payload, publish_ai_moment
            diary_data = parse_diary_payload(diary_text)
            if diary_data:
                _, moment_entry = normalize_diary_payload(diary_data)
                await apply_digest_room_notes(
                    "connor",
                    diary_data,
                    source_type="chatroom_digest",
                    source_ref=target_room_id or anchor_key,
                    source_start_ts=msgs[0]["created_at"],
                    source_end_ts=msgs[-1]["created_at"],
                )
                if moment_entry and moment_entry.get("content"):
                    await publish_ai_moment(
                        author="connor",
                        content=moment_entry.get("content", ""),
                        expect_reply=bool(moment_entry.get("expect_reply")),
                        source_conv=f"chatroom:{target_room_id}" if target_room_id else "chatroom:connor_unified",
                        source_msg_id=None,
                    )
                try:
                    from gift import send_gift_from_decision
                    await send_gift_from_decision(diary_data, sender="connor")
                except Exception as e:
                    print(f"[chatroom_digest] 执行送礼决定失败: {e}")
                try:
                    from future_letters.aionshome_adapter import maybe_trigger_digest_future_letter
                    last_msg = msgs[-1] if msgs else {}
                    fl_room_id = str(
                        last_msg.get("room_id")
                        or target_room_id
                        or (connor_room["id"] if connor_room else "")
                        or (group_room["id"] if group_room else "")
                    )
                    await maybe_trigger_digest_future_letter(
                        diary_data,
                        actor_id="connor",
                        model_key=model_key,
                        trigger_context=context_text,
                        trigger_source_refs=reflection_ctx["source_refs"] if reflection_ctx else None,
                        notify_channel="chatroom",
                        notify_scope_id=fl_room_id,
                        background=True,
                    )
                except Exception as e:
                    print(f"[chatroom_digest] 触发未来写信失败: {e}")
        except Exception as e:
            print(f"[chatroom_digest] 生成日记失败: {e}")

    ai_wish_created = False
    if allow_ai_wishes and total_new > 0 and all_summaries and not digest_incomplete:
        try:
            if reflection_ctx is None:
                from memory import build_digest_reflection_context
                reflection_ctx = build_digest_reflection_context(
                    groups,
                    user_name=user_name,
                    ai_name=ai_name,
                    connor_name=connor_name,
                )
            context_text = reflection_ctx["text"]

            async def _generate_wish_text(prompt: str):
                return await simple_connor_cli_call(
                    prompt,
                    model_key,
                    trace_label="chatroom_digest_wish",
                    include_device_context=False,
                )

            from wish_pool import maybe_create_ai_digest_wish

            wish_result = await maybe_create_ai_digest_wish(
                actor="connor",
                actor_name=connor_name,
                user_name=user_name,
                summaries=all_summaries,
                context_text=context_text,
                persona_block=persona_block,
                source_ref=target_room_id or anchor_key,
                source_start_ts=msgs[0]["created_at"],
                source_end_ts=msgs[-1]["created_at"],
                generate_text=_generate_wish_text,
            )
            ai_wish_created = bool(wish_result.get("created"))
            if ai_wish_created:
                print(f"[chatroom_digest] AI wish created: {wish_result.get('wish', {}).get('id', '')}")
        except Exception as e:
            print(f"[chatroom_digest] wish decision failed: {e}")

    # 《记忆星云》：只读 Lumi 自己单聊里的原文；失败时进度不动，下次整理接着评估。
    nebula_generation = {"ok": True, "decision": "skipped", "written": False, "reflection_added": False,
                         "message": "本轮未触发《记忆星云》续写"}
    if total_new > 0 and not digest_incomplete:
        try:
            from narrative import digest as narrative_digest
            from narrative import runtime as narrative_runtime
            from narrative.works import NEBULA

            nebula_generation = await narrative_digest.continue_from_digest(
                NEBULA, await narrative_runtime.nebula_runtime(), batch_msgs=msgs,
                created_memories=created_memories, forced=force_nebula,
            )
        except Exception as e:
            print(f"[chatroom_digest] nebula continuation failed: {type(e).__name__}: {e}")
            nebula_generation = {"ok": False, "decision": "error", "written": False, "reflection_added": False,
                                 "message": f"《记忆星云》续写失败：{type(e).__name__}"}

    message = (
        f"总结完成：处理了 {len(msgs)} 条消息（{len(groups)} 组），生成了 {total_new} 条新记忆"
        + ("；部分后续消息未完成，锚点停在最后成功写入的分组，可稍后继续重试" if digest_incomplete else "")
    )
    if nebula_generation.get("written") or nebula_generation.get("reflection_added") or \
            nebula_generation.get("decision") == "error" or force_nebula:
        message += f"；{nebula_generation.get('message') or ''}"
    return {
        "ok": True,
        "message": message,
        "new_memories_count": total_new,
        "processed_messages": len(msgs),
        "ai_wish_created": ai_wish_created,
        "narrative_generation": nebula_generation,
    }


def _parse_digest_result(raw: str) -> Optional[dict]:
    """解析 AI 总结结果的 JSON（多段 JSON 时优先命中含 memories/discard_summary 的总结果并合并孤立 thought_reviews）。"""
    data = extract_digest_json_object(raw)
    if data is not None:
        return data
    raw = (raw or "").strip()
    if "```" in raw:
        start = raw.find("{")
        end = raw.rfind("}") + 1
        if start >= 0 and end > start:
            raw = raw[start:end]
    # 尝试直接解析
    try:
        return json.loads(raw)
    except Exception:
        pass
    # 尝试提取最外层 JSON 对象
    start = raw.find("{")
    end = raw.rfind("}") + 1
    if start >= 0 and end > start:
        try:
            return json.loads(raw[start:end])
        except Exception:
            pass
    # fallback: 整段作为 summary
    if len(raw) > 20:
        return {"summary": raw, "keywords": "", "importance": 0.5, "unresolved": False}
    return None


# ══════════════════════════════════════════════════
#  群聊上下文构建
# ══════════════════════════════════════════════════

async def append_now_playing_state(state: list) -> None:
    """正在播放且心跳新鲜时，把听歌状态并进聊天室的运行时通道。"""
    text = await build_now_playing_block()
    if not text:
        return
    message = context_message(CTX_RUNTIME, text)
    if message is not None:
        state.append(message)


async def _build_merged_room_background_with_revision(
    room_id: str,
    *,
    actor: str,
    merged: list[dict],
    mem_result: dict,
    fallback_background: str = "",
) -> tuple[str, object, dict]:
    """在同一快照下构建聊天室 [背景记忆] 与窗口目录合流文本、版本令牌与复核元信息。"""
    mem_dict = mem_result if isinstance(mem_result, dict) else {}
    has_surfaced_list = "surfaced_memories" in mem_dict
    surfaced = list(mem_dict.get("surfaced_memories") or [])
    recalled = list(mem_dict.get("recalled_memories") or [])
    meta = {
        "surfaced_memories": surfaced,
        "recalled_memories": recalled,
        "timeline_messages": merged,
        "fallback_background": fallback_background,
        "has_surfaced_list": has_surfaced_list,
    }
    if not room_id:
        return fallback_background, None, meta
    try:
        from window_toc import build_merged_background_with_revision

        merged_block, rev_token = await build_merged_background_with_revision(
            "chatroom",
            room_id,
            actor=actor,
            surfaced_memories=surfaced,
            recalled_memories=recalled,
            timeline_messages=merged,
        )
        if not has_surfaced_list and fallback_background:
            text = f"{fallback_background}\n\n{merged_block}" if merged_block else fallback_background
            return text, rev_token, meta
        return merged_block, rev_token, meta
    except Exception:
        return fallback_background, None, meta


async def _build_merged_room_background(
    room_id: str,
    *,
    actor: str,
    merged: list[dict],
    mem_result: dict,
    fallback_background: str = "",
) -> str:
    """把聊天室 [背景记忆] 与早于近期原文且未被覆盖的窗口目录合流成正序时间线。"""
    text, _, _ = await _build_merged_room_background_with_revision(
        room_id,
        actor=actor,
        merged=merged,
        mem_result=mem_result,
        fallback_background=fallback_background,
    )
    return text


async def _fetch_group_timeline(
    who: str,
    room_id: str,
    context_limit: int,
    include_cross_messages: bool | None = None,
    *,
    max_seq: int | None = None,
) -> list[dict]:
    """按群聊房间开关拉取跨窗口共享时间线或仅当前群聊房间消息。"""
    cross_enabled = (
        await _load_room_include_cross_messages(room_id)
        if include_cross_messages is None
        else bool(include_cross_messages)
    )
    if cross_enabled and max_seq is None:
        # 别的群聊的消息只在本房现有成员当时都在场时才带进来；私聊与开门对话仍是原两人的获准范围。
        return await fetch_merged_timeline(who, context_limit, include_peer_dm=True, destination=room_id)
    if cross_enabled:
        return await fetch_merged_timeline(who, context_limit, include_peer_dm=True, destination=room_id, max_seq=max_seq)
    return await fetch_merged_timeline(
        who,
        context_limit,
        room_id=room_id,
        include_private=False,
        max_seq=max_seq,
    )


async def _load_room_context_flags(room_id: str) -> tuple[bool, bool]:
    """读取房间是否合入群聊消息及双人开门聊天开关，兼容缺少新列的旧/测试表。"""
    if not room_id:
        return True, True
    try:
        import context_builder
        async with context_builder.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
            row = await cur.fetchone()
        if not row:
            return True, True
        data = dict(row)
        raw_cross = data.get("include_cross_messages")
        include_group = True if raw_cross is None else bool(raw_cross)
        raw_peer_dm = data.get("include_peer_dm")
        include_peer_dm = include_group if raw_peer_dm is None else bool(raw_peer_dm)
        return include_group, include_peer_dm
    except Exception:
        return True, True


async def _scene_restricted(room_id: str) -> bool:
    """房里现有主人与原两人之外的成员；不存在的房间写入时会被成员核对拒绝，这里按原样处理。"""
    if not room_id:
        return False
    import context_builder
    async with context_builder.get_db() as db:
        return await scenes.expanded(db, room_id)


async def _load_room_include_cross_messages(room_id: str) -> bool:
    """读取房间是否合入跨窗口/群聊历史开关，兼容缺少新列的旧/测试表。"""
    include_group, _ = await _load_room_context_flags(room_id)
    return include_group


def _group_note(actor: str, participants, labels: dict) -> str:
    """群聊说明：原两人同房时沿用各自原措辞；其余组合按当前在场成员列出，不假设人数。"""
    user_name = labels["user"]
    if participants is None or tuple(participants) == residents.LEGACY_IDS:
        legacy = _LEGACY_GROUP_NOTES.get(actor)
        if legacy is not None:
            return legacy(user_name, labels[residents.PRIMARY], labels[residents.COMPANION])
    others = [labels[key] for key in participants if key != actor]
    listing = "、".join([f"用户（{user_name}）", f"你（{labels[actor]}）", *others])
    peers = (f"{'、'.join(others)} 也是 AI 伴侣。请自然地参与群聊对话，可以回应用户，也可以和其他成员交流。\n"
             if others else "请自然地回应用户。\n")
    return (
        "[群聊说明]\n"
        f"你现在在一个群聊中，共 {len(others) + 2} 位参与者：{listing}。\n"
        f"{peers}"
        "只表达你自己的视角和反应，前面的人已经说过的观点或做过的回答不要重复，也不替别人总结或补充工具调用。\n"
        "回复时直接说话即可，不需要加前缀标记自己的身份。"
    )


# 原两人的群聊说明原文；只在两人恰好同房时使用，保持既有提示逐字不变。
_LEGACY_GROUP_NOTES = {
    residents.PRIMARY: lambda user_name, ai_name, connor_name: (
        "[群聊说明]\n"
        f"你现在在一个三人群聊中，参与者：用户（{user_name}）、你（{ai_name}）、{connor_name}。\n"
        f"{connor_name} 是另一个 AI 伴侣。请自然地参与群聊对话，可以回应用户也可以和 {connor_name} 交流。\n"
        "只表达你自己的视角和反应，前面的人已经说过的观点或做过的回答不要重复，也不替对方总结或补充工具调用。\n"
        "回复时直接说话即可，不需要加前缀标记自己的身份。"
    ),
    residents.COMPANION: lambda user_name, ai_name, connor_name: (
        "[群聊说明]\n"
        f"你现在在一个三人群聊中，参与者：用户（{user_name}）、{ai_name}（另一个AI）、你（{connor_name}）。\n"
        f"请自然地参与群聊对话，可以回应用户也可以和 {ai_name} 交流。\n"
        "只表达你自己的视角和反应，前面的人已经说过的观点或做过的回答不要重复，也不替对方总结或补充工具调用。\n"
        "回复时直接说话即可，不需要加前缀标记。"
    ),
}


def _group_persona_prefix(actor: str, wb: dict, labels: dict) -> list[dict]:
    """人格来源按目录里的具名绑定取：旧两人读原配置，不复制、不双写。"""
    title = f"[系统设定 - {labels[actor]}人设]"
    user_title = f"[系统设定 - {labels['user']}信息]"
    source = residents.persona_source(actor)
    if source == residents.WORLDBOOK_PERSONA:
        return build_persona_prefix(
            wb, persona_title=title, user_title=user_title,
            codex_instructions=load_codex_custom_instructions(),
        )
    if source == residents.CHATROOM_PERSONA:
        return build_persona_prefix(
            wb, persona_title=title, user_title=user_title,
            persona_text=_read_connor_persona(), include_system_prompt=False,
        )
    if source == residents.DIRECTORY_PERSONA:
        # 新居民只带自己登记的人格；世界书里写给原两人的用户资料与系统提示不随之下发。
        return build_persona_prefix(
            wb, persona_title=title, user_title=user_title,
            persona_text=residents.persona_text(actor), user_text="", include_system_prompt=False,
        )
    raise residents.IdentityError()


async def _group_memory_result(actor: str, room_id: str, query_text: str, actual_recent: list[dict],
                               digest_result, recall_trace):
    """记忆召回按归属适配取库：主记忆库与聊天室记忆库互不合并。"""
    store, scope = memory_store.owner_binding(actor)
    if store == "main":
        return await build_memory_blocks(
            query_text,
            recent_messages=actual_recent,
            use_main_memories=True,
            digest_result=digest_result,
            always_include_recalled=True,
            audience=(actor, room_id),
        )

    async def _chatroom_recall(query, keywords):
        return await recall_chatroom_memories(
            query, room_id, scope, keywords, top_k=10, min_results=0,
            **({"recall_trace": recall_trace} if recall_trace is not None else {}),
        )

    async def _chatroom_surfacing(topic, keywords):
        return await build_surfacing_chatroom_memories(topic, keywords)

    async def _chatroom_source(memories, keywords):
        return await fetch_chatroom_source_details(memories, keywords)

    return await build_memory_blocks(
        query_text,
        recent_messages=actual_recent,
        use_main_memories=False,
        chatroom_recall_fn=_chatroom_recall,
        **({"recall_trace": recall_trace} if recall_trace is not None else {}),
        chatroom_surfacing_fn=_chatroom_surfacing,
        chatroom_source_fn=_chatroom_source,
        digest_result=digest_result,
        always_include_recalled=True,
        audience=(actor, room_id),
    )


def _append_group_experience_guidance(
    instructions: list[dict],
    room_options: dict | None,
    *,
    independent_mode: bool = False,
    allow_pass: bool = False,
) -> None:
    """按房间级轻量配置追加背景说明、柔性篇幅、独立作答与自然略过提示；默认配置下不追加任何文本。"""
    import group_room_options as gro
    opt = room_options if isinstance(room_options, dict) else {}
    parts = [
        gro.scene_context_block(opt.get("scene_context")),
        gro.length_guidance(opt.get("length_preset")),
        gro.independent_mode_guidance() if independent_mode else "",
        gro.pass_guidance() if allow_pass else "",
    ]
    merged_text = "\n\n".join(p for p in parts if p)
    if merged_text:
        instructions.append({"role": "system", "content": merged_text, "_ctx": CTX_RULES})


async def _group_context(
    actor: str,
    room_id: str,
    room_messages: list[dict],
    context_limit: int = 30,
    query_text: str = "",
    query_keywords: list[str] = None,
    *,
    include_image_attachments: bool = True,
    include_kitchen: bool = False,
    digest_result: dict = None,
    whisper_mode: bool = False,
    include_cross_messages: bool | None = None,
    toc_refresh_out: dict | None = None,
    recall_trace=None,
    voice_runtime_text: str = "",
    model_key: str = "",
    participants=None,
    max_seq: int | None = None,
    independent_mode: bool = False,
    allow_pass: bool = False,
    anonymous_session: dict | None = None,
) -> list[dict]:
    """为一位在场居民构建群聊上下文（系统能力、记忆召回、时间感知与统一时间线）。
    room_messages 仅用于提取 recent_for_digest，实际消息历史由统一时间线构建。
    participants 是本房当前可发言的居民（按房内顺序）；返回 (history, digest_result)。"""
    import group_room_options as gro
    room_options = gro.get_room_options(room_id) if room_id else gro.default_room_options()
    anon = anonymous_session if anonymous_session is not None else room_options.get("anonymous")
    anon_active = isinstance(anon, dict) and bool(anon.get("active"))
    if anon_active or await _scene_restricted(room_id):
        # 扩员房或匿名讨论期：只拿到群聊范围的上下文，不带跨窗、私聊、真实名目录与全家感知。
        if participants is None:
            import context_builder
            async with context_builder.get_db() as db:
                participants = (await scenes.roster(db, room_id)).speakers
        return await scene_group_context(
            actor, room_id, context_limit, scene=scenes.GROUP, participants=participants,
            include_image_attachments=include_image_attachments, model_key=model_key, query_text=query_text,
            max_seq=max_seq, independent_mode=independent_mode, allow_pass=allow_pass,
            anonymous_session=anon if anon_active else None, room_options=room_options, toc_refresh_out=toc_refresh_out,
        )
    context_limit = max(1, int(context_limit or 30))
    # 上下文分两条通道：instructions 是模型该照做的，data 只是记录与资料。
    wb = load_worldbook()
    user_name, ai_name, connor_name = get_chatroom_names()
    labels = dict(zip(("user", *residents.LEGACY_IDS), (user_name, ai_name, connor_name)))
    labels.update({key: name for key, name in member_labels(participants or ()).items() if key not in labels})
    instructions: list[dict] = _group_persona_prefix(actor, wb, labels)
    state: list[dict] = []
    data: list[dict] = []

    # 1. 注入系统能力、运行时状态与外部资料
    segments = await build_context_segments(
        user_name,
        who=actor,
        include_kitchen=include_kitchen,
        whisper_mode=whisper_mode,
        include_private_whisper=True,
        profile_query=query_text,
        profile_audience='group',
    )
    for segment in segments:
        if segment.kind in INSTRUCTION_KINDS:
            target = instructions
        elif segment.kind in STATE_KINDS:
            target = state
        else:
            target = data
        message = segment.to_message()
        if message is not None:
            target.append(message)

    # 时间线读法说明：紧挨着它描述的对话记录，不要隔着状态和资料两整块。
    transcript_note = render_transcript_note()

    append_intimacy_prompt(
        instructions,
        room_id,
        "group",
        actor,
        (user_name, ai_name, connor_name),
    )

    # 2. 构建 recent_messages 用于本地前置路由
    # 默认合并跨窗口历史，若房间关闭跨窗口开关则仅看当前群聊房间。
    merged = await _fetch_group_timeline(
        actor,
        room_id,
        context_limit,
        include_cross_messages=include_cross_messages,
        max_seq=max_seq,
    )

    recent_for_digest = []
    for msg in merged[-6:]:
        sender = msg.get("sender", "user")
        role = "assistant" if residents.is_self(sender, actor) else "user"
        recent_for_digest.append({"role": role, "sender": sender, "content": msg.get("content", "")[:200]})
    actual_recent = [m for m in recent_for_digest if m["role"] in ("user", "assistant")][-3:]

    # 3. 记忆召回：各自只读自己的记忆库，不合并别人的记忆。
    mem_result = await _group_memory_result(actor, room_id, query_text, actual_recent, digest_result, recall_trace)
    runtime_block, background_block, related_block = split_memory_blocks(mem_result)
    if runtime_block:
        runtime_message = context_message(CTX_RUNTIME, runtime_block)
        if runtime_message is not None:
            state.append(runtime_message)
    await append_now_playing_state(state)
    append_voice_call_runtime_state(state, voice_runtime_text)
    merged_background, toc_rev_before, bg_meta = await _build_merged_room_background_with_revision(
        room_id, actor=actor, merged=merged, mem_result=mem_result, fallback_background=background_block
    )
    bg_data_offset = len(data)
    bg_msg_ref = context_message(CTX_MEMORY, merged_background)
    if bg_msg_ref is not None:
        data.append(bg_msg_ref)
    related_msg_ref = context_message(CTX_MEMORY, related_block)
    if related_msg_ref is not None:
        if mem_result.get("backup_memory_lines"):
            related_msg_ref["_backup_memory_lines"] = list(mem_result["backup_memory_lines"])
        if mem_result.get("recalled_memory_entries"):
            related_msg_ref["_recalled_memory_entries"] = list(mem_result["recalled_memory_entries"])
        if mem_result.get("recalled_memory_header"):
            related_msg_ref["_recalled_memory_header"] = str(mem_result["recalled_memory_header"])
        if mem_result.get("recalled_memory_source_block"):
            related_msg_ref["_recalled_memory_source_block"] = str(mem_result["recalled_memory_source_block"])
        data.append(related_msg_ref)

    # 4. 群聊说明（及可选的房间背景/篇幅/独立作答/略过提示）
    instructions.append({"role": "system", "content": _group_note(actor, participants, labels), "_ctx": CTX_RULES})
    _append_group_experience_guidance(
        instructions,
        room_options,
        independent_mode=independent_mode,
        allow_pass=allow_pass,
    )

    # 5. 统一时间线（合并私聊 + 群聊消息）
    timeline_history = render_merged_timeline(
        merged,
        actor,
        include_image_attachments=include_image_attachments,
        include_note=False,
    )
    from document_attachments import build_document_context_messages
    latest_user_text = next(
        (str(m.get("content") or "") for m in reversed(merged) if m.get("sender") == "user"),
        "",
    )
    existing_chars = sum(len(str(m.get("content") or "")) for m in (*instructions, *state, *data, *timeline_history))
    doc_messages = build_document_context_messages(
        merged,
        model_key=model_key,
        existing_context_chars=existing_chars,
        latest_user_text=latest_user_text,
        scope_key=f"room:{room_id}:{actor}",
    )
    if doc_messages:
        data.extend(doc_messages)
    if transcript_note is not None:
        timeline_history.insert(0, transcript_note)
    # 指令 → 状态 → 资料 → 真实对话——各家 API 都能先收到系统指令
    history = instructions + state + data + timeline_history
    if toc_refresh_out is not None:
        toc_refresh_out.clear()
        toc_refresh_out.update({
            "scope_type": "chatroom",
            "scope_id": room_id,
            "actor": actor,
            "rev_before": toc_rev_before,
            "bg_msg_ref": bg_msg_ref,
            "related_msg_ref": related_msg_ref,
            "insert_idx": len(instructions) + len(state) + bg_data_offset,
            **bg_meta,
        })

    return history, mem_result.get("digest_result", {})


def _direct_note(labels: dict) -> str:
    """缩减范围的单聊说明：只有主人和本人，记录只来自这个单聊窗口。"""
    return (
        "[私聊说明]\n"
        f"你现在在和用户（{labels['user']}）的私聊窗口中，这里只有你们两个。\n"
        "下面的对话记录只包含这个私聊窗口，不含群聊和别的窗口。\n"
        "回复时直接说话即可，不需要加前缀标记自己的身份。"
    )


async def _recall_scene_safe_memories(
    actor: str,
    room_id: str,
    query_text: str,
    *,
    limit: int | None = None,
) -> list[dict]:
    """场景安全记忆召回（非匿名扩员群聊、新居民单聊与匿名讨论共用）：
    仅召回本人记忆并经 memory_audience 受众核对，不带入私聊记忆、他人不可见历史或无精确来源旧记忆。"""
    if actor not in residents.LEGACY_IDS:
        import resident_memory
        if limit is None:
            return await resident_memory.scene_memories(actor, room_id, query_text)
        return await resident_memory.scene_memories(actor, room_id, query_text, limit=limit)
    text = str(query_text or "").strip()
    if not text:
        return []
    cap = 5 if limit is None else max(1, int(limit))
    import memory_audience
    if actor == residents.PRIMARY:
        found = await recall_main_chat_memories(text, top_k=cap * 2)
    else:
        found = await recall_chatroom_memories(text, room_id, residents.COMPANION, top_k=cap * 2, min_results=0)
    admitted = await memory_audience.admit(actor, found, room_id)
    return admitted[:cap]


@timed("scene_context")
async def scene_group_context(
    actor: str,
    room_id: str,
    context_limit: int = 30,
    *,
    scene: str,
    participants,
    include_image_attachments: bool = True,
    model_key: str = "",
    query_text: str = "",
    max_seq: int | None = None,
    independent_mode: bool = False,
    allow_pass: bool = False,
    steward_turn: bool = False,
    toc_refresh_out: dict | None = None,
    anonymous_session: dict | None = None,
    room_options: dict | None = None,
    include_web_search: bool = True,
) -> tuple[list[dict], dict]:
    """缩减范围（扩员房的原两人、新居民、匿名讨论）的上下文：人格、场景说明和本房里自己在场期间的记录（含其中的文档）。

    scene 是调用方要回复的房型：群聊写群聊说明、读本房群聊记录；单聊写单聊说明、只读这个单聊房。
    不带跨窗与私聊、全家感知、工具能力、互动玩法和联想；成员默认不补看加入前的历史。
    所有在场居民均按 memory_audience 受众核对安全召回本人记忆；非匿名房间另按读者在场区间带入
    已压缩的本房滚动目录（不越界）；匿名期间只用匿名代号与本房记录，不注入滚动目录。返回 (history, digest_result)。
    """
    import group_anonymous
    import group_room_options as gro

    context_limit = max(1, int(context_limit or 30))
    wb = load_worldbook()
    labels = member_labels(participants)
    opt = room_options if isinstance(room_options, dict) else (
        gro.get_room_options(room_id) if (room_id and scene == scenes.GROUP) else gro.default_room_options()
    )
    anon = anonymous_session if anonymous_session is not None else (opt.get("anonymous") if scene == scenes.GROUP else None)
    anon_active = scene == scenes.GROUP and isinstance(anon, dict) and bool(anon.get("active"))

    instructions = _group_persona_prefix(actor, wb, labels)
    if scene == scenes.GROUP:
        if anon_active:
            note = group_anonymous.anonymous_group_note(actor, ("user", *participants), anon.get("aliases") or {})
        else:
            note = _group_note(actor, participants, labels)
        merged = await fetch_merged_timeline(
            actor, context_limit, room_id=room_id, include_private=False, max_seq=max_seq,
        )
    elif scene == scenes.DIRECT:
        note = _direct_note(labels)
        merged = await fetch_merged_timeline(
            actor, context_limit, connor_room_id=room_id, include_group=False, max_seq=max_seq,
        )
    else:
        raise residents.IdentityError()
    instructions.append({"role": "system", "content": note, "_ctx": CTX_RULES})
    if scene == scenes.GROUP:
        _append_group_experience_guidance(
            instructions,
            opt,
            independent_mode=independent_mode,
            allow_pass=allow_pass,
        )
    if include_web_search:
        from capabilities import build_web_search_ability_text, format_ability_block
        web_ability = build_web_search_ability_text(include_weather_hint=False)
        if web_ability:
            instructions.append({"role": "system", "content": format_ability_block([web_ability]), "_ctx": CTX_ABILITY})
    state_blocks = []
    time_msg = context_message(CTX_RUNTIME, format_current_time_text(datetime.now()))
    if time_msg is not None:
        state_blocks.append(time_msg)
    if actor in residents.LEGACY_IDS:
        try:
            from cellar import build_actor_intoxication_prompt
            intox_text = await build_actor_intoxication_prompt(actor)
            intox_msg = context_message(CTX_RUNTIME, intox_text) if intox_text else None
            if intox_msg is not None:
                state_blocks.append(intox_msg)
        except Exception:
            pass
    timeline_history = render_merged_timeline(
        merged, actor, include_image_attachments=include_image_attachments, include_note=False,
        anonymous_session=anon if anon_active else None,
    )
    from document_attachments import build_document_context_messages
    latest_text = next(
        (str(m.get("content") or "") for m in reversed(merged) if m.get("sender") != "system"), "",
    )
    latest_user_text = latest_text if anon_active else next(
        (str(m.get("content") or "") for m in reversed(merged) if m.get("sender") == "user"), "",
    )
    memory_blocks = []
    if steward_turn and scene == scenes.DIRECT and not anon_active:
        from steward_life_memory import card_blocks, recall as recall_life_memory
        chars_left = 6000
        try:
            life_cards = await recall_life_memory(actor, room_id, query_text or latest_user_text)
        except aiosqlite.Error:
            life_cards = []
        memory_blocks.extend(card_blocks(life_cards, chars_left))
    # 生活卡只概括个别经历，不参与整章覆盖判定。近期原文仍由目录按本房消息边界去重。
    if toc_refresh_out is not None:
        toc_refresh_out.clear()
    if not anon_active and room_id:
        toc_block, revision, meta = await _build_merged_room_background_with_revision(
            room_id, actor=actor, merged=merged, mem_result={"surfaced_memories": []},
        )
        toc_msg = context_message(CTX_MEMORY, toc_block)
        if toc_refresh_out is not None:
            toc_refresh_out.update(
                scope_type="chatroom", scope_id=room_id, actor=actor, rev_before=revision,
                bg_msg_ref=toc_msg, insert_idx=len(instructions) + len(state_blocks) + len(memory_blocks), **meta,
            )
        if toc_msg is not None:
            memory_blocks.append(toc_msg)
    existing_chars = sum(len(str(m.get("content") or "")) for m in (*instructions, *timeline_history, *memory_blocks))
    data = list(build_document_context_messages(
        merged,
        model_key=model_key,
        existing_context_chars=existing_chars,
        latest_user_text=latest_user_text,
        scope_key=f"room:{room_id}:{actor}",
    ) or [])
    recall_query = (query_text or latest_text) if anon_active else (query_text or latest_user_text)
    recall_limit = 5 if anon_active else None
    remembered = await _recall_scene_safe_memories(actor, room_id, recall_query, limit=recall_limit)
    block = context_message(CTX_MEMORY, "[你记得的事]\n" + "\n".join(f"- {m['content']}" for m in remembered)) \
        if remembered else None
    if block is not None:
        data.insert(0, block)
    transcript_note = render_transcript_note()
    if transcript_note is not None:
        timeline_history.insert(0, transcript_note)
    return instructions + state_blocks + memory_blocks + data + timeline_history, {}


@timed("aion_context")
async def build_aion_group_context(
    room_id: str,
    room_messages: list[dict],
    context_limit: int = 30,
    query_text: str = "",
    query_keywords: list[str] = None,
    *,
    include_image_attachments: bool = True,
    include_kitchen: bool = False,
    digest_result: dict = None,
    whisper_mode: bool = False,
    include_cross_messages: bool | None = None,
    toc_refresh_out: dict | None = None,
    voice_runtime_text: str = "",
    model_key: str = "",
    participants=None,
    max_seq: int | None = None,
    independent_mode: bool = False,
    allow_pass: bool = False,
    anonymous_session: dict | None = None,
) -> list[dict]:
    """原主槽的群聊上下文入口；参数与计时标签保持不变，内容由统一的居民群聊上下文生成。"""
    return await _group_context(
        residents.PRIMARY, room_id, room_messages, context_limit, query_text, query_keywords,
        include_image_attachments=include_image_attachments, include_kitchen=include_kitchen,
        digest_result=digest_result, whisper_mode=whisper_mode, include_cross_messages=include_cross_messages,
        toc_refresh_out=toc_refresh_out, voice_runtime_text=voice_runtime_text, model_key=model_key,
        participants=participants, max_seq=max_seq, independent_mode=independent_mode,
        allow_pass=allow_pass, anonymous_session=anonymous_session,
    )


@timed("connor_context")
async def build_connor_group_context(
    room_id: str,
    room_messages: list[dict],
    context_limit: int = 30,
    query_text: str = "",
    query_keywords: list[str] = None,
    *,
    include_image_attachments: bool = True,
    include_kitchen: bool = False,
    digest_result: dict = None,
    whisper_mode: bool = False,
    include_cross_messages: bool | None = None,
    toc_refresh_out: dict | None = None,
    recall_trace=None,
    voice_runtime_text: str = "",
    model_key: str = "",
    participants=None,
    max_seq: int | None = None,
    independent_mode: bool = False,
    allow_pass: bool = False,
    anonymous_session: dict | None = None,
) -> list[dict]:
    """原第二槽的群聊上下文入口；参数与计时标签保持不变，内容由统一的居民群聊上下文生成。"""
    return await _group_context(
        residents.COMPANION, room_id, room_messages, context_limit, query_text, query_keywords,
        include_image_attachments=include_image_attachments, include_kitchen=include_kitchen,
        digest_result=digest_result, whisper_mode=whisper_mode, include_cross_messages=include_cross_messages,
        toc_refresh_out=toc_refresh_out, recall_trace=recall_trace, voice_runtime_text=voice_runtime_text,
        model_key=model_key, participants=participants, max_seq=max_seq, independent_mode=independent_mode,
        allow_pass=allow_pass, anonymous_session=anonymous_session,
    )


@timed("connor_context")
async def build_connor_1v1_context(
    room_id: str,
    room_messages: list[dict],
    context_limit: int = 30,
    query_text: str = "",
    query_keywords: list[str] = None,
    *,
    include_image_attachments: bool = True,
    include_kitchen: bool = False,
    digest_result: dict = None,
    whisper_mode: bool = False,
    include_cross_messages: bool | None = None,
    include_peer_dm: bool | None = None,
    toc_refresh_out: dict | None = None,
    recall_trace=None,
    voice_runtime_text: str = "",
    model_key: str = "",
) -> tuple[list[dict], dict]:
    """为 Connor 1v1 聊天构建 messages 列表（含本地路由、背景浮现、原文追溯、附件图片）。
    返回 (messages, digest_result)。"""
    messages = []
    context_limit = max(1, int(context_limit or 30))
    instructions: list[dict] = []
    state: list[dict] = []
    data: list[dict] = []

    wb = load_worldbook()
    user_name, ai_name, connor_name = get_chatroom_names()

    # 角色设定、用户信息使用 system，后接能力和对话上下文。
    connor_full_persona = _read_connor_persona()
    instructions = build_persona_prefix(
        wb,
        persona_title=f"[系统设定 - {connor_name}人设]",
        user_title=f"[系统设定 - {user_name}信息]",
        persona_text=connor_full_persona,
        include_system_prompt=False,
    )

    segments = await build_context_segments(
        user_name, who="connor", whisper_mode=whisper_mode,
        include_kitchen=include_kitchen, profile_query=query_text,
        profile_audience='connor',
    )
    for segment in segments:
        if segment.kind in INSTRUCTION_KINDS:
            target = instructions
        elif segment.kind in STATE_KINDS:
            target = state
        else:
            target = data
        message = segment.to_message()
        if message is not None:
            target.append(message)

    default_group, default_peer = (
        await _load_room_context_flags(room_id)
        if include_cross_messages is None or include_peer_dm is None
        else (bool(include_cross_messages), bool(include_peer_dm))
    )
    include_group = default_group if include_cross_messages is None else bool(include_cross_messages)
    include_peer = default_peer if include_peer_dm is None else bool(include_peer_dm)
    # 私聊窗口彼此隔离，按房间开关决定是否合并群聊时间线与双人开门聊天（对齐主私聊 conv_id 隔离语义）。
    merged = await fetch_merged_timeline(
        "connor",
        context_limit,
        connor_room_id=room_id,
        include_group=include_group,
        include_peer_dm=include_peer,
    )

    # 时间线读法说明：紧挨着它描述的对话记录，不要隔着状态和资料两整块。
    transcript_note = render_transcript_note()

    append_intimacy_prompt(
        instructions,
        room_id,
        "private",
        "connor",
        (user_name, ai_name, connor_name),
    )

    # 构建 recent_messages 用于本地前置路由
    recent_for_digest = []
    for msg in merged[-6:]:
        sender = msg.get("sender", "user")
        role = "assistant" if sender == "connor" else "user"
        recent_for_digest.append({"role": role, "sender": sender, "content": msg.get("content", "")[:200]})
    actual_recent = [m for m in recent_for_digest if m["role"] in ("user", "assistant")][-3:]

    # 记忆召回（走统一 build_memory_blocks，含本地路由 + 背景浮现 + 原文追溯）
    async def _chatroom_recall(query, keywords):
        return await recall_chatroom_memories(
            query, room_id, "connor", keywords, top_k=10, min_results=0,
            **({"recall_trace": recall_trace} if recall_trace is not None else {}),
        )

    async def _chatroom_surfacing(topic, keywords):
        return await build_surfacing_chatroom_memories(topic, keywords)

    async def _chatroom_source(memories, keywords):
        return await fetch_chatroom_source_details(memories, keywords)

    mem_result = await build_memory_blocks(
        query_text,
        recent_messages=actual_recent,
        use_main_memories=False,
        chatroom_recall_fn=_chatroom_recall,
        **({"recall_trace": recall_trace} if recall_trace is not None else {}),
        chatroom_surfacing_fn=_chatroom_surfacing,
        chatroom_source_fn=_chatroom_source,
        digest_result=digest_result,
        always_include_recalled=True,
    )
    runtime_block, background_block, related_block = split_memory_blocks(mem_result)
    if runtime_block:
        runtime_message = context_message(CTX_RUNTIME, runtime_block)
        if runtime_message is not None:
            state.append(runtime_message)
    await append_now_playing_state(state)
    append_voice_call_runtime_state(state, voice_runtime_text)
    if not whisper_mode:
        work_hint = await recalled_work_hint(
            residents.COMPANION, mem_result.get("recalled_memories") or [],
        )
        if work_hint is not None:
            state.append(work_hint)
    merged_background, toc_rev_before, bg_meta = await _build_merged_room_background_with_revision(
        room_id, actor="connor", merged=merged, mem_result=mem_result, fallback_background=background_block
    )
    bg_data_offset = len(data)
    bg_msg_ref = context_message(CTX_MEMORY, merged_background)
    if bg_msg_ref is not None:
        data.append(bg_msg_ref)
    related_msg_ref = context_message(CTX_MEMORY, related_block)
    if related_msg_ref is not None:
        if mem_result.get("backup_memory_lines"):
            related_msg_ref["_backup_memory_lines"] = list(mem_result["backup_memory_lines"])
        if mem_result.get("recalled_memory_entries"):
            related_msg_ref["_recalled_memory_entries"] = list(mem_result["recalled_memory_entries"])
        if mem_result.get("recalled_memory_header"):
            related_msg_ref["_recalled_memory_header"] = str(mem_result["recalled_memory_header"])
        if mem_result.get("recalled_memory_source_block"):
            related_msg_ref["_recalled_memory_source_block"] = str(mem_result["recalled_memory_source_block"])
        data.append(related_msg_ref)

    if include_group and include_peer:
        private_note = "下面的对话记录可能混合了私聊、群聊和双人开门聊天的内容，让你了解完整上下文。"
    elif include_group:
        private_note = "下面的对话记录可能混合了私聊和群聊的内容，未混入双人开门聊天。"
    elif include_peer:
        private_note = "下面的对话记录仅包含本次私聊与双人开门聊天，未混入群聊消息。"
    else:
        private_note = "当前窗口仅包含本次私聊的对话记录，未混入群聊消息与双人开门聊天。"
    instructions.append({"role": "system", "content": (
        "[私聊说明]\n"
        "你现在在和用户的私聊窗口中。\n"
        f"{private_note}"
    ), "_ctx": CTX_RULES})

    # 统一时间线（合并 Connor 1v1 + 群聊消息，保留附件）
    timeline_history = render_merged_timeline(
        merged,
        "connor",
        include_image_attachments=include_image_attachments,
        include_note=False,
    )
    from document_attachments import build_document_context_messages
    latest_user_text = next(
        (str(m.get("content") or "") for m in reversed(merged) if m.get("sender") == "user"),
        "",
    )
    existing_chars = sum(len(str(m.get("content") or "")) for m in (*instructions, *state, *data, *timeline_history))
    doc_messages = build_document_context_messages(
        merged,
        model_key=model_key,
        existing_context_chars=existing_chars,
        latest_user_text=latest_user_text,
        scope_key=f"room:{room_id}:connor",
    )
    if doc_messages:
        data.extend(doc_messages)
    if transcript_note is not None:
        timeline_history.insert(0, transcript_note)
    messages = instructions + state + data + timeline_history
    if toc_refresh_out is not None:
        toc_refresh_out.clear()
        toc_refresh_out.update({
            "scope_type": "chatroom",
            "scope_id": room_id,
            "actor": "connor",
            "rev_before": toc_rev_before,
            "bg_msg_ref": bg_msg_ref,
            "related_msg_ref": related_msg_ref,
            "insert_idx": len(instructions) + len(state) + bg_data_offset,
            **bg_meta,
        })

    return messages, mem_result.get("digest_result", {})


# ══════════════════════════════════════════════════
#  Connor 自动总结（30 分钟无新消息自动触发，涵盖私聊+群聊）
# ══════════════════════════════════════════════════

_connor_last_msg_ts: float = 0.0       # 最后一条 Connor 相关消息的时间
_connor_digest_armed: bool = False     # 是否有待总结的新消息


def connor_1v1_on_message():
    """Connor 相关聊天产生新消息时调用（私聊或群聊），重置 30 分钟冷却"""
    global _connor_last_msg_ts, _connor_digest_armed
    _connor_last_msg_ts = time.time()
    _connor_digest_armed = True


async def _connor_1v1_auto_digest_loop():
    """后台循环：每 5 分钟检查一次，若 Connor 相关聊天已 30 分钟无新消息则自动总结"""
    global _connor_digest_armed
    while True:
        await asyncio.sleep(5 * 60)
        try:
            if not _connor_digest_armed:
                continue
            if _connor_last_msg_ts == 0:
                continue
            elapsed = time.time() - _connor_last_msg_ts
            if elapsed < 30 * 60:
                continue
            print(f"[chatroom_auto_digest] Connor 相关聊天已 {elapsed/60:.0f} 分钟无新消息，开始自动总结")
            result = await digest_chatroom(allow_ai_wishes=True)
            print(f"[chatroom_auto_digest] {result.get('message', '')}")
            # 总结完成后解除 armed，避免没有新消息时重复总结
            _connor_digest_armed = False
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[chatroom_auto_digest] ❌ 异常: {e}")
