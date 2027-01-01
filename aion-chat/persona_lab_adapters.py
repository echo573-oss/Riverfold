"""人格测试薄适配层：接入岚私聊与 Lumi 私聊现有配置、上下文构建与只读记忆召回。

未来接入其他人格只需：
1. 继承 PersonaAdapter 实现 get_display_name / get_formal_config / build_turn_context；
2. 调用 register_persona_adapter(...) 注册即可，共享核心与前端组件零改动。
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from ai_providers import _CODEX_COMPANION_INSTRUCTIONS_FILE
from chatroom import (
    _read_connor_persona,
    build_surfacing_chatroom_memories,
    fetch_chatroom_source_details,
    get_chatroom_names,
    load_chatroom_config,
    recall_chatroom_memories,
)
from config import (
    MODELS,
    SETTINGS,
    load_codex_custom_instructions,
    load_worldbook,
    normalize_codex_verbosity,
    resolve_model_key,
)
from context_blocks import (
    CTX_MEMORY,
    CTX_RULES,
    CTX_RUNTIME,
    DATA_KINDS,
    INSTRUCTION_KINDS,
    STATE_KINDS,
    ContextSegment,
    build_persona_prefix,
    context_message,
    segments_to_messages,
)
from context_builder import (
    _build_recall_query,
    build_context_segments,
    build_health_summary,
    build_memory_blocks,
    fetch_merged_timeline,
    render_merged_timeline,
    render_transcript_note,
    split_memory_blocks,
)
from music_presence import build_now_playing_block
from memory import (
    build_surfacing_memories,
    fetch_source_details,
    format_recalled_memories_for_prompt,
    instant_digest,
    recall_memories,
    select_recalled_memories,
)
from persona_lab_core import (
    AdapterContextResult,
    PersonaAdapter,
    register_persona_adapter,
)


def _read_default_base_instructions() -> str:
    try:
        if _CODEX_COMPANION_INSTRUCTIONS_FILE.is_file():
            return _CODEX_COMPANION_INSTRUCTIONS_FILE.read_text(encoding="utf-8")
    except Exception:
        pass
    return ""


def _resolve_default_model_for_aion() -> str:
    raw = str(SETTINGS.get("default_model") or "").strip()
    if raw:
        resolved = resolve_model_key(raw)
        if resolved in MODELS:
            return resolved
    for key, cfg in MODELS.items():
        if cfg.get("provider") == "codex_cli":
            return key
    return next(iter(MODELS.keys()), "")


def _resolve_default_model_for_connor() -> str:
    cfg = load_chatroom_config()
    raw = str(cfg.get("connor_model") or "").strip()
    if raw:
        resolved = resolve_model_key(raw)
        if resolved in MODELS:
            return resolved
    for key, mcfg in MODELS.items():
        if mcfg.get("provider") == "codex_cli":
            return key
    return _resolve_default_model_for_aion()


def _format_lab_history_messages(
    lab_messages: list[dict[str, Any]],
    *,
    ai_sender: str,
    context_limit: int,
) -> list[dict[str, Any]]:
    """把当前测试窗口的隔离消息转成严格遵守 CTX_TRANSCRIPT 契约的对话列表（跳过 UI-only system 提示）。"""
    dialogue = [m for m in (lab_messages or ()) if m.get("role") in ("user", "assistant")]
    window_slice = dialogue[-max(1, int(context_limit or 30)):]
    formatted: list[dict[str, Any]] = []
    for msg in window_slice:
        role = "assistant" if msg.get("role") == "assistant" else "user"
        content = str(msg.get("content") or "")
        if not content:
            continue
        formatted.append({
            "role": role,
            "content": content,
            "_timeline_sender": ai_sender if role == "assistant" else "user",
        })
    return formatted


def _summarize_recalled_entries(entries: list[dict[str, Any]], *, source_store: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in entries or []:
        if not isinstance(m, dict):
            continue
        out.append({
            "id": m.get("id"),
            "store": source_store,
            "type": m.get("type") or m.get("scope") or "",
            "content": str(m.get("content") or ""),
            "score": round(float(m["score"]), 4) if m.get("score") is not None else None,
            "importance": m.get("importance"),
            "source_start_ts": m.get("source_start_ts"),
            "source_end_ts": m.get("source_end_ts"),
            "evidence_summary": m.get("evidence_summary") or "",
        })
    return out


def _recent_for_digest(lab_messages: list[dict[str, Any]], user_content: str) -> list[dict[str, Any]]:
    recent = []
    dialogue = [m for m in (lab_messages or ()) if m.get("role") in ("user", "assistant")]
    for m in dialogue[-6:]:
        role = "assistant" if m.get("role") == "assistant" else "user"
        recent.append({"role": role, "content": str(m.get("content") or "")[:200]})
    if not recent and user_content:
        recent.append({"role": "user", "content": user_content[:200]})
    return recent[-3:]


def _format_cross_background_block(merged: list[dict[str, Any]], actor: str) -> str:
    if not merged:
        return ""
    rendered = render_merged_timeline(
        merged,
        actor,
        include_image_attachments=False,
        include_note=False,
    )
    lines = []
    for item in rendered[-12:]:
        sender = item.get("_timeline_sender") or item.get("role") or ""
        text = str(item.get("content") or "").strip()
        if text:
            lines.append(f"- [{sender}] {text[:300]}")
    if not lines:
        return ""
    return "[正式历史近期背景（只读参考，不属于当前测试窗口）]\n" + "\n".join(lines)


def resolve_time_travel_scene_ts(
    window: dict[str, Any] | None,
    effective_config: dict[str, Any] | None,
    *,
    now_ts: float | None = None,
) -> float | None:
    """计算历史节点时间模式下 AI 可见的场景时间（节点时间 + 进入分支后的自然流逝时长）。

    适用于历史分支测试窗与时空旅行原时空模式（scene_time_mode='branch_anchor'）；
    仅影响发给模型的场景时间文本，绝不修改宿主机时钟或数据库落盘时间戳。
    使用真实当前时间模式时返回 None。
    """
    cfg = effective_config or {}
    bm = (window or {}).get("branch_meta") or {}
    tt = bm.get("time_travel") if isinstance(bm, dict) else None
    scene_time_mode = str(cfg.get("scene_time_mode") or "").strip().lower()
    if scene_time_mode == "current":
        return None
    if scene_time_mode != "branch_anchor":
        # 兼容旧快照（未含 scene_time_mode 字段时按原时空模式判断）
        mode = str(cfg.get("time_travel_mode") or (tt.get("mode") if isinstance(tt, dict) else "") or "").strip().lower()
        if mode != "original":
            return None
    anchor_raw = cfg.get("scene_anchor_ts")
    if anchor_raw is None and isinstance(tt, dict):
        anchor_raw = tt.get("anchor_ts")
    if anchor_raw is None and isinstance(bm, dict):
        anchor_raw = bm.get("source_message_created_at")
    try:
        anchor_ts = float(anchor_raw)
    except (TypeError, ValueError):
        return None
    entered_raw = cfg.get("scene_entered_at")
    if entered_raw is None and isinstance(tt, dict):
        entered_raw = tt.get("entered_at")
    if entered_raw is None and isinstance(bm, dict):
        entered_raw = bm.get("branched_at")
    try:
        entered_ts = float(entered_raw) if entered_raw is not None else None
    except (TypeError, ValueError):
        entered_ts = None
    real_now = float(now_ts) if now_ts is not None else time.time()
    elapsed = max(0.0, real_now - entered_ts) if entered_ts is not None else 0.0
    return anchor_ts + elapsed


def _resolve_memory_cutoff_ts(
    window: dict[str, Any] | None,
    effective_config: dict[str, Any] | None,
) -> float | None:
    cfg = effective_config or {}
    if str(cfg.get("memory_recall_mode") or "").strip().lower() != "branch_cutoff":
        return None
    bm = (window or {}).get("branch_meta") or {}
    tt = bm.get("time_travel") if isinstance(bm, dict) else None
    for raw in (
        cfg.get("memory_cutoff_ts"),
        cfg.get("scene_anchor_ts"),
        tt.get("anchor_ts") if isinstance(tt, dict) else None,
        bm.get("source_message_created_at") if isinstance(bm, dict) else None,
    ):
        if raw not in (None, ""):
            try:
                return float(raw)
            except (TypeError, ValueError):
                continue
    return None


def _build_time_travel_rule_text(
    window: dict[str, Any] | None,
    effective_config: dict[str, Any] | None,
) -> str:
    cfg = effective_config or {}
    bm = (window or {}).get("branch_meta") or {}
    tt = bm.get("time_travel") if isinstance(bm, dict) else None
    mode = str(cfg.get("time_travel_mode") or (tt.get("mode") if isinstance(tt, dict) else "") or "").strip().lower()
    if mode not in ("original", "lookback"):
        return ""
    anchor_date = ""
    if isinstance(tt, dict) and tt.get("anchor_date"):
        anchor_date = str(tt["anchor_date"])
    elif isinstance(bm, dict) and bm.get("source_message_created_at"):
        try:
            anchor_date = datetime.fromtimestamp(float(bm["source_message_created_at"])).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OSError):
            anchor_date = ""
    letter_hint = (
        "若此刻自然生出想写一封信寄往以后的念头，可在回复末尾附带 "
        "`[FUTURE_LETTER_REQUEST: 一句简短灵感]`，系统会在后台为你单独写信并投入正式信箱（不要在聊天回复里直接写信件正文，也不要每轮刻意提及）。"
    )
    if mode == "original":
        return letter_hint
    date_part = f"（节点：{anchor_date}）" if anchor_date else ""
    return (
        f"[望后模式说明{date_part}]\n"
        "你们正从这段历史对话节点展开新对话；你保留着此刻的完整记忆与人格。\n"
        f"{letter_hint}"
    )


class AionPersonaAdapter(PersonaAdapter):
    """接入主私聊人格（routes/chat.py 管线对应的正式配置与只读记忆召回）。"""

    persona_id = "aion"

    def get_display_name(self) -> str:
        wb = load_worldbook()
        return str(wb.get("ai_name") or "AI").strip() or "AI"

    def get_formal_config(self) -> dict[str, Any]:
        wb = load_worldbook()
        return {
            "persona_id": self.persona_id,
            "display_name": self.get_display_name(),
            "model_key": _resolve_default_model_for_aion(),
            "persona_text": str(wb.get("ai_persona") or ""),
            "base_instructions": _read_default_base_instructions(),
            "reasoning_effort": str(SETTINGS.get("siwc_reasoning_effort") or "medium"),
            "verbosity": normalize_codex_verbosity(SETTINGS.get("codex_verbosity")),
            "temperature": None,
            "max_tokens": None,
            "memory_recall_mode": "all",
            "scene_time_mode": "current",
            "include_memory_recall": True,
            "include_live_context": True,
            "include_cross_messages": False,
            "include_system_capabilities": False,
            "context_limit": 30,
        }

    async def build_turn_context(
        self,
        *,
        window: dict[str, Any],
        lab_messages: list[dict[str, Any]],
        user_content: str,
        effective_config: dict[str, Any],
    ) -> AdapterContextResult:
        wb = dict(load_worldbook() or {})
        ai_name = str(wb.get("ai_name") or "AI")
        user_name = str(wb.get("user_name") or "用户")
        effective_persona = str(effective_config.get("persona_text") or "")
        model_key = str(effective_config.get("model_key") or "")
        context_limit = int(effective_config.get("context_limit") or 30)

        # 1. 指令通道：严格保持 [本地个性化指令] → [人设] → [用户信息] → [系统提示] 顺序
        instructions = build_persona_prefix(
            wb,
            persona_title=f"[系统设定 - {ai_name}人设]",
            user_title=f"[系统设定 - {user_name}信息]",
            codex_instructions=load_codex_custom_instructions(),
            persona_text=effective_persona,
        )

        scene_ts = resolve_time_travel_scene_ts(window, effective_config)
        is_historical_scene = scene_ts is not None
        include_system_capabilities = bool(effective_config.get("include_system_capabilities", False))
        include_live_context = (
            bool(effective_config["include_live_context"])
            if "include_live_context" in effective_config and effective_config["include_live_context"] is not None
            else (not is_historical_scene)
        )
        memory_cutoff_ts = _resolve_memory_cutoff_ts(window, effective_config)

        if not include_system_capabilities and not include_live_context:
            inst_segs: list[ContextSegment] = []
            state_segs: list[ContextSegment] = []
            data_segs: list[ContextSegment] = []
            health_text = ""
            now_playing_text = ""
        else:
            # 复用主私聊上下文片段（只读，不传 conv_id 避免触发任何正式窗口互动状态）
            if include_system_capabilities:
                segments, health_text, now_playing_text = await asyncio.gather(
                    build_context_segments(
                        user_name,
                        whisper_mode=False,
                        model_key=model_key,
                        profile_query=user_content,
                        profile_audience="aion",
                        include_kitchen=True,
                        include_system_capabilities=True,
                        include_live_context=include_live_context,
                    ),
                    build_health_summary(),
                    build_now_playing_block(),
                )
            else:
                segments = await build_context_segments(
                    user_name,
                    whisper_mode=False,
                    model_key=model_key,
                    profile_query=user_content,
                    profile_audience="aion",
                    include_kitchen=False,
                    include_system_capabilities=False,
                    include_live_context=include_live_context,
                )
                health_text = ""
                now_playing_text = ""
            inst_segs = [s for s in segments if s.kind in INSTRUCTION_KINDS]
            state_segs = [s for s in segments if s.kind in STATE_KINDS]
            data_segs = [s for s in segments if s.kind in DATA_KINDS]

        instructions += segments_to_messages(inst_segs)
        tt_rule_text = _build_time_travel_rule_text(window, effective_config)
        if tt_rule_text:
            instructions += segments_to_messages([ContextSegment(CTX_RULES, tt_rule_text)])
        extra_instructions = str(effective_config.get("extra_instructions") or "").strip()
        if extra_instructions:
            instructions += segments_to_messages([ContextSegment(CTX_RULES, extra_instructions)])

        # 2. 状态通道（保留 CURRENT_TIME_PREFIX 以维持三通道排序契约）
        state = segments_to_messages(state_segs)
        now_dt = datetime.fromtimestamp(scene_ts) if is_historical_scene else datetime.now()
        now_str = now_dt.strftime("%Y年%m月%d日  %H:%M:%S")
        runtime_text = f"系统当前的准确时间是 {now_str}"
        if health_text:
            runtime_text += health_text
        state += segments_to_messages([ContextSegment(CTX_RUNTIME, runtime_text)])
        if now_playing_text:
            state += segments_to_messages([ContextSegment(CTX_RUNTIME, now_playing_text)])

        # 3. 资料通道（正式只读记忆召回 + 可选只读跨窗口正式背景）
        data = segments_to_messages(data_segs)
        recalled_entries: list[dict[str, Any]] = []
        recalled_raw: list[dict[str, Any]] = []
        surfaced_raw: list[dict[str, Any]] = []
        recall_keywords: list[str] = []
        recall_query = ""

        if effective_config.get("include_memory_recall", True):
            actual_recent = _recent_for_digest(lab_messages, user_content)
            try:
                digest_result = await instant_digest(actual_recent)
            except Exception:
                digest_result = {}
            recall_keywords = list(digest_result.get("keywords") or [])
            topic = str(digest_result.get("topic") or "")
            is_search_needed = bool(digest_result.get("is_search_needed") or digest_result.get("require_detail"))
            recall_query = _build_recall_query(
                topic,
                recall_keywords,
                query_text=user_content,
                recent_messages=actual_recent,
                status=str(digest_result.get("status") or ""),
            )
            surfacing_topic = "" if recall_query else topic

            async def _do_surfacing():
                kwargs: dict[str, Any] = {"worldbook_persona": effective_persona}
                if memory_cutoff_ts is not None:
                    kwargs["max_ts"] = memory_cutoff_ts
                return await build_surfacing_memories(surfacing_topic, recall_keywords, **kwargs)

            async def _do_recall():
                if recall_query:
                    kwargs: dict[str, Any] = {
                        "query_keywords": recall_keywords,
                        "top_k": 10,
                        "worldbook_persona": effective_persona,
                    }
                    if memory_cutoff_ts is not None:
                        kwargs["max_ts"] = memory_cutoff_ts
                    return await recall_memories(recall_query, **kwargs)
                return [], []

            (surfaced, surfaced_ids), (matched_mems, _top6) = await asyncio.gather(
                _do_surfacing(), _do_recall()
            )
            recalled = (
                select_recalled_memories(
                    matched_mems, None, surfaced=surfaced, surfaced_ids=surfaced_ids
                )
                if recall_query
                else []
            )
            surfaced_raw = [dict(m) for m in (surfaced or ()) if isinstance(m, dict)]
            recalled_raw = [dict(m) for m in (recalled or ()) if isinstance(m, dict)]
            detail_text = ""
            if is_search_needed and recalled:
                top_source = next((r for r in recalled if r.get("source_start_ts")), None)
                if top_source:
                    detail_kwargs: dict[str, Any] = {}
                    if memory_cutoff_ts is not None:
                        detail_kwargs["max_ts"] = memory_cutoff_ts
                    detail_text = await fetch_source_details([top_source], recall_keywords, **detail_kwargs)

            if surfaced:
                bg_lines = format_recalled_memories_for_prompt(surfaced)
                if bg_lines:
                    msg = context_message(CTX_MEMORY, f"[背景记忆]\n{bg_lines}")
                    if msg:
                        data.append(msg)
            if recalled:
                mem_lines = format_recalled_memories_for_prompt(recalled)
                mem_block = f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}"
                if detail_text:
                    mem_block += (
                        "\n\n[记忆来源原文]\n以下是相关记忆挂载的来源原文：\n"
                        f"{detail_text}"
                    )
                msg = context_message(CTX_MEMORY, mem_block)
                if msg:
                    entries = [format_recalled_memories_for_prompt([m]) for m in recalled if m]
                    if entries:
                        msg["_recalled_memory_entries"] = entries
                    data.append(msg)

            recalled_entries = (
                _summarize_recalled_entries(surfaced, source_store="main_surfacing")
                + _summarize_recalled_entries(recalled, source_store="main_recall")
            )

        if effective_config.get("include_cross_messages", False):
            merged = await fetch_merged_timeline(
                "aion",
                min(context_limit, 16),
                include_group=True,
                include_peer_dm=False,
            )
            cross_block = _format_cross_background_block(merged, "aion")
            if cross_block:
                msg = context_message(CTX_MEMORY, cross_block)
                if msg:
                    data.append(msg)

        # 4. 隔离测试对话历史（严格遵守 CTX_TRANSCRIPT 唯一读法说明铁律）
        history = _format_lab_history_messages(
            lab_messages, ai_sender="aion", context_limit=context_limit
        )
        transcript_note = render_transcript_note()
        if transcript_note is not None:
            history.insert(0, transcript_note)

        return AdapterContextResult(
            messages=instructions + state + data + history,
            recalled_memories=recalled_entries,
            recalled_raw=recalled_raw,
            surfaced_raw=surfaced_raw,
            recall_keywords=recall_keywords,
            recall_query=recall_query,
            recall_source="main_memories",
        )


class ConnorPersonaAdapter(PersonaAdapter):
    """接入聊天室 1v1 人格（routes/chatroom.py 管线对应的正式配置与只读记忆召回）。"""

    persona_id = "connor"

    def get_display_name(self) -> str:
        _user, _aion, connor_name = get_chatroom_names()
        return str(connor_name or "第二AI").strip() or "第二AI"

    def get_formal_config(self) -> dict[str, Any]:
        return {
            "persona_id": self.persona_id,
            "display_name": self.get_display_name(),
            "model_key": _resolve_default_model_for_connor(),
            "persona_text": str(_read_connor_persona() or ""),
            "base_instructions": _read_default_base_instructions(),
            "reasoning_effort": str(SETTINGS.get("siwc_reasoning_effort") or "medium"),
            "verbosity": normalize_codex_verbosity(SETTINGS.get("codex_verbosity")),
            "temperature": None,
            "max_tokens": None,
            "memory_recall_mode": "all",
            "scene_time_mode": "current",
            "include_memory_recall": True,
            "include_live_context": True,
            "include_cross_messages": False,
            "include_system_capabilities": False,
            "context_limit": 30,
        }

    async def build_turn_context(
        self,
        *,
        window: dict[str, Any],
        lab_messages: list[dict[str, Any]],
        user_content: str,
        effective_config: dict[str, Any],
    ) -> AdapterContextResult:
        wb = dict(load_worldbook() or {})
        user_name, _ai_name, connor_name = get_chatroom_names()
        effective_persona = str(effective_config.get("persona_text") or "")
        context_limit = int(effective_config.get("context_limit") or 30)

        # 1. 指令通道：复用 build_connor_1v1_context 的人格组装口径
        instructions = build_persona_prefix(
            wb,
            persona_title=f"[系统设定 - {connor_name}人设]",
            user_title=f"[系统设定 - {user_name}信息]",
            persona_text=effective_persona,
            include_system_prompt=False,
        )
        scene_ts = resolve_time_travel_scene_ts(window, effective_config)
        is_historical_scene = scene_ts is not None
        include_system_capabilities = bool(effective_config.get("include_system_capabilities", False))
        include_live_context = (
            bool(effective_config["include_live_context"])
            if "include_live_context" in effective_config and effective_config["include_live_context"] is not None
            else (not is_historical_scene)
        )
        memory_cutoff_ts = _resolve_memory_cutoff_ts(window, effective_config)

        state: list[dict[str, Any]] = []
        data: list[dict[str, Any]] = []
        if include_system_capabilities or include_live_context:
            segments = await build_context_segments(
                user_name,
                who="connor",
                whisper_mode=False,
                include_kitchen=False,
                profile_query=user_content,
                profile_audience="connor",
                include_system_capabilities=include_system_capabilities,
                include_live_context=include_live_context,
            )
            for seg in segments:
                msg = seg.to_message()
                if msg is None:
                    continue
                if seg.kind in INSTRUCTION_KINDS:
                    instructions.append(msg)
                elif seg.kind in STATE_KINDS:
                    state.append(msg)
                else:
                    data.append(msg)

        tt_rule_text = _build_time_travel_rule_text(window, effective_config)
        if tt_rule_text:
            instructions += segments_to_messages([ContextSegment(CTX_RULES, tt_rule_text)])
        extra_instructions = str(effective_config.get("extra_instructions") or "").strip()
        if extra_instructions:
            instructions += segments_to_messages([ContextSegment(CTX_RULES, extra_instructions)])

        instructions.append({
            "role": "system",
            "content": "[私聊说明]\n你现在在和用户的私聊窗口中。",
            "_ctx": CTX_RULES,
        })

        # 状态通道时间块（严格遵循场景时间设置，且仅在开启系统能力时附带健康摘要）
        now_dt = datetime.fromtimestamp(scene_ts) if is_historical_scene else datetime.now()
        now_str = now_dt.strftime("%Y年%m月%d日  %H:%M:%S")
        runtime_text = f"系统当前的准确时间是 {now_str}"
        if include_system_capabilities:
            health_text = await build_health_summary()
            if health_text:
                runtime_text += health_text
        rt_msg = context_message(CTX_RUNTIME, runtime_text)
        if rt_msg:
            state.append(rt_msg)

        # 2. 记忆召回（严格只读 chatroom_memories，绝不越权读取主私聊 memories）
        recalled_entries: list[dict[str, Any]] = []
        recall_keywords: list[str] = []
        recall_query = ""
        captured_recalled: list[dict[str, Any]] = []
        captured_surfaced: list[dict[str, Any]] = []

        if effective_config.get("include_memory_recall", True):
            actual_recent = _recent_for_digest(lab_messages, user_content)

            async def _chatroom_recall(query: str, keywords: list[str]):
                nonlocal recall_query, recall_keywords
                recall_query = query
                recall_keywords = list(keywords or [])
                kwargs: dict[str, Any] = {"top_k": 10, "min_results": 0}
                if memory_cutoff_ts is not None:
                    kwargs["max_ts"] = memory_cutoff_ts
                rows = await recall_chatroom_memories(
                    query, "", "connor", keywords, **kwargs
                )
                captured_recalled.extend(rows or [])
                return rows

            async def _chatroom_surfacing(topic: str, keywords: list[str]):
                kwargs: dict[str, Any] = {}
                if memory_cutoff_ts is not None:
                    kwargs["max_ts"] = memory_cutoff_ts
                res = await build_surfacing_chatroom_memories(topic, keywords, **kwargs)
                if isinstance(res, tuple) and res:
                    captured_surfaced.extend(res[0] or [])
                elif isinstance(res, list):
                    captured_surfaced.extend(res)
                return res

            async def _chatroom_source(memories: list[dict], keywords: list[str]):
                kwargs: dict[str, Any] = {}
                if memory_cutoff_ts is not None:
                    kwargs["max_ts"] = memory_cutoff_ts
                return await fetch_chatroom_source_details(memories, keywords, **kwargs)

            mem_result = await build_memory_blocks(
                user_content,
                recent_messages=actual_recent,
                use_main_memories=False,
                chatroom_recall_fn=_chatroom_recall,
                chatroom_surfacing_fn=_chatroom_surfacing,
                chatroom_source_fn=_chatroom_source,
                always_include_recalled=True,
            )
            _runtime_block, background_block, related_block = split_memory_blocks(mem_result)
            if background_block:
                bg_msg = context_message(CTX_MEMORY, background_block)
                if bg_msg:
                    data.append(bg_msg)
            if related_block:
                rel_msg = context_message(CTX_MEMORY, related_block)
                if rel_msg:
                    if mem_result.get("recalled_memory_entries"):
                        rel_msg["_recalled_memory_entries"] = list(mem_result["recalled_memory_entries"])
                    elif captured_recalled:
                        rel_msg["_recalled_memory_entries"] = [
                            format_recalled_memories_for_prompt([m]) for m in captured_recalled if m
                        ]
                    data.append(rel_msg)
            recalled_entries = (
                _summarize_recalled_entries(captured_surfaced, source_store="chatroom_surfacing")
                + _summarize_recalled_entries(captured_recalled, source_store="chatroom_recall")
            )

        if include_system_capabilities:
            now_playing_text = await build_now_playing_block()
            if now_playing_text:
                np_msg = context_message(CTX_RUNTIME, now_playing_text)
                if np_msg:
                    state.append(np_msg)

        if effective_config.get("include_cross_messages", False):
            merged = await fetch_merged_timeline(
                "connor",
                min(context_limit, 16),
                include_group=True,
                include_peer_dm=False,
            )
            cross_block = _format_cross_background_block(merged, "connor")
            if cross_block:
                c_msg = context_message(CTX_MEMORY, cross_block)
                if c_msg:
                    data.append(c_msg)

        # 3. 隔离测试对话历史（严格遵守 CTX_TRANSCRIPT 唯一读法说明铁律）
        history = _format_lab_history_messages(
            lab_messages, ai_sender="connor", context_limit=context_limit
        )
        transcript_note = render_transcript_note()
        if transcript_note is not None:
            history.insert(0, transcript_note)

        return AdapterContextResult(
            messages=instructions + state + data + history,
            recalled_memories=recalled_entries,
            recalled_raw=[dict(m) for m in captured_recalled if isinstance(m, dict)],
            surfaced_raw=[dict(m) for m in captured_surfaced if isinstance(m, dict)],
            recall_keywords=recall_keywords,
            recall_query=recall_query,
            recall_source="chatroom_memories",
        )


def register_builtin_persona_adapters() -> None:
    register_persona_adapter(AionPersonaAdapter())
    register_persona_adapter(ConnorPersonaAdapter())


register_builtin_persona_adapters()
