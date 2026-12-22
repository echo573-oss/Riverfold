import residents
from toy_profiles import allow_legacy as allow_legacy_toy, state as toy_selection_state
"""
聊天核心路由：对话 CRUD、消息 CRUD、send_message、regenerate
"""

import json, time, asyncio, re, shutil
from datetime import datetime
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Optional, List, Any

from config import DEFAULT_MODEL, MODELS, load_worldbook, SETTINGS, UPLOADS_DIR, ALBUM_IMAGES_DIR, CODEX_UPLOADS_DIR, PUBLIC_DIR, resolve_model_key, resolve_model_transport_mode, load_codex_custom_instructions
from database import get_db
from private_messages import insert_private_message, update_private_message, delete_private_message
from private_reply import prepare_private_reply
from sync_events import attach_sync_seq
from config import window_effort
from ws import manager
from memory_observability import RecallTrace
import native_working_memory
import cacl
from system_logs import (
    append_tool_executions,
    collect_turn_tools,
    emit_chat_debug,
    update_tool_execution,
)
from text_command_logging import (
    extract_text_protocol_commands,
    finalize_text_command_records,
)
from reply_timing import model_started
from generation_control import (current_generation, cancellable, cancel_generation, generation_status, GenerationQueue, spawn_generation_task)
from cancelled_reply import save_cancelled_replies
from active_window_state import record_aion_private_active
from ai_providers import stream_ai, CLI_STATUS_PREFIX, model_chat_idle_timeout
from kitchen_chat import chat_stream as kitchen_stream, finish_reply as finish_kitchen_reply
from memory import (
    recall_memories, instant_digest, fetch_source_details, build_surfacing_memories,
    get_embedding, format_recalled_memories_for_prompt,
    insert_private_memory_records as _insert_private_memory_records,
    clean_timeline_query_text,
    select_recalled_memories, dedupe_memories, _is_user_timeline_entry,
)
from memory_write_policy import resolve_memory_kind
from camera import cam, CAM_CHECK_CMD, perform_cam_check, build_monitor_alert_data
from activity import get_activity_summary_for_prompt, async_get_user_dynamics_for_prompt
from message_dedup import build_message_dedupe_key, reserve_message_ingress
from routes.files import export_conversation
from routes.music import MUSIC_CMD_PATTERN
from music_presence import build_now_playing_block
from music_station import record_music_request
from song_gen import SONG_CMD_PATTERN, clean_song_visible_reply
from stream_reply import resolve_stream_failure
from widget_control import process_widget_control_commands
from stream_safety import (
    CHAT_STREAM_POLICY,
    StreamActivity,
    StreamSafetyResult,
    consume_safe_stream,
)
from safe_live_stream import consume_safe_live_stream
from realtime_stream_transport import consume_realtime_transport
from tts import TTSStreamer
from voice_call_context import consume_voice_call_runtime_block
from wechat_bridge import (
    dispatch_wechat_message,
    process_wechat_outbound_commands,
    record_wechat_route,
)
from band_commands import process_band_vibration, with_band_vibration_attachment
from hug_pillow_commands import process_hug_pillow_commands
from capabilities import process_pat_commands
from game_invites import process_game_invites
from compositions import process_compositions
from agent_delegation import process_delegation_commands
from rps import (process_rps_commands, notification_message, prepare_invitation,
                 publish_round, validate_send, reply_round_id)
from app_supervision_ai import (
    queue_app_supervision_reply_command,
    broadcast_app_supervision_command,
)
from capabilities import is_capability_enabled
from intimacy_skill import (
    build_play_prompt,
    get_card_preview as get_intimacy_preview,
    get_state as get_intimacy_state,
    set_enabled as set_intimacy_enabled,
    start_session as start_intimacy_session,
)
from active_memory_search import (
    continue_memory_search,
    MemorySearchRequest,
    extract_memory_search_requests,
    format_memory_search_context,
    search_actor_memories,
)

MOMENT_CMD_PATTERN = re.compile(r'\[MOMENT:(.+?)(?:\|(true|false))?\]')
MEMORY_CMD_PATTERN = re.compile(
    r'\[\s*M[\u200b\u200c\u200d\ufeff]*E[\u200b\u200c\u200d\ufeff]*M[\u200b\u200c\u200d\ufeff]*O[\u200b\u200c\u200d\ufeff]*R[\u200b\u200c\u200d\ufeff]*Y\s*[：:]\s*([^\]]+)\]',
    re.IGNORECASE,
)
ACTIVITY_CHECK_PATTERN = re.compile(r'\[查看动态:(\d+)\]')
SELFIE_CMD_PATTERN = re.compile(r'\[SELFIE:\s*([^\]]+)\]')
DRAW_CMD_PATTERN = re.compile(r'\[DRAW:\s*([^\]]+)\]')
TRANSFER_CMD_PATTERN = re.compile(r'\[转账[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]')


def _private_memory_search_requests(text: str) -> list[MemorySearchRequest]:
    """Return memory requests even when the model adds a natural preface."""
    _cleaned, requests = extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )
    return requests


def _private_memory_search_parse(
    text: str,
) -> tuple[str, list[MemorySearchRequest]]:
    return extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )

# ── 活跃生成任务（用于 abort 取消） ──
active_generations: dict[str, asyncio.Event] = {}  # conv_id → cancel_event
VIDEO_CALL_CMD = '[视频电话]'
THEATER_STAT_PATTERN = re.compile(r'\[剧场属性[：:]([^\s]+)\s*([+\-＋－]\d+)\]')
THEATER_ITEM_PATTERN = re.compile(r'\[剧场道具[：:]([^\]]+)\]')

# 允许进入上下文的 system 消息关键词（点歌、查看监控、查看动态）
_SYSTEM_MSG_CONTEXT_KEYWORDS = ('查看了监控', '搜索了', '点歌', '点了一首', '推荐了', '查看了动态', '视频通话', '本条为微信消息')
from context_builder import (
    fetch_merged_timeline, render_merged_timeline, build_health_summary,
    build_context_segments, render_transcript_note, append_message_meta,
    WISH_CMD_PATTERN, _build_recall_query, strip_tool_commands,
    BAND_VIBRATE_CMD_PATTERN,
)
from context_blocks import (
    CTX_MEMORY,
    CTX_RULES,
    CTX_RUNTIME,
    CTX_TRANSCRIPT,
    DATA_KINDS,
    INSTRUCTION_KINDS,
    STATE_KINDS,
    ContextSegment,
    build_persona_prefix,
    channel_messages,
    insert_context_message,
    segments_to_messages,
)


def _insert_private_recalled_memory(
    history: list,
    insert_at: int,
    mem_block: str,
    *,
    matched_mems: list | None,
    surfaced: list,
    surfaced_ids: set,
    recalled: list,
    detail_text: str = "",
    limit: int = 4,
    recall_trace=None,
) -> int:
    """插入私聊 `[相关记忆]` 块，并附上整卡结构化条目与达标候选行供热会话去重补位。"""
    inserted = insert_context_message(history, insert_at, CTX_MEMORY, mem_block)
    if inserted:
        pos = max(0, min(len(history) - 1, int(insert_at)))
        msg_ref = history[pos]
        entries = [format_recalled_memories_for_prompt([m]) for m in (recalled or ()) if m]
        if entries:
            msg_ref["_recalled_memory_entries"] = entries
            msg_ref["_recalled_memory_header"] = "[相关记忆]\n你脑海中与当前话题相关的记忆："
        if detail_text:
            msg_ref["_recalled_memory_source_block"] = (
                "[记忆来源原文]\n以下是相关记忆挂载的来源原文；旧记忆没有精确来源时才会按时间范围回退筛选原文：\n"
                f"{detail_text}"
            )
        backup, backup_lines = [], []
        if matched_mems:
            valid = [
                m for m in matched_mems
                if ("score" not in m) or float(m.get("score") or 0.0) >= 0.45
            ]
            if valid:
                recalled_ids = {m.get("id") for m in (recalled or ()) if m.get("id")}
                backup = dedupe_memories(
                    valid,
                    existing=list(surfaced or ()) + list(recalled or ()),
                    exclude_ids=set(surfaced_ids or ()) | recalled_ids,
                )[:limit]
                backup_lines = [format_recalled_memories_for_prompt([m]) for m in backup if m]
                if backup_lines:
                    msg_ref["_backup_memory_lines"] = backup_lines
        if recall_trace is not None:
            recall_trace.bind_prompt(recalled or [], entries, backup, backup_lines)
    return inserted


def _render_private_plain_background(surfaced: list) -> str:
    """渲染主私聊纯外部背景记忆（不包含任何 TOC，用于异常降级）。"""
    if not surfaced:
        return ""
    unresolved_lines = [
        f"📌 {format_recalled_memories_for_prompt([m])[2:]}（还没做/还没去）"
        for m in surfaced
        if m.get("unresolved")
    ]
    normal_lines = [
        format_recalled_memories_for_prompt([m])
        for m in surfaced
        if not m.get("unresolved")
    ]
    mem_text = "\n".join(unresolved_lines + normal_lines)
    if not mem_text:
        return ""
    return (
        "[背景记忆]\n以下是你记得的近期事件和需要关注的事项，"
        f"在对话中如果有关联可以自然提起：\n{mem_text}"
    )


async def _build_private_background_and_toc_with_rev(
    *,
    conv_id: str,
    merged: list,
    surfaced: list,
    recalled: list,
) -> tuple[str, object]:
    """在同一快照下构建主私聊 [背景记忆] 合流文本与目录版本令牌。"""
    try:
        from window_toc import build_merged_background_with_revision

        return await build_merged_background_with_revision(
            "private",
            conv_id or "",
            actor="aion",
            surfaced_memories=surfaced,
            recalled_memories=recalled,
            timeline_messages=merged,
        )
    except Exception:
        return _render_private_plain_background(surfaced), None


async def _build_private_background_and_toc(
    *,
    conv_id: str,
    merged: list,
    surfaced: list,
    recalled: list,
) -> str:
    """构建主私聊 [背景记忆] 与早于近期原文且未被覆盖的窗口目录合流文本。"""
    merged_bg, _ = await _build_private_background_and_toc_with_rev(
        conv_id=conv_id,
        merged=merged,
        surfaced=surfaced,
        recalled=recalled,
    )
    return merged_bg


async def _inject_private_background_and_toc(
    history: list,
    index: int,
    *,
    conv_id: str,
    merged: list,
    surfaced: list,
    recalled: list,
    toc_meta: dict | None = None,
) -> int:
    """将主私聊 [背景记忆] 与早于近期原文且未被覆盖的窗口目录合流成正序时间线并注入资料通道。"""
    merged_bg, rev_before = await _build_private_background_and_toc_with_rev(
        conv_id=conv_id,
        merged=merged,
        surfaced=surfaced,
        recalled=recalled,
    )
    inserted = insert_context_message(history, index, CTX_MEMORY, merged_bg) if merged_bg else 0
    if toc_meta is not None:
        toc_meta.clear()
        toc_meta.update({
            "rev_before": rev_before,
            "bg_msg_ref": history[index] if inserted == 1 else None,
            "insert_idx": index,
        })
    return inserted


async def _refresh_private_toc_before_model(
    history: list,
    *,
    conv_id: str,
    merged: list,
    surfaced: list,
    recalled: list,
    toc_meta: dict | None,
) -> None:
    """私聊调用模型前复核目录版本，命中变更则同步重建，异常时安全降级为纯背景记忆。"""
    if not toc_meta or not conv_id:
        return
    try:
        from window_toc import refresh_background_message_if_stale

        updated_ref = await refresh_background_message_if_stale(
            history,
            scope_type="private",
            scope_id=conv_id,
            actor="aion",
            rev_before=toc_meta.get("rev_before"),
            bg_msg_ref=toc_meta.get("bg_msg_ref"),
            insert_idx=int(toc_meta.get("insert_idx") or 0),
            surfaced_memories=surfaced,
            recalled_memories=recalled,
            timeline_messages=merged,
            fallback_background=_render_private_plain_background(surfaced),
            has_surfaced_list=True,
        )
        toc_meta["bg_msg_ref"] = updated_ref
    except Exception:
        bg_ref = toc_meta.get("bg_msg_ref")
        plain = _render_private_plain_background(surfaced)
        msg_obj = context_message(CTX_MEMORY, plain) if plain else None
        if msg_obj is not None:
            if bg_ref is not None:
                bg_ref["content"] = msg_obj["content"]
            else:
                target_idx = max(0, min(int(toc_meta.get("insert_idx") or 0), len(history)))
                insert_context_message(history, target_idx, CTX_MEMORY, plain)
        elif bg_ref is not None and bg_ref in history:
            history.remove(bg_ref)
            toc_meta["bg_msg_ref"] = None
from music import search_songs, get_audio_url
from schedule import (
    ALARM_CMD, MONITOR_CMD, REMINDER_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD,
    process_schedule_commands,
)
from mcp_client import mcp_manager
from mcp_chat import inject_private_mcp_context
from luckin import (
    LuckinOrderError,
    handle_luckin_commands,
    luckin_payment_attachments,
    query_luckin_order_detail,
)
from link_preview import build_link_preview_attachments, strip_urls_for_message
from xhs_share import add_shared_post, fill_shared_preview
from web_search import (
    WEB_EXTRACT_CMD_PATTERN,
    WEB_SEARCH_CMD_PATTERN,
    WebCommandStreamFilter,
    clean_web_command_text,
    extract_followup_web_commands,
    followup_web_verification_hint,
    format_web_system_message,
    run_web_commands,
    web_command_keys,
)
from location import (
    WEATHER_CMD_PATTERN,
    format_weather_system_message,
    query_amap_weather_for_cities,
)
from lounge_visit_commands import (
    LoungeVisitCommandStreamFilter,
    handle_lounge_visit_commands,
    is_chat_visit_friend_allowed,
)
from safe_live_stream import RoomNoteCommandStreamFilter
from rooms import process_chat_room_note_commands


def _process_voice_attachments_in_history(history: list, keep_idx: int = -1):
    """处理历史消息中的语音/视频附件：
    - 所有语音/视频消息的转写文本注入 content
    - keep_idx 位置的消息保留媒体 URL（-1 表示最新一条用户消息）
    - 其他消息移除所有附件
    """
    if keep_idx < 0:
        for i in range(len(history) - 1, -1, -1):
            if history[i].get("role") == "user":
                keep_idx = i
                break
    for i, msg in enumerate(history):
        atts = msg.get("attachments", [])
        if not atts:
            if i != keep_idx:
                msg["attachments"] = []
            continue
        is_kept = (i == keep_idx)
        orig = msg["content"].strip() if msg.get("content") else ""
        is_timeline_msg = "_timeline_sender" in msg
        media_transcripts = []
        non_media_atts = []
        for att in atts:
            if isinstance(att, dict) and att.get("type") == "voice":
                transcript = str(att.get("transcript") or "").strip()
                label = f"[语音消息] {transcript}"
                if transcript and label not in orig and not (is_timeline_msg and transcript in orig):
                    media_transcripts.append(label)
                if is_kept:
                    non_media_atts.append(att)  # Preserve voice type for WebM/MP4 audio containers.
            elif isinstance(att, dict) and att.get("type") == "video_clip":
                transcript = str(att.get("transcript") or "").strip()
                label = f"[视频通话] {transcript}"
                if transcript and label not in orig and not (is_timeline_msg and transcript in orig):
                    media_transcripts.append(label)
                if is_kept:
                    non_media_atts.append(att.get("url", ""))
            else:
                non_media_atts.append(att)
        if media_transcripts:
            vt = "\n".join(media_transcripts)
            msg["content"] = vt + (f"\n{orig}" if orig else "")
        msg["attachments"] = non_media_atts


async def _build_private_context_messages(
    *,
    user_name: str,
    ai_name: str,
    model_key: str,
    whisper_mode: bool = False,
    conv_id: str = "",
    query_text: str = "",
    extra_rules: tuple = (),
    voice_runtime_text: str = "",
    merged_timeline: list | None = None,
) -> list:
    """构建主私聊的上下文消息（不含人设与真实对话）。

    返回的消息按通道排序：指令通道（能力、状态、玩法提示）在前，资料通道
    （画像、外部回忆）在后。各通道内部不再配伪造的确认回复——那是旧做法，
    会让模型把上下文当成"上一轮谈好的条件"。
    """
    segments, health_text, now_playing_text = await asyncio.gather(
        build_context_segments(
            user_name,
            whisper_mode=whisper_mode,
            model_key=model_key,
            profile_query=query_text,
            profile_audience='aion',
            include_kitchen=True,
        ),
        build_health_summary(),
        build_now_playing_block(),
    )

    instructions = [s for s in segments if s.kind in INSTRUCTION_KINDS]
    state = [s for s in segments if s.kind in STATE_KINDS]
    data = [s for s in segments if s.kind in DATA_KINDS]
    messages = segments_to_messages(instructions)

    # 互动玩法提示属于规则，走指令通道
    rule_texts = []
    if conv_id:
        play_prompt = build_play_prompt(
            "private",
            conv_id,
            "private",
            actor="aion",
            user_name=user_name,
            actor_names=(ai_name, ""),
        )
        if play_prompt:
            rule_texts.append(play_prompt)
    rule_texts.extend(text for text in extra_rules if text)
    if rule_texts:
        messages += segments_to_messages(
            [ContextSegment(CTX_RULES, text) for text in rule_texts]
        )

    # 状态通道：日程 / 位置 / 设备状态，然后是当前时间与健康摘要。
    # 这些是此刻的事实，不是指令，所以走 user 角色而不是 system。
    messages += segments_to_messages(state)

    # 当前时间是 Prompt Cache 的分界点——之前的内容相对稳定，之后全是动态内容。
    now_str = datetime.now().strftime("%Y年%m月%d日  %H:%M:%S")
    runtime_text = f"系统当前的准确时间是 {now_str}"
    if health_text:
        runtime_text += health_text
    messages += segments_to_messages([ContextSegment(CTX_RUNTIME, runtime_text)])

    # 当前时间之后都是动态事实。没在听、或心跳过期时这里什么都不加。
    if now_playing_text:
        messages += segments_to_messages([ContextSegment(CTX_RUNTIME, now_playing_text)])
    if voice_runtime_text.strip():
        messages += segments_to_messages([ContextSegment(CTX_RUNTIME, voice_runtime_text)])

    messages += segments_to_messages(data)
    if merged_timeline:
        from document_attachments import build_document_context_messages
        existing_chars = sum(len(str(m.get("content") or "")) for m in messages)
        doc_messages = build_document_context_messages(
            merged_timeline,
            model_key=model_key,
            existing_context_chars=existing_chars,
            latest_user_text=query_text,
            scope_key=f"private:{conv_id}" if conv_id else "private",
        )
        if doc_messages:
            messages += doc_messages
    return messages

router = APIRouter()

POI_SEARCH_PATTERN = re.compile(r'\[POI_SEARCH:([^\]]+)\]')
TOY_CMD_PATTERN = re.compile(r'\[TOY:(\d|STOP)\]')
PET_CMD_PATTERN = re.compile(r'\[PET:([a-z_\-]+)\]', re.IGNORECASE)
HOME_CMD_PATTERN = re.compile(r'\[HOME:([^\]]+)\]', re.IGNORECASE)
META_TAG_PATTERN = re.compile(r'\s*<meta>.*?</meta>', re.DOTALL)
ORPHAN_HOME_ARGS_PATTERN = re.compile(
    r'(?im)^\s*[^\n\[]+\|(?:mode|hvac_mode|temperature|temp|fan_mode|fan|swing_mode|swing)\s*=[^\n\]]*\]?\s*$'
)
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
_MD_IMAGE_PATTERN = re.compile(r'!\[[^\]]*\]\(([^)]+)\)')
_MD_LINK_PATTERN = re.compile(r'(?<!!)\[[^\]]+\]\(([^)]+)\)')
_BARE_HTTP_IMAGE_PATTERN = re.compile(r'(?<!["\'(])https?://[^\s<>"\']+\.(?:png|jpe?g|gif|webp)(?:\?[^\s<>"\']*)?', re.I)
_BARE_LOCAL_IMAGE_PATTERN = re.compile(r'(?<![\w/])(?:[A-Za-z]:[\\/][^\s<>"\']+\.(?:png|jpe?g|gif|webp))', re.I)

TOY_PRESET_NAMES = {1:'微风轻拂',2:'春水初生',3:'暗流涌动',4:'如梦似幻',5:'情潮渐涨',6:'烈焰焚身',7:'极乐之巅',8:'魂飞魄散',9:'失控'}

HOME_ASSISTANT_SERVER_NAME = "Home Assistant"


def _visible_ai_text(text: str) -> str:
    """Clean local tool protocol tags from text that is shown/saved as a chat reply."""
    if not text:
        return ""

    transfers: list[str] = []

    def _hold_transfer(match: re.Match) -> str:
        transfers.append(match.group(0))
        return f"__AION_TRANSFER_{len(transfers) - 1}__"

    cleaned = TRANSFER_CMD_PATTERN.sub(_hold_transfer, text)
    cleaned = strip_tool_commands(cleaned)
    for pat in (ALARM_CMD, REMINDER_CMD, MONITOR_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD):
        cleaned = pat.sub("", cleaned)
    cleaned = ORPHAN_HOME_ARGS_PATTERN.sub("", cleaned)
    cleaned = META_TAG_PATTERN.sub("", cleaned).strip()

    for idx, transfer in enumerate(transfers):
        cleaned = cleaned.replace(f"__AION_TRANSFER_{idx}__", transfer)
    return cleaned.strip()


def _extract_mi_band_commands(text: str) -> tuple[str, list[str]]:
    """Extract supported vibration commands before the visible reply is cleaned."""
    commands = [value.lower() for value in BAND_VIBRATE_CMD_PATTERN.findall(text or "")]
    return BAND_VIBRATE_CMD_PATTERN.sub("", text or "").strip(), commands


def _chat_stream_event(model_key: str, full_text: str, chunk: str) -> dict[str, str]:
    provider = (MODELS.get(model_key) or {}).get("provider", "")
    if provider == "antigravity_cli":
        return {"type": "replace", "content": _visible_ai_text(full_text)}
    return {"type": "chunk", "content": chunk}


async def _emit_chat_visible_chunk(
    _q: asyncio.Queue,
    model_key: str,
    visible_text: str,
    visible_chunk: str,
    tts_streamer: TTSStreamer | None = None,
):
    if not visible_chunk:
        return
    await _q.put(_chat_stream_event(model_key, visible_text, visible_chunk))
    if tts_streamer:
        await tts_streamer.feed_async(visible_chunk)


async def _consume_chat_stream(
    source,
    queue,
    *,
    model_key: str,
    tts_streamer: TTSStreamer | None = None,
) -> tuple[StreamSafetyResult, str]:
    visible_text = ""
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()
    room_note_filter = RoomNoteCommandStreamFilter()

    async def on_commit(chunk: str) -> None:
        nonlocal visible_text
        visible_chunk = room_note_filter.feed(lounge_filter.feed(stream_filter.feed(chunk)))
        if visible_chunk:
            visible_text += visible_chunk
            await _emit_chat_visible_chunk(
                queue,
                model_key,
                visible_text,
                visible_chunk,
                tts_streamer,
            )

    idle_timeout = model_chat_idle_timeout(model_key)
    policy = replace(CHAT_STREAM_POLICY, idle_timeout=idle_timeout) if idle_timeout is not None else CHAT_STREAM_POLICY
    result = await consume_safe_stream(source, policy, on_commit)
    visible_tail = room_note_filter.feed(lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()) + room_note_filter.flush()
    if visible_tail:
        visible_text += visible_tail
        await _emit_chat_visible_chunk(
            queue,
            model_key,
            visible_text,
            visible_tail,
            tts_streamer,
        )
    if result.notice:
        notice = f"\n\n[{result.notice}]"
        visible_text += notice
        await queue.put(_chat_stream_event(model_key, visible_text, notice))
    return result, visible_text


async def _consume_safe_chat_stream(
    source,
    queue,
    *,
    model_key: str,
    tts_streamer: TTSStreamer | None = None,
) -> tuple[StreamSafetyResult, str]:
    """Independent safe-live consumer; the legacy consumer above stays intact."""
    visible_text = ""
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()
    room_note_filter = RoomNoteCommandStreamFilter()

    async def on_commit(chunk: str) -> None:
        nonlocal visible_text
        visible_chunk = room_note_filter.feed(lounge_filter.feed(stream_filter.feed(chunk)))
        if visible_chunk:
            visible_text += visible_chunk
            await _emit_chat_visible_chunk(
                queue,
                model_key,
                visible_text,
                visible_chunk,
                tts_streamer,
            )

    result = await consume_safe_live_stream(source, on_commit, idle_timeout=model_chat_idle_timeout(model_key))
    if result.stop_reason is None:
        visible_tail = room_note_filter.feed(lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()) + room_note_filter.flush()
        if visible_tail:
            visible_text += visible_tail
            await _emit_chat_visible_chunk(
                queue,
                model_key,
                visible_text,
                visible_tail,
                tts_streamer,
            )
    return result, visible_text


async def _consume_chat_realtime_stream(
    source_factory,
    queue,
    *,
    model_key: str,
    tts_streamer: TTSStreamer | None = None,
    transport_mode: str | None = None,
) -> tuple[StreamSafetyResult, str, bool, bool]:
    mode = transport_mode or resolve_model_transport_mode(model_key)

    async def safe_consumer(source):
        return await _consume_safe_chat_stream(
            source,
            queue,
            model_key=model_key,
            tts_streamer=tts_streamer,
        )

    async def legacy_consumer(source):
        return await _consume_chat_stream(
            source,
            queue,
            model_key=model_key,
            tts_streamer=tts_streamer,
        )

    async def reset_visible():
        await queue.put({"type": "stream_reset"})

    outcome = await consume_realtime_transport(
        mode=mode,
        source_factory=source_factory,
        safe_consumer=safe_consumer,
        legacy_consumer=legacy_consumer,
        reset_visible=reset_visible,
        tts_streamer=tts_streamer,
    )
    return (
        outcome.result,
        outcome.visible_text,
        outcome.used_fallback,
        outcome.manual_retry_required,
    )


async def _prepare_private_memory_records(text, user_text=""):
    matches = MEMORY_CMD_PATTERN.findall(text)
    records = []
    for match in matches:
        raw = match.strip()
        if not raw:
            continue
        # 显式录入按内容定分类：模型声明的类型优先，否则按内容判定。
        kind, content = resolve_memory_kind(raw, user_text=user_text)
        if not content:
            continue
        records.append((kind, content, await get_embedding(content)))
    return MEMORY_CMD_PATTERN.sub("", text).strip() if matches else text, records


async def _remember_song_turn(user_text, assistant_text, conv_id, user_msg_id, ai_msg_id):
    """播放中的歌（或这轮明确提到的歌）记一条在场笔记，凑够再写入日常记忆。"""
    try:
        from music_presence import record_song_turn
        return await record_song_turn(
            user_text or "",
            assistant_text or "",
            source_conv=conv_id or "",
            user_msg_id=user_msg_id or "",
            ai_msg_id=ai_msg_id or "",
        )
    except Exception as exc:
        print(f"[music_presence] 记下听歌时的对话失败: {type(exc).__name__}: {exc}")
        return []


async def _publish_private_memory_records(records, ai_msg_id, queue):
    for item in records:
        await manager.broadcast({"type": "memory_added", "data": item})
        event = {"type": "memory_record", "msg_id": ai_msg_id, "content": item["content"], "mem_id": item["id"]}
        await queue.put(event)
        await manager.broadcast({"type": "memory_record", "data": event})


async def _save_private_message(conv_id, msg_id, role, content, created_at, attachments=None):
    residents.private_author(role)
    message = dict(id=msg_id, conv_id=conv_id, role=role, content=content,
                   created_at=created_at, attachments=attachments or [])
    next_chat = None
    if role == "assistant":
        message, next_chat = prepare_private_reply(message)
    async with get_db() as db:
        event = await insert_private_message(db, message, touch=role != "system")
        await db.commit()
    await manager.broadcast(event, next_chat=next_chat)


async def _commit_private_reply(conv_id, user_id, reply_id, text, attachments, reasoning, records):
    now = time.time()
    message = dict(id=reply_id, conv_id=conv_id, role="assistant", content=text,
                   created_at=now, attachments=attachments or None, reasoning_content=reasoning)
    message, next_chat = prepare_private_reply(message)
    async with get_db() as db:
        event = await insert_private_message(db, message)
        saved = await _insert_private_memory_records(db, conv_id, user_id, reply_id, now, records)
        await db.commit()
    return event, saved, next_chat


async def _save_stopped_chat_reply(conv_id, msg_id, visible_text, result, queue):
    """Persist the checked prefix without executing its unfinished commands."""
    notice = result.notice or "回复已停止，可重试。"
    content = f"{visible_text.strip()}\n\n[{notice}]".strip()
    now = time.time()
    message = dict(id=msg_id, conv_id=conv_id, role="assistant", content=content,
                   created_at=now, attachments=[])
    message, _ = prepare_private_reply(message)
    async with get_db() as db:
        event = await insert_private_message(db, message)
        await db.commit()
    scope = current_generation()
    if scope and msg_id in scope.partials:
        scope.partials[msg_id]["saved"] = True
    await queue.put({"type": "stream_error", "content": notice, "message": event["data"]})
    await manager.broadcast(event)



async def _save_reply_after_postprocess_error(conv_id, msg_id, text, reasoning=""):
    """后处理某一步出错时，兜底保存已生成的正文，避免整条回复丢失。

    指令（记忆、日程等）可能已部分执行；这里只保证正文落库，不重放任何指令。
    """
    try:
        content = _visible_ai_text(text)
    except Exception:
        content = (text or "").strip()
    if not content:
        return False
    now = time.time()
    message, _ = prepare_private_reply(dict(
        id=msg_id, conv_id=conv_id, role="assistant", content=content,
        created_at=now, attachments=None, reasoning_content=reasoning or "",
    ))
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT 1 FROM messages WHERE id=?", (msg_id,))
        if await cur.fetchone():
            return False
        event = await insert_private_message(db, message)
        await db.commit()
    await manager.broadcast(event)
    try:
        await export_conversation(conv_id)
    except Exception:
        pass
    return True

_AI_ERROR_PREFIXES = (
    "[CodexCLI错误",
    "[Gemini错误",
    "[AntigravityCLI错误",
    "[硅基流动错误",
    "[中转站错误",
    "[错误]",
)


def _is_ai_error_text(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    if stripped.startswith(_AI_ERROR_PREFIXES):
        return True
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except Exception:
            return False
        return isinstance(payload, dict) and bool(payload.get("error"))
    return False


def _conversation_dict(row) -> dict:
    data = dict(row)
    data["model"] = resolve_model_key(data.get("model"))
    data["reasoning_effort"] = window_effort("private", data["id"])
    data["ai302_effort"] = window_effort("private", data["id"], native=True)
    raw_group = data.get("include_group_messages")
    include_group = True if raw_group is None else bool(raw_group)
    data["include_group_messages"] = include_group
    raw_peer_dm = data.get("include_peer_dm")
    data["include_peer_dm"] = include_group if raw_peer_dm is None else bool(raw_peer_dm)
    return data


async def _load_conv_runtime_settings(conv_id: str) -> tuple[str, bool, bool]:
    """读取会话的生效模型、是否合入群聊消息及双人开门聊天开关，兼容缺少新列的旧/测试表。"""
    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        cur = await db.execute("SELECT * FROM conversations WHERE id=?", (conv_id,))
        conv = await cur.fetchone()
    if not conv:
        return resolve_model_key(DEFAULT_MODEL), True, True
    data = dict(conv)
    raw_group = data.get("include_group_messages")
    include_group = True if raw_group is None else bool(raw_group)
    raw_peer_dm = data.get("include_peer_dm")
    include_peer_dm = include_group if raw_peer_dm is None else bool(raw_peer_dm)
    return resolve_model_key(data.get("model") or DEFAULT_MODEL), include_group, include_peer_dm


def _decode_message_attachments(raw: Any) -> list:
    try:
        return json.loads(raw or "[]") if raw else []
    except Exception:
        return []


def _message_dict_from_row(row) -> dict:
    data = dict(row)
    data["attachments"] = _decode_message_attachments(data.get("attachments"))
    return data


def _done_streaming_response() -> StreamingResponse:
    async def generate():
        if False:
            yield ""

    return StreamingResponse(generate(), media_type="text/event-stream")


def _parse_home_args(parts: list[str]) -> dict[str, str]:
    args: dict[str, str] = {}
    for part in parts:
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip().lower()
        value = value.strip()
        if key:
            args[key] = value
    return args


def _decode_mcp_text(contents: Any) -> dict[str, Any]:
    if not isinstance(contents, list):
        return {"ok": False, "message": f"Unexpected MCP response: {contents!r}"}
    for item in contents:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        text = item.get("text", "")
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except Exception:
            return {"ok": True, "message": text}
    return {"ok": False, "message": "MCP response did not contain text JSON."}


async def _call_home_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if not mcp_manager.is_connected(HOME_ASSISTANT_SERVER_NAME):
        await mcp_manager.connect(HOME_ASSISTANT_SERVER_NAME)
    contents = await mcp_manager.call_tool(HOME_ASSISTANT_SERVER_NAME, tool_name, arguments)
    return _decode_mcp_text(contents)


def _state_brief(entity: dict[str, Any]) -> str:
    state = entity.get("state", "unknown")
    attrs = entity.get("attributes") or {}
    bits = [f"状态 {state}"]
    temp = attrs.get("temperature")
    current_temp = attrs.get("current_temperature")
    unit = attrs.get("unit_of_measurement") or attrs.get("temperature_unit") or ""
    if current_temp is not None:
        bits.append(f"当前 {current_temp}{unit}")
    if temp is not None:
        bits.append(f"目标 {temp}{unit}")
    return "，".join(bits)


def _home_summary(action: str, alias: str, data: dict[str, Any]) -> str:
    if not data.get("ok"):
        return f"（智能家居：{alias} 操作失败：{data.get('message', '未知错误')}）"

    group_aliases = data.get("group_aliases") if isinstance(data.get("group_aliases"), list) else None
    entity = data.get("entity") if isinstance(data.get("entity"), dict) else None
    if action in {"state", "status", "read", "查看", "查询"} and group_aliases:
        return f"（智能家居：已读取 {alias}，共 {len(group_aliases)} 项。）"
    if action in {"state", "status", "read", "查看", "查询"} and entity:
        return f"（智能家居：{alias} 当前{_state_brief(entity)}。）"
    if action in {"on", "turn_on", "open", "打开", "开启"}:
        return f"（智能家居：已打开 {alias}。）"
    if action in {"off", "turn_off", "close", "关闭", "关掉"}:
        return f"（智能家居：已关闭 {alias}。）"
    if action in {"climate", "temperature", "temp", "set", "空调", "温度"}:
        if entity:
            return f"（智能家居：已调整 {alias}，现在{_state_brief(entity)}。）"
        return f"（智能家居：已调整 {alias}。）"
    return f"（智能家居：已处理 {alias}。）"


async def _process_home_commands(text: str) -> str:
    matches = HOME_CMD_PATTERN.findall(text)
    if not matches:
        return text

    cleaned = HOME_CMD_PATTERN.sub("", text).strip()
    summaries: list[str] = []

    for raw in matches:
        parts = [part.strip() for part in raw.split("|") if part.strip()]
        if len(parts) < 2:
            summaries.append("（智能家居：指令格式不完整，需要像 [HOME:on|客厅灯] 这样写。）")
            continue

        action = parts[0].lower()
        alias = parts[1]
        args = _parse_home_args(parts[2:])

        try:
            if action in {"state", "status", "read", "查看", "查询"}:
                data = await _call_home_tool("get_alias_state", {"alias": alias})
            elif action in {"on", "turn_on", "open", "打开", "开启"}:
                data = await _call_home_tool("turn_on_alias", {"alias": alias})
            elif action in {"off", "turn_off", "close", "关闭", "关掉"}:
                data = await _call_home_tool("turn_off_alias", {"alias": alias})
            elif action in {"climate", "temperature", "temp", "set", "空调", "温度"}:
                data = await _call_home_tool(
                    "set_climate_alias",
                    {
                        "alias": alias,
                        "hvac_mode": args.get("mode", args.get("hvac_mode", "")),
                        "temperature": args.get("temperature", args.get("temp", "")),
                        "fan_mode": args.get("fan_mode", args.get("fan", "")),
                        "swing_mode": args.get("swing_mode", args.get("swing", "")),
                    },
                )
            else:
                data = {
                    "ok": False,
                    "message": f"不支持的智能家居动作：{parts[0]}",
                }
        except Exception as exc:
            data = {"ok": False, "message": str(exc)}

        summaries.append(_home_summary(action, alias, data))

    if summaries:
        cleaned = (cleaned + "\n\n" if cleaned else "") + "\n".join(summaries)
    return cleaned.strip()


async def _process_wish_commands(text: str, *, author: str, source_type: str, source_ref: str = "") -> str:
    matches = WISH_CMD_PATTERN.findall(text)
    if not matches:
        return text
    cleaned = WISH_CMD_PATTERN.sub("", text).strip()
    try:
        from wish_pool import create_wish
    except Exception as exc:
        print(f"[WISH_CMD] load failed: {exc}")
        return cleaned
    for raw_content in matches:
        content = raw_content.strip()
        if not content:
            continue
        try:
            await create_wish(
                author=author,
                content=content,
                visibility="shared",
                origin="chat_command",
                source_type=source_type,
                source_ref=source_ref,
            )
            print(f"[WISH_CMD] {author} wished: {content[:80]}")
        except Exception as exc:
            print(f"[WISH_CMD] create failed: {exc}")
    return cleaned


def _is_pet_available() -> bool:
    return bool(SETTINGS.get("pet_enabled", False) and manager.has_active_pet())

def _dedupe_attachments(items: list) -> list:
    seen = set()
    out = []
    for item in items:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True) if isinstance(item, dict) else str(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


async def _with_link_previews(content: str, attachments: list | None) -> list:
    att_list = _dedupe_attachments(list(attachments or []))
    previews = await build_link_preview_attachments(content, att_list)
    return _dedupe_attachments(att_list + previews)

def _clean_image_ref(ref: str) -> str:
    ref = (ref or "").strip().strip("<>").strip()
    if (ref.startswith('"') and ref.endswith('"')) or (ref.startswith("'") and ref.endswith("'")):
        ref = ref[1:-1].strip()
    if " " in ref and not ref.lower().startswith(("http://", "https://", "file://")):
        first, rest = ref.split(" ", 1)
        if rest.lstrip().startswith(('"', "'")):
            ref = first
    return ref

def _path_url_for_local_image(ref: str) -> str | None:
    raw = _clean_image_ref(ref).replace("\\", "/")
    lower = raw.lower()
    if lower.startswith(("http://", "https://")):
        path = urlparse(raw).path
        return raw if Path(path).suffix.lower() in _IMAGE_EXTS else None
    if raw.startswith("/uploads/") or raw.startswith("/cr-uploads/") or raw.startswith("/public/"):
        return raw
    if lower.startswith("file://"):
        parsed = urlparse(raw)
        local = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", local):
            local = local[1:]
        src = Path(local)
    else:
        src = Path(raw)
    if not src.exists() or src.suffix.lower() not in _IMAGE_EXTS:
        return None
    try:
        resolved = src.resolve()
    except Exception:
        resolved = src
    try:
        rel = resolved.relative_to(ALBUM_IMAGES_DIR.resolve())
        return "/uploads/album/" + rel.as_posix()
    except Exception:
        pass
    try:
        rel = resolved.relative_to(UPLOADS_DIR.resolve())
        return "/uploads/" + rel.as_posix()
    except Exception:
        pass
    try:
        rel = resolved.relative_to(CODEX_UPLOADS_DIR.resolve())
        return "/cr-uploads/" + rel.as_posix()
    except Exception:
        pass
    try:
        rel = resolved.relative_to(PUBLIC_DIR.resolve())
        return "/public/" + rel.as_posix()
    except Exception:
        pass
    dest_name = f"inline_{int(time.time()*1000)}_{src.name}"
    dest = UPLOADS_DIR / dest_name
    counter = 1
    while dest.exists():
        dest = UPLOADS_DIR / f"inline_{int(time.time()*1000)}_{counter}_{src.name}"
        counter += 1
    shutil.copy2(resolved, dest)
    return f"/uploads/{dest.name}"

def _extract_reply_image_attachments(text: str) -> tuple[str, list]:
    """Turn SVG blocks (static illustrations + interactive web cards) and image refs in AI text into message attachments."""
    from capabilities import is_capability_enabled
    from chat_svg_attachments import archive_chat_svgs_to_album, extract_svg_media

    text, svg_attachments, web_cards = extract_svg_media(
        text or "",
        allow_interactive=is_capability_enabled("web_cards"),
    )
    if svg_attachments or web_cards:
        archive_chat_svgs_to_album(svg_attachments, web_cards, actor=residents.private_author("assistant"))
    attachments = list(svg_attachments) + list(web_cards)
    ref_cache = {}

    def collect(ref: str):
        key = _clean_image_ref(ref).replace("\\", "/")
        if key in ref_cache:
            url = ref_cache[key]
        else:
            url = _path_url_for_local_image(ref)
            ref_cache[key] = url
        if url:
            attachments.append(url)

    def strip_md_image(match):
        collect(match.group(1))
        return ""

    def strip_md_link(match):
        ref = match.group(1)
        before = len(attachments)
        collect(ref)
        return "" if len(attachments) > before else match.group(0)

    cleaned = _MD_IMAGE_PATTERN.sub(strip_md_image, text or "")
    cleaned = _MD_LINK_PATTERN.sub(strip_md_link, cleaned)
    for match in _BARE_HTTP_IMAGE_PATTERN.finditer(cleaned):
        collect(match.group(0))
    for match in _BARE_LOCAL_IMAGE_PATTERN.finditer(cleaned):
        collect(match.group(0))
    cleaned = _BARE_HTTP_IMAGE_PATTERN.sub("", cleaned)
    cleaned = _BARE_LOCAL_IMAGE_PATTERN.sub("", cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
    return cleaned, _dedupe_attachments(attachments)


def _extract_song_gen_prompt(text: str) -> tuple[str, str | None]:
    match = SONG_CMD_PATTERN.search(text or "")
    cleaned = SONG_CMD_PATTERN.sub("", text or "").strip()
    if not match or not SETTINGS.get("song_gen_enabled", False):
        return cleaned, None
    prompt = match.group(1).strip()
    return cleaned, prompt or None

async def _toy_sys_msg(conv_id: str, commands: list):
    """为玩具指令插入系统消息"""
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    for cmd in commands:
        if cmd == 'STOP':
            text = f"❤️ {ai_name} 停止了玩具"
        else:
            n = int(cmd)
            name = TOY_PRESET_NAMES.get(n, f'档位{n}')
            text = f"❤️ {ai_name} · 心动{n} · {name}"
        now = time.time()
        msg_id = f"msg_{int(now*1000)}_toy"
        await _save_private_message(conv_id, msg_id, "system", text, now)

async def _video_call_incoming_sys_msg(conv_id: str):
    """AI 发起视频通话时插入系统消息"""
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    text = f"📹 {ai_name}打来了视频电话"
    now = time.time()
    msg_id = f"msg_{int(now*1000)}_vc_in"
    await _save_private_message(conv_id, msg_id, "system", text, now)

async def _video_call_outgoing_sys_msg(conv_id: str):
    """用户主动发起视频通话时插入系统消息"""
    text = "📹 你拨打了视频电话"
    now = time.time()
    msg_id = f"msg_{int(now*1000)}_vc_out"
    await _save_private_message(conv_id, msg_id, "system", text, now)

async def _video_call_sys_msg(conv_id: str, duration: int):
    """为视频通话插入系统消息，显示通话时长"""
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    mins = duration // 60
    secs = duration % 60
    dur_str = f"{mins:02d}:{secs:02d}"
    text = f"📹【{ai_name}视频通话 {dur_str}】"
    now = time.time()
    msg_id = f"msg_{int(now*1000)}_vc"
    await _save_private_message(conv_id, msg_id, "system", text, now)

async def _music_sys_msg(conv_id: str, music_cards: list):
    """为点歌操作插入系统消息，使后续上下文能看到点歌信息"""
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    parts = [f"《{s['name']}》- {s['artist']}" for s in music_cards]
    text = f"🎵 {ai_name}点了一首{' / '.join(parts)}"
    now = time.time()
    msg_id = f"msg_{int(now*1000)}_music"
    async with get_db() as db:
        event = await insert_private_message(db, dict(
            id=msg_id, conv_id=conv_id, role="system", content=text, created_at=now,
        ), touch=False)
        await db.commit()
    for song in music_cards:
        try:
            await record_music_request(
                song,
                requester_identity="aion",
                requester_name=ai_name,
                source_type="private",
                source_id=conv_id,
                source_message_id=msg_id,
            )
        except Exception as exc:
            print(f"[music_station] 私聊点歌记录失败: {exc}")
    await manager.broadcast(event)

async def _wechat_sys_msg(conv_id: str, text: str, after_msg_id: str = None):
    """插入微信跨通道系统消息，保留给后续上下文。"""
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_wechat"
    order_atts = [{"type": "system_notice_order", "after_msg_id": after_msg_id}] if after_msg_id else []
    await _save_private_message(conv_id, msg_id, "system", text, now, order_atts)


async def _hug_pillow_sys_msg(conv_id: str, text: str, after_msg_id: str = None):
    """Insert a hug-pillow action notice that remains visible to later models."""
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_hug"
    order_atts = [{"type": "system_model_context"}]
    if after_msg_id:
        order_atts.append({"type": "system_notice_order", "after_msg_id": after_msg_id})
    await _save_private_message(conv_id, msg_id, "system", text, now, order_atts)


async def _process_private_wechat_commands(full_text: str, conv_id: str, ai_msg_id: str) -> str:
    async def _save_system(system_text: str):
        await _wechat_sys_msg(conv_id, system_text, after_msg_id=ai_msg_id)

    cleaned, _ = await process_wechat_outbound_commands(
        full_text,
        source_type="aion_private",
        source_id=conv_id,
        sender="aion",
        source_msg_id=ai_msg_id,
        save_system_message=_save_system,
        send_wechat_message=dispatch_wechat_message,
        record_route=record_wechat_route,
    )
    return cleaned


async def _start_private_lounge_visit(
    actor_id: str,
    friend_id: str,
    topic: str,
    *,
    conv_id: str,
    ai_msg_id: str,
) -> str:
    """Validate an explicit command, then publish its background homecoming report."""
    from lounge_visit import LoungeVisitCoordinator
    from lounge_visit_reporting import publish_outbound_report
    from lounge_visit_status import (
        create_private_status,
        settle_status,
    )
    from routes.lounge_friends import (
        compose_lounge_message,
        configured_actors,
        friend_store,
        lounge_repository_provider,
    )

    try:
        friend = friend_store.get_owned(actor_id, friend_id)
    except KeyError:
        return ""
    if not is_chat_visit_friend_allowed(friend) or not topic:
        return ""

    def actor_name(known_actor_id: str) -> str:
        return next(
            (
                actor["display_name"]
                for actor in configured_actors()
                if actor["id"] == known_actor_id
            ),
            "",
        )

    status_handle = None
    try:
        async with get_db() as db:
            status_handle, event = await create_private_status(
                db,
                conv_id,
                actor_name(actor_id),
                friend.display_name,
                ai_msg_id,
            )
        await manager.broadcast(event)
    except Exception:
        status_handle = None

    async def run() -> None:
        report_message = None
        try:
            async with lounge_repository_provider() as repository:
                result = await LoungeVisitCoordinator(
                    friend_store,
                    repository,
                    mcp_manager,
                    actor_name_resolver=actor_name,
                ).run_visit(actor_id, friend_id, "chat", topic, compose_lounge_message)
                report_message = await publish_outbound_report(
                    actor_id,
                    friend.display_name,
                    result,
                    repository,
                    status_id=status_handle.status_id if status_handle else "",
                )
        except Exception:
            report_message = None
        if status_handle is None:
            return
        try:
            async with get_db() as db:
                event = await settle_status(db, status_handle, bool(report_message))
            if event:
                await manager.broadcast(event)
        except Exception:
            pass

    spawn_generation_task(run())
    return friend.id

# ── Pydantic 模型 ─────────────────────────────────
class ConvCreate(BaseModel):
    title: str = "新对话"
    model: str = DEFAULT_MODEL
    include_group_messages: bool = True
    include_peer_dm: bool = True

class ConvUpdate(BaseModel):
    title: Optional[str] = None
    model: Optional[str] = None
    include_group_messages: Optional[bool] = None
    include_peer_dm: Optional[bool] = None


class IntimacyToggle(BaseModel):
    enabled: bool

class MsgCreate(BaseModel):
    content: str
    rps_event_id: str = ""
    rps_round_id: str = ""
    context_limit: int = 30
    attachments: List[Any] = []
    whisper_mode: bool = False
    fast_mode: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    tts_enabled: bool = False
    tts_voice: str = ""
    client_id: str = ""
    theater_session_id: str = ""
    voice_call: bool = False
    voice_prosody: Optional[dict] = None

class MsgUpdate(BaseModel):
    content: str

class MessageFeedbackUpdate(BaseModel):
    rating: str
    reason: str

class MsgEditResend(BaseModel):
    content: str
    context_limit: int = 30
    whisper_mode: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    tts_enabled: bool = False
    tts_voice: str = ""
    client_id: str = ""

# ── 对话 CRUD ─────────────────────────────────────
@router.get("/api/conversations/{conv_id}/intimacy")
async def get_private_intimacy(conv_id: str):
    return get_intimacy_state("private", conv_id)


@router.get("/api/conversations/{conv_id}/intimacy/preview")
async def get_private_intimacy_preview(conv_id: str):
    return get_intimacy_preview("private", conv_id)


@router.put("/api/conversations/{conv_id}/intimacy")
async def update_private_intimacy(conv_id: str, body: IntimacyToggle):
    return set_intimacy_enabled("private", conv_id, body.enabled)


@router.post("/api/conversations/{conv_id}/intimacy/start")
async def start_private_intimacy(conv_id: str):
    try:
        return start_intimacy_session("private", conv_id, "private")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/api/conversations")
async def list_conversations():
    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        cur = await db.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.conv_id = c.id AND m.role IN ('user','assistant')) AS message_count "
            "FROM conversations c ORDER BY c.updated_at DESC"
        )
        rows = await cur.fetchall()
        return [_conversation_dict(r) for r in rows]

@router.post("/api/conversations")
async def create_conversation(body: ConvCreate):
    now = time.time()
    conv_id = f"conv_{int(now*1000)}"
    model = resolve_model_key(body.model)
    include_group_messages = bool(body.include_group_messages)
    include_peer_dm = bool(body.include_peer_dm)
    async with get_db() as db:
        await db.execute(
            "INSERT INTO conversations (id, title, model, include_group_messages, include_peer_dm, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (conv_id, body.title, model, int(include_group_messages), int(include_peer_dm), now, now)
        )
        try:
            import window_toc
            await window_toc.ensure_scope_initialized(db, "private", conv_id, msgs=[])
        except Exception:
            pass
        await db.commit()
    conv = {
        "id": conv_id,
        "reasoning_effort": window_effort("private", conv_id),
        "title": body.title,
        "model": model,
        "include_group_messages": include_group_messages,
        "include_peer_dm": include_peer_dm,
        "created_at": now,
        "updated_at": now,
    }
    await manager.broadcast({"type": "conv_created", "data": conv})
    await export_conversation(conv_id)
    return conv

@router.put("/api/conversations/{conv_id}")
async def update_conversation(conv_id: str, body: ConvUpdate):
    model = resolve_model_key(body.model) if body.model is not None else None
    now = time.time()
    sets, values = [], []
    if body.title is not None:
        sets.append("title=?")
        values.append(body.title)
    if model is not None:
        sets.append("model=?")
        values.append(model)
    if body.include_group_messages is not None:
        sets.append("include_group_messages=?")
        values.append(int(bool(body.include_group_messages)))
    if body.include_peer_dm is not None:
        sets.append("include_peer_dm=?")
        values.append(int(bool(body.include_peer_dm)))
    if sets:
        sets.append("updated_at=?")
        values.extend([now, conv_id])
        async with get_db() as db:
            await db.execute(f"UPDATE conversations SET {', '.join(sets)} WHERE id=?", values)
            await db.commit()
    payload = body.dict(exclude_none=True)
    if model is not None:
        payload["model"] = model
    if body.include_group_messages is not None:
        payload["include_group_messages"] = bool(body.include_group_messages)
    if body.include_peer_dm is not None:
        payload["include_peer_dm"] = bool(body.include_peer_dm)
    if body.include_group_messages is not None or body.include_peer_dm is not None or model is not None:
        native_working_memory.clear("private", conv_id)
    await manager.broadcast({"type": "conv_updated", "data": {"id": conv_id, **payload}})
    await export_conversation(conv_id)
    return {"ok": True}


@router.get("/api/luckin/order/{order_id}")
async def get_luckin_order_detail(order_id: str):
    try:
        return await query_luckin_order_detail(order_id)
    except LuckinOrderError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: str):
    from routes.files import delete_exported_file
    deleted_mem_ids = []
    source_tags = set()
    async with get_db() as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("BEGIN IMMEDIATE")
        # 1. 收集属于此对话的消息 ID
        cur = await db.execute("SELECT id FROM messages WHERE conv_id=?", (conv_id,))
        msg_ids = [row[0] for row in await cur.fetchall()]
        source_tags = {f"private:{mid}" for mid in msg_ids}
        msg_id_set = set(msg_ids)

        # 2. 查找并删除由此对话生成的记忆（按 source_conv 匹配，或者其消息来源全属于本对话）
        cur = await db.execute("SELECT id FROM memories WHERE source_conv=?", (conv_id,))
        deleted_mem_ids = [row[0] for row in await cur.fetchall()]

        if msg_id_set:
            cur = await db.execute("SELECT id, source_msg_id FROM memories WHERE source_msg_id IS NOT NULL AND source_msg_id != ''")
            for r in await cur.fetchall():
                mem_id, raw_source = r[0], r[1]
                if mem_id in deleted_mem_ids:
                    continue
                try:
                    parsed = json.loads(raw_source)
                    if isinstance(parsed, list):
                        normalized = [item.split(":", 1)[1] if ":" in item else item for item in parsed if isinstance(item, str)]
                        if normalized and all(mid in msg_id_set for mid in normalized):
                            deleted_mem_ids.append(mem_id)
                    elif isinstance(parsed, str):
                        mid = parsed.split(":", 1)[1] if ":" in parsed else parsed
                        if mid in msg_id_set:
                            deleted_mem_ids.append(mem_id)
                except Exception:
                    if raw_source in msg_id_set:
                        deleted_mem_ids.append(mem_id)

        if deleted_mem_ids:
            for chunk_start in range(0, len(deleted_mem_ids), 100):
                chunk = deleted_mem_ids[chunk_start:chunk_start + 100]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(f"DELETE FROM memories WHERE id IN ({placeholders})", tuple(chunk))

        # 3. 清理 post_sentinel_jobs、朋友圈、心语
        await db.execute("DELETE FROM post_sentinel_jobs WHERE parent_id=?", (conv_id,))
        if msg_ids:
            for chunk_start in range(0, len(msg_ids), 100):
                chunk = msg_ids[chunk_start:chunk_start + 100]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(f"DELETE FROM post_sentinel_jobs WHERE message_id IN ({placeholders})", tuple(chunk))
        await db.execute("DELETE FROM moments WHERE source_conv=?", (conv_id,))
        await db.execute("DELETE FROM heart_whispers WHERE conv_id=?", (conv_id,))

        # 4. 删除会话自身（外键级联删除 messages）及同窗目录
        await db.execute("DELETE FROM conversations WHERE id=?", (conv_id,))
        import window_toc
        await window_toc.delete_scope_in_tx(db, "private", conv_id)
        await db.commit()

    native_working_memory.clear("private", conv_id)
    window_toc.cancel_scope_runtime("private", conv_id)

    # 5. 广播被删除的记忆事件
    for mid in deleted_mem_ids:
        await manager.broadcast({"type": "memory_deleted", "data": {"id": mid}})

    # 6. 清理后置哨兵动态画像中来源于这些消息的条目
    try:
        import post_sentinel
        await post_sentinel.prune_sources(source_tags, parent_id=conv_id)
    except Exception:
        pass

    await manager.broadcast({"type": "conv_deleted", "data": {"id": conv_id}})
    delete_exported_file(conv_id)
    return {"ok": True}

# ── 消息 CRUD ─────────────────────────────────────
def _uses_archive_message_order(conv_id: str) -> bool:
    """部分原档的时间会倒序，保留时间戳，同时按导入的原始顺序展示。"""
    return conv_id.startswith("conv_lan_ordered_raw_")


@router.get("/api/conversations/{conv_id}/messages")
async def list_messages(
    conv_id: str,
    limit: int = Query(50, ge=1, le=500),
    before: Optional[float] = Query(None),
    before_id: Optional[str] = Query(None),
    after: Optional[float] = Query(None),
    after_id: Optional[str] = Query(None),
):
    """获取消息。支持向上（before/before_id）与向下（after/after_id）游标分页。"""
    from message_paging import fetch_message_page

    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        rows = await fetch_message_page(
            db,
            table="messages",
            scope_col="conv_id",
            scope_id=conv_id,
            limit=limit,
            before=before,
            before_id=before_id,
            after=after,
            after_id=after_id,
            archive_order=_uses_archive_message_order(conv_id),
        )
        result = []
        for r in rows:
            d = dict(r)
            d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
            d["starred"] = d.get("starred") or 0
            result.append(d)
        return result

@router.delete("/api/messages/{msg_id}")
async def delete_message(msg_id: str):
    conv_id = None
    deleted_mem_ids = []
    toc_changed = False
    import window_toc
    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM messages WHERE id=?", (msg_id,))
        msg = await cur.fetchone()
        if not msg:
            await db.rollback()
        else:
            conv_id = msg["conv_id"]
            # 查找并处理挂载在该消息上的记忆
            cur = await db.execute("SELECT id, source_msg_id FROM memories WHERE source_msg_id IS NOT NULL AND source_msg_id != ''")
            for r in await cur.fetchall():
                mem_id, raw_source = r["id"], r["source_msg_id"]
                try:
                    parsed = json.loads(raw_source)
                    if isinstance(parsed, list):
                        if msg_id in parsed or f"private:{msg_id}" in parsed:
                            remaining = [item for item in parsed if item != msg_id and item != f"private:{msg_id}"]
                            if not remaining:
                                deleted_mem_ids.append(mem_id)
                            else:
                                await db.execute("UPDATE memories SET source_msg_id=? WHERE id=?", (json.dumps(remaining, ensure_ascii=False), mem_id))
                    elif isinstance(parsed, str):
                        if parsed == msg_id or parsed == f"private:{msg_id}":
                            deleted_mem_ids.append(mem_id)
                except Exception:
                    if raw_source == msg_id or raw_source == f"private:{msg_id}":
                        deleted_mem_ids.append(mem_id)

            if deleted_mem_ids:
                placeholders = ",".join("?" for _ in deleted_mem_ids)
                await db.execute(f"DELETE FROM memories WHERE id IN ({placeholders})", tuple(deleted_mem_ids))

            await db.execute("DELETE FROM post_sentinel_jobs WHERE message_id=?", (msg_id,))
            await db.execute("DELETE FROM moments WHERE source_msg_id=?", (msg_id,))
            await db.execute("DELETE FROM heart_whispers WHERE msg_id=?", (msg_id,))
            event = await delete_private_message(db, conv_id, msg_id)
            toc_changed = await window_toc.apply_messages_changed_in_tx(
                db, "private", conv_id, deleted_msg_ids=[msg_id]
            )
            await db.commit()
    if conv_id:
        native_working_memory.clear("private", conv_id)
        await manager.broadcast(event)
        for mid in deleted_mem_ids:
            await manager.broadcast({"type": "memory_deleted", "data": {"id": mid}})
        try:
            import post_sentinel
            await post_sentinel.prune_sources({f"private:{msg_id}"})
        except Exception:
            pass
        if toc_changed:
            await window_toc.notify_toc_updated("private", conv_id)
        await export_conversation(conv_id)
    return {"ok": True}

@router.put("/api/messages/{msg_id}")
async def update_message(msg_id: str, body: MsgUpdate):
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="内容不能为空")
    import window_toc
    toc_changed = False
    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM messages WHERE id=?", (msg_id,))
        msg = await cur.fetchone()
        if not msg:
            await db.rollback()
            raise HTTPException(status_code=404, detail="消息不存在")
        if msg["role"] not in ("user", "assistant"):
            await db.rollback()
            raise HTTPException(status_code=400, detail="只能编辑聊天消息")
        event = await update_private_message(db, msg_id, content=body.content)
        d = event["data"]
        toc_changed = await window_toc.apply_messages_changed_in_tx(
            db, "private", d["conv_id"], edited_msg_ids=[msg_id]
        )
        await db.commit()
    native_working_memory.clear("private", d["conv_id"])
    await manager.broadcast(event)
    if toc_changed:
        await window_toc.notify_toc_updated("private", d["conv_id"])
    await export_conversation(d["conv_id"])
    return {"ok": True, "message": d}

# ── 星标消息 ─────────────────────────────────────
@router.patch("/api/messages/{msg_id}/star")
async def toggle_star_message(msg_id: str):
    """切换消息星标状态"""
    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT starred FROM messages WHERE id=?", (msg_id,))
        row = await cur.fetchone()
        if not row:
            return {"error": "message not found"}
        new_val = 0 if row["starred"] else 1
        event = await update_private_message(db, msg_id, starred=new_val)
        await db.commit()
    await manager.broadcast(event)
    return {"ok": True, "starred": new_val}

@router.patch("/api/messages/{msg_id}/feedback")
async def update_message_feedback(msg_id: str, body: MessageFeedbackUpdate):
    rating = (body.rating or "").strip().lower()
    reason = (body.reason or "").strip()
    if rating not in ("like", "dislike"):
        raise HTTPException(status_code=400, detail="rating must be like or dislike")
    if not reason:
        raise HTTPException(status_code=400, detail="reason is required")
    now = time.time()
    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM messages WHERE id=?", (msg_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="message not found")
        if row["role"] != "assistant":
            raise HTTPException(status_code=400, detail="only assistant messages can be rated")
        created_at = row["ai_feedback_created_at"] or now
        event = await update_private_message(
            db, msg_id, ai_feedback_rating=rating, ai_feedback_reason=reason,
            ai_feedback_created_at=created_at, ai_feedback_updated_at=now,
        )
        d = event["data"]
        await db.commit()
    await manager.broadcast(event)
    return {"ok": True, "message": d}

@router.get("/api/starred-messages")
async def list_starred_messages():
    """获取所有星标消息，按时间倒序，附带对话标题"""
    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        cur = await db.execute(
            "SELECT m.*, c.title AS conv_title FROM messages m "
            "LEFT JOIN conversations c ON m.conv_id = c.id "
            "WHERE m.starred = 1 ORDER BY m.created_at DESC"
        )
        rows = await cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            try: d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
            except: d["attachments"] = []
            result.append(d)
        return result

@router.get("/api/conversations/{conv_id}/messages-around/{msg_id}")
async def messages_around(conv_id: str, msg_id: str, limit: int = Query(25, ge=1, le=100)):
    """获取指定消息前后各 limit 条消息，用于跳转定位"""
    from message_paging import fetch_messages_around

    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        rows, found, _, _ = await fetch_messages_around(
            db,
            table="messages",
            scope_col="conv_id",
            scope_id=conv_id,
            msg_id=msg_id,
            before_count=limit - 1,
            after_count=limit,
            archive_order=_uses_archive_message_order(conv_id),
        )
        if not found:
            return []
        result = []
        for r in rows:
            d = dict(r)
            try: d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
            except: d["attachments"] = []
            result.append(d)
        return result

async def _save_cancelled_reply(scope):
    return await save_cancelled_replies(scope, _visible_ai_text)


# ── 中止 AI 生成 ─────────────────────────────────
@router.get("/api/conversations/{conv_id}/generation-status")
async def get_generation_status(conv_id: str, generation_id: str = Query(..., max_length=128)):
    return generation_status("private", conv_id, generation_id)


@router.post("/api/conversations/{conv_id}/abort")
async def abort_generation(conv_id: str, generation_id: str | None = Query(None, max_length=128)):
    # Older callers have no generation id; keep their event-based stop usable.
    if not generation_id:
        evt = active_generations.get(conv_id)
        if evt:
            evt.set()
    return await cancel_generation("private", conv_id, generation_id)

# ── 编辑重新发送（更新消息 + 删后续 + AI 重新回复） ──
@router.post("/api/messages/{msg_id}/edit-resend")
@cancellable("private", _save_cancelled_reply)
async def edit_resend_message(msg_id: str, body: MsgEditResend):
    """编辑用户消息后重新发送：更新内容 → 删除后续消息 → AI 重新回复"""
    if body.client_id:
        manager.set_last_sender(body.client_id)
    # Aion 侧：用户在 Aion 私聊发消息

    # 1. 查出原消息信息
    import window_toc
    toc_changed = False
    async with get_db() as db:
        db.row_factory = __import__('aiosqlite').Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM messages WHERE id=?", (msg_id,))
        orig = await cur.fetchone()
        if not orig:
            await db.rollback()
            return {"error": "message not found"}
        conv_id = orig["conv_id"]
        msg_created_at = orig["created_at"]
        resent_at = time.time()

        # 2. 先按原发送时间删除后续消息
        cur2 = await db.execute(
            "SELECT id FROM messages WHERE conv_id=? AND created_at>?",
            (conv_id, msg_created_at)
        )
        later_msgs = await cur2.fetchall()
        events = [await update_private_message(db, msg_id, content=body.content, created_at=resent_at)]
        for row in later_msgs:
            events.append(await delete_private_message(db, conv_id, row["id"]))
        await db.execute(
            "UPDATE conversations SET updated_at=? WHERE id=?",
            (resent_at, conv_id),
        )
        toc_changed = await window_toc.apply_messages_changed_in_tx(
            db,
            "private",
            conv_id,
            deleted_msg_ids=[lm["id"] for lm in later_msgs],
            edited_msg_ids=[msg_id],
            moved_msg_ids=[msg_id],
        )
        await db.commit()
    await record_aion_private_active()
    for event in events:
        await manager.broadcast(event)
    if toc_changed:
        await window_toc.notify_toc_updated("private", conv_id)

    # 编辑重发也是主人在发消息：与发送一样推迟哨兵巡逻
    cam.reset_patrol_timer()

    # 4. 重新构建上下文并调用 AI（复用 send_message 的逻辑）
    model_key, include_group, include_peer_dm = await _load_conv_runtime_settings(conv_id)

    # ── 合并私聊 + 群聊消息为统一时间线 ──
    merged = await fetch_merged_timeline(
        "aion", body.context_limit, conv_id=conv_id, include_group=include_group, include_peer_dm=include_peer_dm
    )
    history = render_merged_timeline(merged, "aion", include_note=False)

    # 图片保留最近两轮用户上下文 + 语音消息处理
    _process_voice_attachments_in_history(history)

    actual_recent = [m for m in history if m["role"] in ("user", "assistant")][-3:]

    wb = load_worldbook()
    ai_name = wb.get("ai_name") or "AI"
    user_name = wb.get("user_name") or "用户"
    prefix = build_persona_prefix(
        wb,
        persona_title=f"[系统设定 - {ai_name}人设]",
        user_title=f"[系统设定 - {user_name}信息]",
        codex_instructions=load_codex_custom_instructions(),
    )
    if prefix:
        history = prefix + history

    cap_idx = len(prefix) if prefix else 0

    context_messages = await _build_private_context_messages(
        user_name=user_name,
        ai_name=ai_name,
        model_key=model_key,
        whisper_mode=body.whisper_mode,
        conv_id=conv_id,
        query_text=body.content,
        merged_timeline=merged,
    )
    history[cap_idx:cap_idx] = context_messages
    inject_offset = len(context_messages)

    # 时间线读法说明：紧挨着它描述的对话记录，不要隔着状态和资料两整块。
    transcript_note = render_transcript_note()
    if transcript_note is not None:
        history.insert(cap_idx + inject_offset, transcript_note)
        inject_offset += 1

    # RAG 记忆召回
    recall_keywords_str = ""
    recalled = []
    detail_text = ""
    topic = ""
    is_search_needed = False
    recall_query = ""
    debug_top6 = []
    debug_top6_data = []
    debug_recalled = []
    recall_trace = None

    digest_result = await instant_digest(actual_recent)
    recall_keywords = digest_result.get("keywords", [])
    recall_keywords_str = "、".join(recall_keywords) if recall_keywords else ""
    topic = digest_result.get("topic", "")
    is_search_needed = digest_result.get("is_search_needed", False)

    recall_query = _build_recall_query(
        topic,
        recall_keywords,
        query_text=body.content,
        recent_messages=actual_recent,
        status=digest_result.get("status", ""),
    )

    surfacing_topic = "" if recall_query else topic
    recall_trace = RecallTrace("main") if recall_query else None
    async def _do_surfacing():
        return await build_surfacing_memories(surfacing_topic, recall_keywords, worldbook_persona=wb.get("ai_persona"))
    async def _do_recall():
        if recall_query:
            return await recall_memories(recall_query, query_keywords=recall_keywords, top_k=10, worldbook_persona=wb.get("ai_persona"), recall_trace=recall_trace)
        return [], []

    (surfaced, surfaced_ids), (matched_mems, debug_top6) = await asyncio.gather(
        _do_surfacing(), _do_recall()
    )

    if recall_query:
        recalled = select_recalled_memories(
            matched_mems, None, surfaced=surfaced, surfaced_ids=surfaced_ids, recall_trace=recall_trace,
        )
        if (is_search_needed or digest_result.get("require_detail")) and recalled:
                            # 原文只挂最相关的那一条，避免把无关召回的长回复一起塞进 prompt。
                            # 取「第一条有来源的」而非固定 recalled[0]——最相关的可能是无来源的旧记忆。
                            top_source = next((r for r in recalled if r.get("source_start_ts")), None)
                            detail_text = await fetch_source_details([top_source], recall_keywords) if top_source else ""

    bg_insert_idx = cap_idx + inject_offset
    toc_meta: dict = {}
    bg_count = await _inject_private_background_and_toc(
        history,
        bg_insert_idx,
        conv_id=conv_id,
        merged=merged,
        surfaced=surfaced,
        recalled=recalled,
        toc_meta=toc_meta,
    )
    inject_offset += bg_count

    debug_recalled = [{"content": m["content"], "type": m["type"], "score": m["score"],
                       "vec_sim": m.get("vec_sim"), "kw_score": m.get("kw_score"),
                       "importance": m.get("importance")} for m in recalled] if recalled else []
    debug_top6_data = [{"content": m["content"], "score": m["score"],
                        "vec_sim": m.get("vec_sim"), "kw_score": m.get("kw_score"),
                        "importance": m.get("importance")} for m in debug_top6] if debug_top6 else []
    if recalled:
        mem_lines = format_recalled_memories_for_prompt(recalled)
        mem_block = f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}"
        if detail_text:
            mem_block += f"\n\n[记忆来源原文]\n以下是相关记忆挂载的来源原文；旧记忆没有精确来源时才会按时间范围回退筛选原文：\n{detail_text}"
        inject_offset += _insert_private_recalled_memory(
            history,
            cap_idx + inject_offset,
            mem_block,
            matched_mems=matched_mems,
            surfaced=surfaced,
            surfaced_ids=surfaced_ids,
            recalled=recalled,
            detail_text=detail_text,
            recall_trace=recall_trace,
        )


    ai_msg_id = f"msg_{int(time.time()*1000)}"
    turn_id = f"turn_{ai_msg_id}"
    usage_meta: dict = {"_msg_id": ai_msg_id, "_turn_id": turn_id, "_conv_id": conv_id}
    native_working_memory.begin(usage_meta, model_key, merged, recalled, surfaced,
                                whisper=body.whisper_mode, reset=True)
    if recall_trace is not None:
        usage_meta["_recall_trace"] = recall_trace

    _q: asyncio.Queue = GenerationQueue()

    # 取消事件
    cancel_event = asyncio.Event()
    active_generations[conv_id] = cancel_event

    tts_streamer = None
    if body.tts_enabled and body.tts_voice:
        tts_streamer = TTSStreamer(
            ai_msg_id,
            body.tts_voice,
            manager,
            low_latency_first_chunk=resolve_model_transport_mode(model_key) == "safe_live",
        )
    manager.set_tts_fallback(body.tts_enabled, body.tts_voice)

    async def _bg_generate():
        full_text = ""
        visible_text = ""
        has_error = False
        error_text = None
        turn_tools: list[dict] = []
        _tool_collector = collect_turn_tools(turn_tools)
        _tool_collector.__enter__()
        try:
            await _q.put({"id": ai_msg_id, "type": "start"})
            await cacl.turn(history, usage_meta, msg_id, body.content, recalled, body.whisper_mode)
            await add_shared_post(history, body.content, meta=usage_meta)
            try:
                await inject_private_mcp_context(history, body.content, model_key, conv_id=conv_id)
            except Exception:
                # MCP 出现任何意外时，普通聊天仍照常生成。
                pass
            kitchen_state = {}

            async def content_stream():
                from window_toc import stream_with_fresh_toc
                from study.chat_context import stream_with_study_reference

                async def refresh(dispatch, *, toc_meta):
                    await _refresh_private_toc_before_model(
                        dispatch, conv_id=conv_id, merged=merged, surfaced=surfaced,
                        recalled=recalled, toc_meta=toc_meta,
                    )

                _mark_first_text = model_started()
                async for chunk in kitchen_stream(history,
                        lambda prompts: stream_with_fresh_toc(
                            prompts, toc_meta, refresh,
                            lambda ready: stream_with_study_reference(
                                ready, body.content, ("aion",), usage_meta,
                                lambda materials: stream_ai(materials, model_key, usage_meta, temperature=getattr(body, "temperature", None), max_tokens=body.max_tokens, cancel_event=cancel_event),
                            ),
                        ),
                        actor='aion', scope='private', parent_id=conv_id, query=body.content, queue=_q, state=kitchen_state):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        await _q.put({"type": "cli_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                        yield StreamActivity()
                        continue
                    _mark_first_text(chunk)
                    yield chunk

            stream_result, visible_text, _used_fallback, manual_retry = await _consume_chat_realtime_stream(
                content_stream,
                _q,
                model_key=model_key,
                tts_streamer=tts_streamer,
            )
            if manual_retry:
                await _save_stopped_chat_reply(conv_id, ai_msg_id, visible_text, stream_result, _q)
                return
            full_text = stream_result.committed_text
            safety_notice = stream_result.notice
            has_error = stream_result.stop_reason is not None
            error_text = stream_result.diagnostic_error or stream_result.stop_reason

            stripped = full_text.strip()
            if not has_error and _is_ai_error_text(stripped):
                has_error = True
                error_text = stripped
            if safety_notice:
                full_text = f"{full_text}\n\n[{safety_notice}]".strip()
            raw_model_output = full_text

            if not has_error and await _start_private_memory_search_if_requested(
                full_text, conv_id=conv_id, model_key=model_key,
                original_question=body.content, queue=_q, ai_msg_id=ai_msg_id,
                system_log_id=usage_meta.get("system_log_id"),
                turn_id=turn_id,
                turn_tools=turn_tools,
                whisper_mode=body.whisper_mode,
                profile_query=body.content,
            ):
                return

            music_matches = MUSIC_CMD_PATTERN.findall(full_text)
            music_cards = []
            if music_matches:
                for keyword in music_matches:
                    keyword = keyword.strip()
                    try:
                        results = await asyncio.to_thread(search_songs, keyword, limit=5)
                        if results:
                            song = results[0]
                            song["audio_url"] = await asyncio.to_thread(get_audio_url, song["id"])
                            song["candidates"] = results[1:4]
                            music_cards.append(song)
                    except Exception:
                        pass
                full_text = MUSIC_CMD_PATTERN.sub("", full_text).strip()

            full_text = await process_pat_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_rps_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_game_invites(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_compositions(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_delegation_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_band_vibration(
                full_text,
                source_type="private",
                source_id=conv_id,
                source_msg_id=ai_msg_id,
            )
            full_text = await process_hug_pillow_commands(
                full_text,
                source_type="private",
                source_id=conv_id,
                source_msg_id=ai_msg_id,
                sender="aion",
                save_system_message=lambda text: _hug_pillow_sys_msg(
                    conv_id, text, after_msg_id=ai_msg_id
                ),
            )

            from svakom_ai import process_commands as process_svakom_commands
            full_text = await process_svakom_commands(full_text, ai_msg_id, conv_id=conv_id)
            from ankni_ai import process_commands as process_ankni_commands
            full_text = await process_ankni_commands(full_text, ai_msg_id, conv_id=conv_id)
            toy_matches = TOY_CMD_PATTERN.findall(full_text) if allow_legacy_toy() else []
            full_text = TOY_CMD_PATTERN.sub("", full_text)
            if toy_matches and allow_legacy_toy():
                full_text = TOY_CMD_PATTERN.sub("", full_text).strip()

            pet_matches = PET_CMD_PATTERN.findall(full_text)
            if pet_matches:
                full_text = PET_CMD_PATTERN.sub("", full_text).strip()

            cam_triggered = CAM_CHECK_CMD in full_text
            if cam_triggered:
                full_text = full_text.replace(CAM_CHECK_CMD, "").strip()

            activity_match = ACTIVITY_CHECK_PATTERN.search(full_text)
            activity_n = 0
            if activity_match:
                try:
                    activity_n = int(activity_match.group(1))
                except (ValueError, IndexError):
                    activity_n = 6
                activity_n = max(1, min(12, activity_n)) if activity_n > 0 else 6
                full_text = ACTIVITY_CHECK_PATTERN.sub("", full_text).strip()

            web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
            web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
            if web_search_matches or web_extract_matches:
                full_text = clean_web_command_text(full_text)
            from document_attachments import parse_doc_read_commands, strip_doc_read_commands
            doc_read_commands = parse_doc_read_commands(full_text)
            if doc_read_commands:
                full_text = strip_doc_read_commands(full_text).strip()
            weather_matches = WEATHER_CMD_PATTERN.findall(full_text)
            if weather_matches:
                full_text = WEATHER_CMD_PATTERN.sub("", full_text).strip()

            poi_matches = POI_SEARCH_PATTERN.findall(full_text)
            if poi_matches:
                full_text = POI_SEARCH_PATTERN.sub("", full_text).strip()

            video_call_triggered = VIDEO_CALL_CMD in full_text
            if video_call_triggered:
                full_text = full_text.replace(VIDEO_CALL_CMD, "").strip()

            selfie_match = SELFIE_CMD_PATTERN.search(full_text)
            draw_match = DRAW_CMD_PATTERN.search(full_text)
            image_gen_prompt = None
            image_gen_is_selfie = False
            if selfie_match:
                image_gen_prompt = selfie_match.group(1).strip()
                image_gen_is_selfie = True
                full_text = SELFIE_CMD_PATTERN.sub("", full_text).strip()
            elif draw_match:
                image_gen_prompt = draw_match.group(1).strip()
                full_text = DRAW_CMD_PATTERN.sub("", full_text).strip()

            full_text, song_gen_prompt = _extract_song_gen_prompt(full_text)
            if song_gen_prompt:
                full_text = clean_song_visible_reply(full_text)

            full_text = await process_schedule_commands(full_text, conv_id, after_msg_id=ai_msg_id)
            full_text = await _process_home_commands(full_text)
            full_text, luckin_results = await handle_luckin_commands(full_text)
            full_text = await _process_private_wechat_commands(full_text, conv_id, ai_msg_id)
            full_text, _lounge_visits = await handle_lounge_visit_commands(
                full_text,
                actor_id="aion",
                user_text=body.content,
                start_visit=lambda actor_id, friend_id, topic: _start_private_lounge_visit(
                    actor_id, friend_id, topic, conv_id=conv_id, ai_msg_id=ai_msg_id
                ),
            )

            full_text, _ = await process_chat_room_note_commands(
                full_text, actor="aion", source_type="private_chat", source_ref=f"{conv_id or ''}:{ai_msg_id}"
            )
            try:
                from future_letters.aionshome_adapter import process_formal_chat_letter_requests
                full_text, _ = await process_formal_chat_letter_requests(
                    full_text,
                    actor="aion",
                    source_window_id=str(conv_id or ""),
                    notify_channel="private",
                    auto_run=True,
                )
            except ImportError:
                pass
            moment_matches = MOMENT_CMD_PATTERN.findall(full_text)
            if moment_matches:
                full_text = MOMENT_CMD_PATTERN.sub("", full_text).strip()
                for mt_content, mt_reply in moment_matches:
                    mt_content = mt_content.strip()
                    if mt_content:
                        mt_now = time.time()
                        mt_id = f"mt_{int(mt_now*1000)}"
                        expect = 1 if mt_reply == "true" else 0
                        async with get_db() as mt_db:
                            await mt_db.execute(
                                "INSERT INTO moments (id, author, content, source_conv, source_msg_id, expect_reply, created_at) VALUES (?,?,?,?,?,?,?)",
                                (mt_id, "aion", mt_content, conv_id, ai_msg_id, expect, mt_now)
                            )
                            await mt_db.commit()
                        mt_data = {"type": "moment_new", "data": {
                            "id": mt_id, "author": "aion", "content": mt_content,
                            "expect_reply": expect, "created_at": mt_now,
                            "comments": [], "reactions": [],
                        }}
                        await _q.put(mt_data)
                        await manager.broadcast(mt_data)
                        if expect:
                            from routes.moments import _trigger_ai_replies
                            spawn_generation_task(_trigger_ai_replies(mt_id, exclude_author="aion"))

            full_text, pending_memories = await _prepare_private_memory_records(
                full_text, user_text=body.content,
            )

            full_text = await _process_wish_commands(
                full_text,
                author="aion",
                source_type="chat_command",
                source_ref=f"{conv_id}:{ai_msg_id}",
            )

            full_text, supervision_command = await queue_app_supervision_reply_command(
                full_text,
                source_message_id=ai_msg_id,
                role_id="aion",
                source_kind="private",
                source_ref=conv_id,
            )

            full_text, kitchen_atts = await finish_kitchen_reply(full_text, actor='aion', state=kitchen_state)
            full_text = await process_widget_control_commands(full_text, "aion")
            full_text = _visible_ai_text(full_text)

            # 检测 [转账：N元] 指令 — AI 转账入账（不从 full_text 中剥离，前端渲染卡片需要）
            transfer_matches = TRANSFER_CMD_PATTERN.findall(full_text)
            for t_amount_str in transfer_matches:
                try:
                    t_val = float(t_amount_str)
                    if t_val > 0:
                        _a_n = wb.get('ai_name', 'AI')
                        _u_n = wb.get('user_name', '用户')
                        async with get_db() as t_db:
                            t_now = time.time()
                            t_id = f"wt_{int(t_now*1000)}"
                            await t_db.execute(
                                "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                                (t_id, 'wallet_ai', -t_val, f'{_a_n}转账给{_u_n} {t_val}元', t_now)
                            )
                            await t_db.commit()
                        await manager.broadcast({"type": "wallet_update"})
                        print(f"[WALLET] AI 转账: -{t_val}元")
                except (ValueError, Exception):
                    pass

            music_atts = [{"type": "music", "name": s["name"], "artist": s["artist"], "id": s["id"]} for s in music_cards] if music_cards else []
            full_text, image_atts = _extract_reply_image_attachments(full_text)
            reply_atts = _dedupe_attachments(music_atts + luckin_payment_attachments(luckin_results) + image_atts + kitchen_atts)
            reply_atts = await _with_link_previews(full_text, reply_atts)
            full_text = strip_urls_for_message(full_text)
            reply_atts = await with_band_vibration_attachment(ai_msg_id, reply_atts)
            event, saved_memories, next_chat = await _commit_private_reply(
                conv_id, msg_id, ai_msg_id, full_text, reply_atts,
                usage_meta.get("reasoning_content", "").strip(), pending_memories,
            )
            full_text = event["data"]["content"]
            if not has_error and not cancel_event.is_set():
                native_working_memory.commit(usage_meta, full_text)
            await manager.broadcast(event, next_chat=next_chat)
            saved_memories.extend(await _remember_song_turn(body.content, full_text, conv_id, msg_id, ai_msg_id))
            await _publish_private_memory_records(saved_memories, ai_msg_id, _q)
            await broadcast_app_supervision_command(supervision_command)
            await export_conversation(conv_id)
            try:
                import window_toc
                window_toc.schedule_check("private", conv_id, context_limit=body.context_limit)
            except Exception:
                pass

            if toy_matches and allow_legacy_toy():
                toy_data = {'type': 'toy_command', 'commands': toy_matches, 'msg_id': ai_msg_id, 'epoch': toy_selection_state()['epoch']}
                await _q.put(toy_data)
                await manager.broadcast({"type": "toy_command", "data": toy_data})
                await _toy_sys_msg(conv_id, toy_matches)

            if pet_matches and _is_pet_available():
                await manager.broadcast({"type": "pet_command", "data": {"action": pet_matches[-1].lower()}})

            _tool_recs, _call_map = await _finalize_private_turn_tools(
                raw_model_output=raw_model_output,
                usage_meta=usage_meta,
                ai_msg_id=ai_msg_id,
                turn_id=turn_id,
                turn_tools=turn_tools,
                kitchen_state=kitchen_state,
                music_cards=music_cards,
                luckin_results=luckin_results,
                lounge_visits=_lounge_visits,
                saved_memories=saved_memories,
                supervision_command=supervision_command,
                has_error=has_error,
            )
            _src_log_id = usage_meta.get("system_log_id")

            if cam_triggered:
                cam_data = build_monitor_alert_data('监控查看', type='cam_check', conv_id=conv_id, model_key=model_key, msg_id=ai_msg_id)
                await _q.put(cam_data)
                await manager.broadcast({"type": "cam_check", "data": cam_data})
                spawn_generation_task(_delayed_cam_check(
                    conv_id, model_key,
                    source_log_id=_src_log_id, call_id=_call_map.get("cam_check"), turn_id=turn_id,
                ))

            if poi_matches:
                poi_data = {'type': 'poi_search', 'conv_id': conv_id, 'categories': poi_matches, 'msg_id': ai_msg_id}
                await _q.put(poi_data)
                await manager.broadcast({"type": "poi_search", "data": poi_data})
                spawn_generation_task(perform_poi_check(
                    conv_id, model_key, poi_matches,
                    source_log_id=_src_log_id, call_id=_call_map.get("poi_search"), turn_id=turn_id,
                    whisper_mode=body.whisper_mode, profile_query=body.content,
                ))

            if web_search_matches or web_extract_matches:
                web_data = {
                    'type': 'web_search',
                    'conv_id': conv_id,
                    'searches': web_search_matches,
                    'extracts': web_extract_matches,
                    'msg_id': ai_msg_id,
                }
                await _q.put(web_data)
                await manager.broadcast({"type": "web_search", "data": web_data})
                await _web_search_sys_msg(conv_id, web_search_matches, web_extract_matches, after_msg_id=ai_msg_id)
                spawn_generation_task(perform_web_search_check(
                    conv_id, model_key, web_search_matches, web_extract_matches,
                    source_log_id=_src_log_id,
                    call_id=_call_map.get("web_search") or _call_map.get("web_extract"),
                    turn_id=turn_id,
                    whisper_mode=body.whisper_mode,
                    profile_query=body.content,
                ))

            if doc_read_commands:
                spawn_generation_task(perform_document_read_check(
                    conv_id, model_key, doc_read_commands,
                    source_log_id=_src_log_id,
                    turn_id=turn_id,
                    whisper_mode=body.whisper_mode,
                    profile_query=body.content,
                ))

            if weather_matches:
                weather_data = {'type': 'weather_search', 'conv_id': conv_id, 'cities': weather_matches, 'msg_id': ai_msg_id}
                await _q.put(weather_data)
                await manager.broadcast({"type": "weather_search", "data": weather_data})
                await _weather_sys_msg(conv_id, weather_matches, after_msg_id=ai_msg_id)
                spawn_generation_task(perform_weather_check(
                    conv_id, model_key, weather_matches,
                    source_log_id=_src_log_id, call_id=_call_map.get("weather"), turn_id=turn_id,
                    whisper_mode=body.whisper_mode, profile_query=body.content,
                ))

            if activity_n > 0:
                activity_data = {'type': 'activity_check', 'conv_id': conv_id, 'n': activity_n, 'msg_id': ai_msg_id}
                await _q.put(activity_data)
                await manager.broadcast({"type": "activity_check", "data": activity_data})
                spawn_generation_task(perform_activity_check(
                    conv_id, model_key, activity_n,
                    source_log_id=_src_log_id, call_id=_call_map.get("activity_check"), turn_id=turn_id,
                    whisper_mode=body.whisper_mode, profile_query=body.content,
                ))

            if video_call_triggered:
                vc_data = {'type': 'video_call_incoming', 'conv_id': conv_id, 'msg_id': ai_msg_id}
                await _q.put(vc_data)
                await _video_call_incoming_sys_msg(conv_id)
                spawn_generation_task(_delayed_video_call(vc_data))

            if music_cards:
                music_data = {'type': 'music', 'msg_id': ai_msg_id, 'cards': music_cards}
                await _q.put(music_data)
                await manager.broadcast({"type": "music", "data": music_data})
                await _music_sys_msg(conv_id, music_cards)

            if image_gen_prompt:
                ig_data = {'type': 'image_gen_start', 'conv_id': conv_id, 'msg_id': ai_msg_id, 'is_selfie': image_gen_is_selfie}
                await _q.put(ig_data)
                await manager.broadcast({"type": "image_gen_start", "data": ig_data})
                spawn_generation_task(_do_image_gen(
                    conv_id, ai_msg_id, image_gen_prompt, image_gen_is_selfie,
                    source_log_id=_src_log_id,
                    call_id=_call_map.get("selfie" if image_gen_is_selfie else "draw"),
                    turn_id=turn_id,
                ))

            if song_gen_prompt:
                sg_data = {'type': 'song_gen_start', 'conv_id': conv_id, 'msg_id': ai_msg_id}
                await _q.put(sg_data)
                await manager.broadcast({"type": "song_gen_start", "data": sg_data})
                spawn_generation_task(_do_song_gen(
                    conv_id, ai_msg_id, song_gen_prompt,
                    source_log_id=_src_log_id, call_id=_call_map.get("song_gen"), turn_id=turn_id,
                ))

            debug_data = {
                "type": "debug",
                "model": model_key,
                "conv_id": conv_id,
                "msg_id": ai_msg_id,
                "turn_id": turn_id,
                "final_output": full_text,
                "recall_keywords": recall_keywords_str,
                "recall_query": recall_query,
                "recall_topic": topic,
                "is_search_needed": is_search_needed,
                "recalled_memories": debug_recalled,
                "debug_top6": debug_top6_data,
                "usage": {k: v for k, v in usage_meta.items() if k != "_recall_trace"} or None,
                "tool_executions": _tool_recs,
                "has_error": has_error,
                "error_text": error_text if has_error else None,
            }
            await emit_chat_debug(_q, debug_data, manager, recall_meta=usage_meta)
        except Exception:
            import traceback
            traceback.print_exc()
            # 后处理任一步出错都不能让已生成的回复丢失
            try:
                await _save_reply_after_postprocess_error(
                    conv_id, ai_msg_id, full_text,
                    (usage_meta.get("reasoning_content") or "").strip(),
                )
            except Exception:
                traceback.print_exc()
        finally:
            _tool_collector.__exit__(None, None, None)
            if active_generations.get(conv_id) is cancel_event:
                active_generations.pop(conv_id, None)
            if tts_streamer:
                try:
                    await tts_streamer.flush()
                except Exception:
                    pass
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")

# ── 发送消息 + AI 回复（SSE 流式） ────────────────
@router.post("/api/conversations/{conv_id}/send")
@cancellable("private", _save_cancelled_reply)
async def send_message(conv_id: str, body: MsgCreate):
    await validate_send('private', conv_id, body.rps_round_id)
    # 记录最后发消息的客户端 ID
    if body.client_id:
        manager.set_last_sender(body.client_id)
    # Aion 侧：用户在 Aion 私聊发消息
    now = time.time()
    msg_id = f"msg_{int(now*1000)}"

    invitation = None
    if body.rps_event_id:
        user_msg, _ = await notification_message("private", conv_id, body.rps_event_id)
        msg_id, now = user_msg["id"], user_msg["created_at"]
        body.content = user_msg["content"]
        duplicate_msg = None
        user_event = attach_sync_seq({"type": "msg_created", "data": user_msg}, None)
    else:
        from chat_svg_attachments import extract_svg_attachments
        from document_attachments import normalize_message_attachments
        raw_user_content = body.content
        cleaned_user_content, svg_atts = extract_svg_attachments(raw_user_content)
        normalized_atts = _dedupe_attachments(normalize_message_attachments(body.attachments) + svg_atts)
        body.content = cleaned_user_content
        user_atts = await fill_shared_preview(body.content, await _with_link_previews(body.content, normalized_atts))
        if body.theater_session_id:
            user_atts.append({'type':'kitchen_excluded'})
        dedupe_key = build_message_dedupe_key(
            target_type="private",
            target_id=conv_id,
            sender="user",
            content=raw_user_content,
            attachments=body.attachments + ([{'type': 'rps_dedupe', 'round_id': body.rps_round_id}] if body.rps_round_id else []),
        )
        duplicate_msg = None
        async with get_db() as db:
            db.row_factory = __import__('aiosqlite').Row
            await db.execute("BEGIN IMMEDIATE")
            reservation = dict(dedupe_key=dedupe_key, target_type="private",
                               target_id=conv_id, message_id=msg_id, now=now)
            duplicate = await reserve_message_ingress(db, **reservation)
            if duplicate:
                cur = await db.execute("SELECT * FROM messages WHERE id=? AND conv_id=?",
                                       (duplicate["message_id"], conv_id))
                row = await cur.fetchone()
                if row:
                    duplicate_msg = _message_dict_from_row(row)
                else:
                    await db.execute("DELETE FROM message_ingress_dedupe WHERE dedupe_key=?", (dedupe_key,))
                    if await reserve_message_ingress(db, **reservation):
                        raise HTTPException(409, "消息已被其他请求接收，请刷新后重试")
            if duplicate_msg is None:
                user_msg = dict(id=msg_id, conv_id=conv_id, role="user", content=body.content,
                                created_at=now, attachments=user_atts)
                if body.rps_round_id:
                    invitation = await prepare_invitation(db, "private", conv_id, user_msg, body.rps_round_id)
                user_event = await insert_private_message(db, user_msg)
            await db.commit()
    await record_aion_private_active()
    if duplicate_msg:
        # 仅确认重发；既有消息不能再次推进任何设备的同步游标。
        duplicate_msg["duplicate"] = True
        await manager.broadcast(attach_sync_seq({"type": "msg_created", "data": duplicate_msg}, None))
        return _done_streaming_response()
    if invitation:
        await publish_round(*invitation)
    await manager.broadcast(user_event)

    # 用户发消息时重置哨兵巡逻计时器
    cam.reset_patrol_timer()

    # 检测用户消息中的 [转账：N元] → 入账
    user_transfer_matches = [] if body.rps_event_id else TRANSFER_CMD_PATTERN.findall(body.content)
    for t_amount_str in user_transfer_matches:
        try:
            t_val = float(t_amount_str)
            _wb_t = load_worldbook()
            _u_name = _wb_t.get('user_name', '用户')
            _a_name = _wb_t.get('ai_name', 'AI')
            async with get_db() as t_db:
                t_now = time.time()
                t_id = f"wt_{int(t_now*1000)}"
                await t_db.execute(
                    "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                    (t_id, 'wallet_user', t_val, f'{_u_name}转账 {t_val}元', t_now)
                )
                await t_db.commit()
            await manager.broadcast({"type": "wallet_update"})
            print(f"[WALLET] 用户转账: {t_val}元")
        except (ValueError, Exception):
            pass

    model_key, include_group, include_peer_dm = await _load_conv_runtime_settings(conv_id)

    # ── 合并私聊 + 群聊消息为统一时间线 ──
    merged = await fetch_merged_timeline(
        "aion", body.context_limit, conv_id=conv_id, include_group=include_group, include_peer_dm=include_peer_dm
    )
    history = render_merged_timeline(merged, "aion", include_note=False)

    # 图片保留发图当轮和后续一轮用户上下文
    # 语音消息处理：历史语音消息用转写文本替代音频文件，当前消息保留音频原件
    _process_voice_attachments_in_history(history)

    # 本地前置路由：取最近实际对话用于记忆查询
    # 语音消息此时 content 已包含转写文本，哨兵直接分析文本
    actual_recent = [m for m in history if m["role"] in ("user", "assistant")][-3:]

    wb = load_worldbook()
    ai_name = wb.get("ai_name") or "AI"
    user_name = wb.get("user_name") or "用户"
    prefix = build_persona_prefix(
        wb,
        persona_title=f"[系统设定 - {ai_name}人设]",
        user_title=f"[系统设定 - {user_name}信息]",
        codex_instructions=load_codex_custom_instructions(),
    )
    if prefix:
        history = prefix + history

    # ── 构建注入块（顺序：prefix → 系统能力 → 当前时间 → 背景记忆 → 相关记忆 → 上下文）──
    # 人设+系统能力 内容稳定可命中缓存，当前时间为缓存分界点，之后全是动态内容

    cap_idx = len(prefix) if prefix else 0

    # 1.5 剧场·场外求助上下文（如果有）：属于运行时状态，进指令通道
    theater_session = None
    theater_block = ""
    if body.theater_session_id:
        from ghost_forest import load_session as gf_load_session, build_game_state_summary, save_session as gf_save_session, STAT_LABELS
        theater_session = gf_load_session(body.theater_session_id)
        if theater_session:
            state_summary = build_game_state_summary(theater_session)
            # 最近 1-2 轮剧情
            story = theater_session.get("story", [])
            recent_narration = ""
            for entry in story[-2:]:
                recent_narration += f"【第{entry['round']}轮】\n{entry.get('narration', '')}\n\n"
            # 当前选项
            last_story = story[-1] if story else None
            options_text = ""
            if last_story and last_story.get("options") and not last_story.get("chosen"):
                opts = []
                for opt in last_story["options"]:
                    stat_name = STAT_LABELS.get(opt.get("stat", ""), opt.get("stat", ""))
                    dc = opt.get("dc", 0)
                    opts.append(f"{opt['key']}. {opt['text']}（{stat_name} DC{dc}）" if dc > 0 else f"{opt['key']}. {opt['text']}（幸运裸骰）")
                options_text = "\n".join(opts)

            theater_block = f"""[剧场·场外求助]
你的伴侣正在玩「奥罗斯幽林」TRPG游戏，以下是当前状态：
{state_summary}

【当前剧情】
{recent_narration.strip()}"""
            if options_text:
                theater_block += f"\n\n【当前面临的选项】\n{options_text}"
            theater_block += """

如果你愿意帮助，可以在回复中使用以下指令（可多个）：
- [剧场属性：属性名 +N] 或 [剧场属性：属性名 -N]  修改属性（属性名可以是：hp、力量、敏捷、智力、魅力、幸运）
- [剧场道具：道具名]  赠送道具"""

    voice_runtime_text = consume_voice_call_runtime_block("private", conv_id, prosody=body.voice_prosody)
    context_messages = await _build_private_context_messages(
        user_name=user_name,
        ai_name=ai_name,
        model_key=model_key,
        whisper_mode=body.whisper_mode,
        conv_id=conv_id,
        query_text=body.content,
        extra_rules=(theater_block,) if theater_block else (),
        voice_runtime_text=voice_runtime_text,
        merged_timeline=merged,
    )
    history[cap_idx:cap_idx] = context_messages
    inject_offset = len(context_messages)

    # 时间线读法说明：紧挨着它描述的对话记录，不要隔着状态和资料两整块。
    transcript_note = render_transcript_note()
    if transcript_note is not None:
        history.insert(cap_idx + inject_offset, transcript_note)
        inject_offset += 1

    # 2. 本地前置路由 + 记忆召回（fast_mode 时跳过以加快语音聊天响应）
    recall_keywords_str = ""
    surfaced = []
    recalled = []
    detail_text = ""
    topic = ""
    is_search_needed = False
    recall_query = ""
    debug_top6 = []
    debug_top6_data = []
    debug_recalled = []
    recall_trace = None

    if body.fast_mode:
        # ── 快速模式：当前时间已在上下文构建里注入，跳过哨兵和记忆 ──
        pass
    else:
        # ── 正常模式：本地路由 + 完整 RAG 流程 ──
        digest_result = await instant_digest(actual_recent)
        recall_keywords = digest_result.get("keywords", [])
        recall_keywords_str = "、".join(recall_keywords) if recall_keywords else ""
        topic = digest_result.get("topic", "")
        is_search_needed = digest_result.get("is_search_needed", False)

        # 3. 并行执行：背景记忆浮现 + 向量召回（两者都只依赖 instant_digest 的结果，互不依赖）
        recall_query = _build_recall_query(
            topic,
            recall_keywords,
            query_text=body.content,
            recent_messages=actual_recent,
            status=digest_result.get("status", ""),
        )

        surfacing_topic = "" if recall_query else topic
        recall_trace = RecallTrace("main") if recall_query else None

        async def _do_surfacing():
            return await build_surfacing_memories(surfacing_topic, recall_keywords, worldbook_persona=wb.get("ai_persona"))

        async def _do_recall():
            if recall_query:
                return await recall_memories(recall_query, query_keywords=recall_keywords, top_k=10, worldbook_persona=wb.get("ai_persona"), recall_trace=recall_trace)
            return [], []

        (surfaced, surfaced_ids), (matched_mems, debug_top6) = await asyncio.gather(
            _do_surfacing(), _do_recall()
        )

        # RAG 精确召回（与背景记忆去重，使用已并行获取的结果）
        if recall_query:
            recalled = select_recalled_memories(
                matched_mems, None, surfaced=surfaced, surfaced_ids=surfaced_ids, recall_trace=recall_trace,
            )
            # 如果需要补充记忆证据
            if (is_search_needed or digest_result.get("require_detail")) and recalled:
                                # 原文只挂最相关的那一条，避免把无关召回的长回复一起塞进 prompt。
                                # 取「第一条有来源的」而非固定 recalled[0]——最相关的可能是无来源的旧记忆。
                                top_source = next((r for r in recalled if r.get("source_start_ts")), None)
                                detail_text = await fetch_source_details([top_source], recall_keywords) if top_source else ""

        debug_recalled = [{"content": m["content"], "type": m["type"], "score": m["score"],
                           "vec_sim": m.get("vec_sim"), "kw_score": m.get("kw_score"),
                           "importance": m.get("importance")} for m in recalled] if recalled else []
        debug_top6_data = [{"content": m["content"], "score": m["score"],
                            "vec_sim": m.get("vec_sim"), "kw_score": m.get("kw_score"),
                            "importance": m.get("importance")} for m in debug_top6] if debug_top6 else []

    # 3. 注入正序合流后的背景记忆与窗口前情脉络（含 fast_mode 兜底），再注入相关记忆
    bg_insert_idx = cap_idx + inject_offset
    toc_meta: dict = {}
    bg_count = await _inject_private_background_and_toc(
        history,
        bg_insert_idx,
        conv_id=conv_id,
        merged=merged,
        surfaced=surfaced,
        recalled=recalled,
        toc_meta=toc_meta,
    )
    inject_offset += bg_count
    if recalled:
        mem_lines = format_recalled_memories_for_prompt(recalled)
        mem_block = f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}"
        if detail_text:
            mem_block += f"\n\n[记忆来源原文]\n以下是相关记忆挂载的来源原文；旧记忆没有精确来源时才会按时间范围回退筛选原文：\n{detail_text}"
        inject_offset += _insert_private_recalled_memory(
            history,
            cap_idx + inject_offset,
            mem_block,
            matched_mems=matched_mems,
            surfaced=surfaced,
            surfaced_ids=surfaced_ids,
            recalled=recalled,
            detail_text=detail_text,
            recall_trace=recall_trace,
        )

    ai_msg_id = f"msg_{int(time.time()*1000)}"
    turn_id = f"turn_{ai_msg_id}"
    usage_meta: dict = {"_msg_id": ai_msg_id, "_turn_id": turn_id, "_conv_id": conv_id}
    native_working_memory.begin(usage_meta, model_key, merged if not body.fast_mode else [], recalled, surfaced,
                                whisper=body.whisper_mode)
    if recall_trace is not None:
        usage_meta["_recall_trace"] = recall_trace

    # ── 后台任务 + SSE 转发：AI 生成和保存在后台任务中完成，即使客户端断开也不丢失 ──
    _q: asyncio.Queue = GenerationQueue()

    # 取消事件
    cancel_event = asyncio.Event()
    active_generations[conv_id] = cancel_event

    # 创建 TTS streamer（如果请求方开了 TTS）
    tts_streamer = None
    if body.tts_enabled and body.tts_voice:
        tts_streamer = TTSStreamer(
            ai_msg_id,
            body.tts_voice,
            manager,
            low_latency_first_chunk=resolve_model_transport_mode(model_key) == "safe_live",
            paced_by_playback=bool(body.voice_call),
        )
    # 同步备用 TTS 状态，供 cam_check / schedule 等服务端触发场景使用
    manager.set_tts_fallback(body.tts_enabled, body.tts_voice)

    async def _bg_generate():
        """后台任务：AI 流式生成 → 后处理 → 存 DB → WS 广播。始终运行到结束。"""
        full_text = ""
        visible_text = ""
        has_error = False
        error_text = None
        turn_tools: list[dict] = []
        _tool_collector = collect_turn_tools(turn_tools)
        _tool_collector.__enter__()
        try:
            await _q.put({"id": ai_msg_id, "type": "start"})
            await cacl.turn(history, usage_meta, msg_id, body.content, recalled, body.whisper_mode or body.fast_mode)
            await add_shared_post(history, body.content, meta=usage_meta)
            try:
                await inject_private_mcp_context(history, body.content, model_key, conv_id=conv_id)
            except Exception:
                # MCP 出现任何意外时，普通聊天仍照常生成。
                pass
            kitchen_state = {}

            async def content_stream():
                from window_toc import stream_with_fresh_toc
                from study.chat_context import stream_with_study_reference

                async def refresh(dispatch, *, toc_meta):
                    await _refresh_private_toc_before_model(
                        dispatch, conv_id=conv_id, merged=merged, surfaced=surfaced,
                        recalled=recalled, toc_meta=toc_meta,
                    )

                _mark_first_text = model_started()
                async for chunk in kitchen_stream(history,
                        lambda prompts: stream_with_fresh_toc(
                            prompts, toc_meta, refresh,
                            lambda ready: stream_with_study_reference(
                                ready, body.content, ("aion",), usage_meta,
                                lambda materials: stream_ai(materials, model_key, usage_meta, temperature=getattr(body, "temperature", None), max_tokens=body.max_tokens, cancel_event=cancel_event),
                            ),
                        ),
                        actor='aion', scope='private', parent_id=conv_id, query=body.content, queue=_q, state=kitchen_state):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        await _q.put({"type": "cli_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                        yield StreamActivity()
                        continue
                    _mark_first_text(chunk)
                    yield chunk

            stream_result, visible_text, _used_fallback, manual_retry = await _consume_chat_realtime_stream(
                content_stream,
                _q,
                model_key=model_key,
                tts_streamer=tts_streamer,
            )
            if manual_retry:
                await _save_stopped_chat_reply(conv_id, ai_msg_id, visible_text, stream_result, _q)
                return
            full_text = stream_result.committed_text
            safety_notice = stream_result.notice
            has_error = stream_result.stop_reason is not None
            error_text = stream_result.diagnostic_error or stream_result.stop_reason

            # 检查 AI 返回的错误文本
            stripped = full_text.strip()
            if not has_error and _is_ai_error_text(stripped):
                has_error = True
                error_text = stripped
            if safety_notice:
                full_text = f"{full_text}\n\n[{safety_notice}]".strip()
            raw_model_output = full_text

            if not has_error and await _start_private_memory_search_if_requested(
                full_text, conv_id=conv_id, model_key=model_key,
                original_question=body.content, queue=_q, ai_msg_id=ai_msg_id,
                system_log_id=usage_meta.get("system_log_id"),
                turn_id=turn_id,
                turn_tools=turn_tools,
                whisper_mode=body.whisper_mode,
                profile_query=body.content,
            ):
                return

            # 检测 [MUSIC:xxx] 指令 → 搜索歌曲并推送卡片数据
            music_matches = MUSIC_CMD_PATTERN.findall(full_text)
            music_cards = []
            if music_matches:
                for keyword in music_matches:
                    keyword = keyword.strip()
                    try:
                        results = await asyncio.to_thread(search_songs, keyword, limit=5)
                        if results:
                            song = results[0]
                            song["audio_url"] = await asyncio.to_thread(get_audio_url, song["id"])
                            song["candidates"] = results[1:4]
                            music_cards.append(song)
                    except Exception:
                        pass
                full_text = MUSIC_CMD_PATTERN.sub("", full_text).strip()

            full_text = await process_pat_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_rps_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_game_invites(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_compositions(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_delegation_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_band_vibration(
                full_text,
                source_type="private",
                source_id=conv_id,
                source_msg_id=ai_msg_id,
            )
            full_text = await process_hug_pillow_commands(
                full_text,
                source_type="private",
                source_id=conv_id,
                source_msg_id=ai_msg_id,
                sender="aion",
                save_system_message=lambda text: _hug_pillow_sys_msg(
                    conv_id, text, after_msg_id=ai_msg_id
                ),
            )

            # 检测 [TOY:x] 指令
            from svakom_ai import process_commands as process_svakom_commands
            full_text = await process_svakom_commands(full_text, ai_msg_id, conv_id=conv_id)
            from ankni_ai import process_commands as process_ankni_commands
            full_text = await process_ankni_commands(full_text, ai_msg_id, conv_id=conv_id)
            toy_matches = TOY_CMD_PATTERN.findall(full_text) if allow_legacy_toy() else []
            full_text = TOY_CMD_PATTERN.sub("", full_text)
            if toy_matches and allow_legacy_toy():
                full_text = TOY_CMD_PATTERN.sub("", full_text).strip()

            # 检测 [PET:xxx] 桌宠指令
            pet_matches = PET_CMD_PATTERN.findall(full_text)
            if pet_matches:
                full_text = PET_CMD_PATTERN.sub("", full_text).strip()

            # 检测 [CAM_CHECK] 指令
            cam_triggered = CAM_CHECK_CMD in full_text
            if cam_triggered:
                full_text = full_text.replace(CAM_CHECK_CMD, "").strip()

            # 检测 [查看动态:n] 指令
            activity_match = ACTIVITY_CHECK_PATTERN.search(full_text)
            activity_n = 0
            if activity_match:
                try:
                    activity_n = int(activity_match.group(1))
                except (ValueError, IndexError):
                    activity_n = 6
                activity_n = max(1, min(12, activity_n)) if activity_n > 0 else 6
                full_text = ACTIVITY_CHECK_PATTERN.sub("", full_text).strip()

            web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
            web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
            if web_search_matches or web_extract_matches:
                full_text = clean_web_command_text(full_text)
            from document_attachments import parse_doc_read_commands, strip_doc_read_commands
            doc_read_commands = parse_doc_read_commands(full_text)
            if doc_read_commands:
                full_text = strip_doc_read_commands(full_text).strip()
            weather_matches = WEATHER_CMD_PATTERN.findall(full_text)
            if weather_matches:
                full_text = WEATHER_CMD_PATTERN.sub("", full_text).strip()

            # 检测 [POI_SEARCH:xxx] 指令 → 标记，后续触发自动搜索+追加回复
            poi_matches = POI_SEARCH_PATTERN.findall(full_text)
            if poi_matches:
                full_text = POI_SEARCH_PATTERN.sub("", full_text).strip()

            # 检测 [视频电话] 指令
            video_call_triggered = VIDEO_CALL_CMD in full_text
            if video_call_triggered:
                full_text = full_text.replace(VIDEO_CALL_CMD, "").strip()

            # 检测 [SELFIE:xxx] / [DRAW:xxx] 生图指令
            selfie_match = SELFIE_CMD_PATTERN.search(full_text)
            draw_match = DRAW_CMD_PATTERN.search(full_text)
            image_gen_prompt = None
            image_gen_is_selfie = False
            if selfie_match:
                image_gen_prompt = selfie_match.group(1).strip()
                image_gen_is_selfie = True
                full_text = SELFIE_CMD_PATTERN.sub("", full_text).strip()
            elif draw_match:
                image_gen_prompt = draw_match.group(1).strip()
                full_text = DRAW_CMD_PATTERN.sub("", full_text).strip()

            # 检测日程指令（[ALARM:...], [REMINDER:...], [Monitor:...], [SCHEDULE_DEL:...], [SCHEDULE_LIST]）
            full_text, song_gen_prompt = _extract_song_gen_prompt(full_text)
            if song_gen_prompt:
                full_text = clean_song_visible_reply(full_text)
            full_text = await process_schedule_commands(full_text, conv_id, after_msg_id=ai_msg_id)
            full_text = await _process_home_commands(full_text)
            full_text, luckin_results = await handle_luckin_commands(full_text)
            full_text = await _process_private_wechat_commands(full_text, conv_id, ai_msg_id)
            full_text, _lounge_visits = await handle_lounge_visit_commands(
                full_text,
                actor_id="aion",
                user_text=body.content,
                start_visit=lambda actor_id, friend_id, topic: _start_private_lounge_visit(
                    actor_id, friend_id, topic, conv_id=conv_id, ai_msg_id=ai_msg_id
                ),
            )

            full_text, _ = await process_chat_room_note_commands(
                full_text, actor="aion", source_type="private_chat", source_ref=f"{conv_id or ''}:{ai_msg_id}"
            )
            try:
                from future_letters.aionshome_adapter import process_formal_chat_letter_requests
                full_text, _ = await process_formal_chat_letter_requests(
                    full_text,
                    actor="aion",
                    source_window_id=str(conv_id or ""),
                    notify_channel="private",
                    auto_run=True,
                )
            except ImportError:
                pass
            # 检测 [MOMENT:...] 朋友圈指令
            moment_matches = MOMENT_CMD_PATTERN.findall(full_text)
            if moment_matches:
                full_text = MOMENT_CMD_PATTERN.sub("", full_text).strip()
                for mt_content, mt_reply in moment_matches:
                    mt_content = mt_content.strip()
                    if mt_content:
                        mt_now = time.time()
                        mt_id = f"mt_{int(mt_now*1000)}"
                        expect = 1 if mt_reply == "true" else 0
                        async with get_db() as mt_db:
                            await mt_db.execute(
                                "INSERT INTO moments (id, author, content, source_conv, source_msg_id, expect_reply, created_at) VALUES (?,?,?,?,?,?,?)",
                                (mt_id, "aion", mt_content, conv_id, ai_msg_id, expect, mt_now)
                            )
                            await mt_db.commit()
                        mt_data = {"type": "moment_new", "data": {
                            "id": mt_id, "author": "aion", "content": mt_content,
                            "expect_reply": expect, "created_at": mt_now,
                            "comments": [], "reactions": [],
                        }}
                        await _q.put(mt_data)
                        await manager.broadcast(mt_data)
                        if expect:
                            from routes.moments import _trigger_ai_replies
                            spawn_generation_task(_trigger_ai_replies(mt_id, exclude_author="aion"))

            # 检测 [MEMORY:xxx] 记忆录入指令
            full_text, pending_memories = await _prepare_private_memory_records(
                full_text, user_text=body.content,
            )

            full_text = await _process_wish_commands(
                full_text,
                author="aion",
                source_type="chat_command",
                source_ref=f"{conv_id}:{ai_msg_id}",
            )

            full_text, supervision_command = await queue_app_supervision_reply_command(
                full_text,
                source_message_id=ai_msg_id,
                role_id="aion",
                source_kind="private",
                source_ref=conv_id,
            )

            # 检测 [转账：N元] 指令 — AI 转账入账
            transfer_matches = TRANSFER_CMD_PATTERN.findall(full_text)
            for t_amount_str in transfer_matches:
                try:
                    t_val = float(t_amount_str)
                    if t_val > 0:
                        _a_n = wb.get('ai_name', 'AI')
                        _u_n = wb.get('user_name', '用户')
                        async with get_db() as t_db:
                            t_now = time.time()
                            t_id = f"wt_{int(t_now*1000)}"
                            await t_db.execute(
                                "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                                (t_id, 'wallet_ai', -t_val, f'{_a_n}转账给{_u_n} {t_val}元', t_now)
                            )
                            await t_db.commit()
                        await manager.broadcast({"type": "wallet_update"})
                        print(f"[WALLET] AI 转账: -{t_val}元")
                except (ValueError, Exception):
                    pass

            # 检测剧场指令 [剧场属性：xxx ±N] / [剧场道具：xxx]
            theater_updates = []
            if theater_session:
                stat_name_map = {"hp": "hp", "HP": "hp", "力量": "str", "敏捷": "dex", "智力": "int", "魅力": "cha", "幸运": "lck"}
                theater_stat_matches = THEATER_STAT_PATTERN.findall(full_text)
                for stat_name, val_str in theater_stat_matches:
                    stat_name = stat_name.strip()
                    val = int(val_str.replace('＋', '+').replace('－', '-'))
                    stat_key = stat_name_map.get(stat_name)
                    if stat_key and val != 0:
                        ts = gf_load_session(body.theater_session_id)
                        if ts:
                            if stat_key == "hp":
                                ts["player"]["hp"] = max(0, min(ts["player"]["max_hp"], ts["player"]["hp"] + val))
                            else:
                                ts["player"]["stats"][stat_key] = max(1, ts["player"]["stats"].get(stat_key, 0) + val)
                            gf_save_session(ts)
                            label = stat_name if stat_name != "hp" else "HP"
                            theater_updates.append({"type": "stat", "name": label, "value": val})
                            print(f"[剧场] 属性变更: {label} {'+' if val > 0 else ''}{val}")

                theater_item_matches = THEATER_ITEM_PATTERN.findall(full_text)
                for item_name in theater_item_matches:
                    item_name = item_name.strip()
                    if item_name:
                        ts = gf_load_session(body.theater_session_id)
                        if ts:
                            found = False
                            for inv_item in ts.get("inventory", []):
                                if inv_item["name"] == item_name:
                                    inv_item["count"] += 1
                                    found = True
                                    break
                            if not found:
                                ts.setdefault("inventory", []).append({"name": item_name, "count": 1, "description": "场外援助获得"})
                            gf_save_session(ts)
                            theater_updates.append({"type": "item", "name": item_name})
                            print(f"[剧场] 道具赠送: {item_name}")

            # 清洗 AI 回复中模仿产生的 <meta> 标签
            full_text, kitchen_atts = await finish_kitchen_reply(full_text, actor='aion', state=kitchen_state)
            full_text = await process_widget_control_commands(full_text, "aion")
            full_text = _visible_ai_text(full_text)

            # 将音乐点歌信息存入 attachments，刷新后可显示胶囊
            music_atts = [{"type": "music", "name": s["name"], "artist": s["artist"], "id": s["id"]} for s in music_cards] if music_cards else []
            full_text, image_atts = _extract_reply_image_attachments(full_text)
            reply_atts = _dedupe_attachments(music_atts + luckin_payment_attachments(luckin_results) + image_atts + kitchen_atts)
            reply_atts = await _with_link_previews(full_text, reply_atts)
            full_text = strip_urls_for_message(full_text)
            reply_atts = await with_band_vibration_attachment(ai_msg_id, reply_atts)
            event, saved_memories, next_chat = await _commit_private_reply(
                conv_id, msg_id, ai_msg_id, full_text, reply_atts,
                usage_meta.get("reasoning_content", "").strip(), pending_memories,
            )
            full_text = event["data"]["content"]
            if not has_error and not cancel_event.is_set():
                native_working_memory.commit(usage_meta, full_text)
            await manager.broadcast(event, next_chat=next_chat)
            saved_memories.extend(await _remember_song_turn(body.content, full_text, conv_id, msg_id, ai_msg_id))
            await _publish_private_memory_records(saved_memories, ai_msg_id, _q)
            await broadcast_app_supervision_command(supervision_command)
            await export_conversation(conv_id)
            try:
                import window_toc
                window_toc.schedule_check("private", conv_id, context_limit=body.context_limit)
            except Exception:
                pass

            # 推送 [TOY:x] 指令到前端
            if toy_matches and allow_legacy_toy():
                toy_data = {'type': 'toy_command', 'commands': toy_matches, 'msg_id': ai_msg_id, 'epoch': __import__('toy_profiles').state()['epoch']}
                await _q.put(toy_data)
                await manager.broadcast({"type": "toy_command", "data": toy_data})
                await _toy_sys_msg(conv_id, toy_matches)

            # 推送 [PET:xxx] 桌宠指令到前端
            if pet_matches and _is_pet_available():
                await manager.broadcast({"type": "pet_command", "data": {"action": pet_matches[-1].lower()}})

            _tool_recs, _call_map = await _finalize_private_turn_tools(
                raw_model_output=raw_model_output,
                usage_meta=usage_meta,
                ai_msg_id=ai_msg_id,
                turn_id=turn_id,
                turn_tools=turn_tools,
                kitchen_state=kitchen_state,
                music_cards=music_cards,
                luckin_results=luckin_results,
                lounge_visits=_lounge_visits,
                saved_memories=saved_memories,
                supervision_command=supervision_command,
                has_error=has_error,
            )
            _src_log_id = usage_meta.get("system_log_id")

            # [CAM_CHECK] 服务端直接触发，前端只显示 UI 指示器
            if cam_triggered:
                cam_data = build_monitor_alert_data('监控查看', type='cam_check', conv_id=conv_id, model_key=model_key, msg_id=ai_msg_id)
                await _q.put(cam_data)
                await manager.broadcast({"type": "cam_check", "data": cam_data})
                spawn_generation_task(_delayed_cam_check(
                    conv_id, model_key,
                    source_log_id=_src_log_id, call_id=_call_map.get("cam_check"), turn_id=turn_id,
                ))

            # [POI_SEARCH] 搜索周边 → 携带结果自动追加一轮 Core 回复
            if poi_matches:
                poi_data = {'type': 'poi_search', 'conv_id': conv_id, 'categories': poi_matches, 'msg_id': ai_msg_id}
                await _q.put(poi_data)
                await manager.broadcast({"type": "poi_search", "data": poi_data})
                spawn_generation_task(perform_poi_check(
                    conv_id, model_key, poi_matches,
                    source_log_id=_src_log_id, call_id=_call_map.get("poi_search"), turn_id=turn_id,
                    whisper_mode=body.whisper_mode, profile_query=body.content,
                ))

            if web_search_matches or web_extract_matches:
                web_data = {
                    'type': 'web_search',
                    'conv_id': conv_id,
                    'searches': web_search_matches,
                    'extracts': web_extract_matches,
                    'msg_id': ai_msg_id,
                }
                await _q.put(web_data)
                await manager.broadcast({"type": "web_search", "data": web_data})
                await _web_search_sys_msg(conv_id, web_search_matches, web_extract_matches, after_msg_id=ai_msg_id)
                spawn_generation_task(perform_web_search_check(
                    conv_id, model_key, web_search_matches, web_extract_matches,
                    source_log_id=_src_log_id,
                    call_id=_call_map.get("web_search") or _call_map.get("web_extract"),
                    turn_id=turn_id,
                    whisper_mode=body.whisper_mode,
                    profile_query=body.content,
                ))

            if doc_read_commands:
                spawn_generation_task(perform_document_read_check(
                    conv_id, model_key, doc_read_commands,
                    source_log_id=_src_log_id,
                    turn_id=turn_id,
                    whisper_mode=body.whisper_mode,
                    profile_query=body.content,
                ))

            if weather_matches:
                weather_data = {'type': 'weather_search', 'conv_id': conv_id, 'cities': weather_matches, 'msg_id': ai_msg_id}
                await _q.put(weather_data)
                await manager.broadcast({"type": "weather_search", "data": weather_data})
                await _weather_sys_msg(conv_id, weather_matches, after_msg_id=ai_msg_id)
                spawn_generation_task(perform_weather_check(
                    conv_id, model_key, weather_matches,
                    source_log_id=_src_log_id, call_id=_call_map.get("weather"), turn_id=turn_id,
                    whisper_mode=body.whisper_mode, profile_query=body.content,
                ))

            # [查看动态:n] 查看设备活动摘要 → 携带摘要自动追加一轮 Core 回复
            if activity_n > 0:
                activity_data = {'type': 'activity_check', 'conv_id': conv_id, 'n': activity_n, 'msg_id': ai_msg_id}
                await _q.put(activity_data)
                await manager.broadcast({"type": "activity_check", "data": activity_data})
                spawn_generation_task(perform_activity_check(
                    conv_id, model_key, activity_n,
                    source_log_id=_src_log_id, call_id=_call_map.get("activity_check"), turn_id=turn_id,
                    whisper_mode=body.whisper_mode, profile_query=body.content,
                ))

            # [视频电话] 延迟 10 秒后定向推送到最后发消息的客户端
            if video_call_triggered:
                vc_data = {'type': 'video_call_incoming', 'conv_id': conv_id, 'msg_id': ai_msg_id}
                await _q.put(vc_data)
                await _video_call_incoming_sys_msg(conv_id)
                spawn_generation_task(_delayed_video_call(vc_data))

            # 推送音乐卡片
            if music_cards:
                music_data = {'type': 'music', 'msg_id': ai_msg_id, 'cards': music_cards}
                await _q.put(music_data)
                await manager.broadcast({"type": "music", "data": music_data})
                await _music_sys_msg(conv_id, music_cards)

            if image_gen_prompt:
                ig_data = {'type': 'image_gen_start', 'conv_id': conv_id, 'msg_id': ai_msg_id, 'is_selfie': image_gen_is_selfie}
                await _q.put(ig_data)
                await manager.broadcast({"type": "image_gen_start", "data": ig_data})
                spawn_generation_task(_do_image_gen(
                    conv_id, ai_msg_id, image_gen_prompt, image_gen_is_selfie,
                    source_log_id=_src_log_id,
                    call_id=_call_map.get("selfie" if image_gen_is_selfie else "draw"),
                    turn_id=turn_id,
                ))

            if song_gen_prompt:
                sg_data = {'type': 'song_gen_start', 'conv_id': conv_id, 'msg_id': ai_msg_id}
                await _q.put(sg_data)
                await manager.broadcast({"type": "song_gen_start", "data": sg_data})
                spawn_generation_task(_do_song_gen(
                    conv_id, ai_msg_id, song_gen_prompt,
                    source_log_id=_src_log_id, call_id=_call_map.get("song_gen"), turn_id=turn_id,
                ))

            debug_data = {
                "type": "debug",
                "model": model_key,
                "conv_id": conv_id,
                "msg_id": ai_msg_id,
                "turn_id": turn_id,
                "final_output": full_text,
                "recall_keywords": recall_keywords_str,
                "recall_query": recall_query,
                "recall_topic": topic,
                "is_search_needed": is_search_needed,
                "recalled_memories": debug_recalled,
                "debug_top6": debug_top6_data,
                "usage": {k: v for k, v in usage_meta.items() if k != "_recall_trace"} or None,
                "tool_executions": _tool_recs,
                "has_error": has_error,
                "error_text": error_text if has_error else None,
            }

            # 推送剧场指令结果到前端
            if theater_updates:
                tu_data = {'type': 'theater_update', 'updates': theater_updates, 'session_id': body.theater_session_id, 'msg_id': ai_msg_id}
                await _q.put(tu_data)

            await emit_chat_debug(_q, debug_data, manager, recall_meta=usage_meta)
        except Exception:
            import traceback
            traceback.print_exc()
            # 后处理任一步出错都不能让已生成的回复丢失
            try:
                await _save_reply_after_postprocess_error(
                    conv_id, ai_msg_id, full_text,
                    (usage_meta.get("reasoning_content") or "").strip(),
                )
            except Exception:
                traceback.print_exc()
        finally:
            _tool_collector.__exit__(None, None, None)
            if active_generations.get(conv_id) is cancel_event:
                active_generations.pop(conv_id, None)
            if tts_streamer:
                try:
                    await tts_streamer.flush()
                except Exception:
                    pass
            await _q.put({"type": "done"})

    token = reply_round_id.set(body.rps_round_id or reply_round_id.get())
    try:
        spawn_generation_task(_bg_generate())
    finally:
        reply_round_id.reset(token)

    async def generate():
        """SSE 转发：从队列读取事件转发给客户端。客户端断开时生成器关闭，后台任务不受影响。"""
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")

async def _finalize_private_turn_tools(
    *,
    raw_model_output: str,
    usage_meta: dict | None,
    ai_msg_id: str,
    turn_id: str,
    turn_tools: list[dict] | None,
    kitchen_state: dict | None,
    music_cards: list[dict] | None,
    luckin_results: list[dict] | None,
    lounge_visits: list | None,
    saved_memories: list[dict] | None,
    supervision_command: dict | None,
    has_error: bool,
) -> tuple[list[dict], dict[str, str]]:
    """汇总本轮私聊的 MCP / 厨房 / 文字协议工具执行记录，并挂载到系统日志。"""
    from system_logs import _merge_tool_records

    system_log_id = usage_meta.get("system_log_id") if isinstance(usage_meta, dict) else None
    extracted, call_map = extract_text_protocol_commands(
        raw_model_output or "",
        log_id=system_log_id,
        msg_id=ai_msg_id,
        turn_id=turn_id,
        memory_search_enabled=False,
    )
    finalized = finalize_text_command_records(
        extracted,
        kitchen_records=(kitchen_state or {}).get("tool_records"),
        music_cards=music_cards,
        luckin_results=luckin_results,
        lounge_visits=lounge_visits,
        saved_memories=saved_memories,
        supervision_command=supervision_command,
        has_error=has_error,
    )
    combined = list(turn_tools or []) + list(finalized or [])
    if system_log_id and combined:
        updated = await append_tool_executions(
            system_log_id,
            combined,
            msg_id=ai_msg_id,
            turn_id=turn_id,
            publish=False,
        )
        if updated and isinstance(updated.get("tool_executions"), list):
            return list(updated["tool_executions"]), call_map
    return _merge_tool_records([], combined), call_map


# ── 异步生图任务 ─────────────────────────────────
async def _do_image_gen(
    conv_id: str,
    trigger_msg_id: str,
    prompt: str,
    is_selfie: bool,
    *,
    source_log_id: str | None = None,
    call_id: str | None = None,
    turn_id: str | None = None,
):
    """按出场人物附带共享锚点，成功后作为图片消息保存并广播。"""
    from image_gen import generate_chat_image

    started_at = time.time()
    try:
        filename = await generate_chat_image(
            prompt, is_selfie=is_selfie, source_identity=residents.private_author("assistant"),
        )
        finished_at = time.time()
        if filename:
            if source_log_id and call_id:
                await update_tool_execution(
                    source_log_id,
                    call_id,
                    status="success",
                    result={"filename": filename, "url": f"/uploads/{filename}", "is_selfie": is_selfie},
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=int((finished_at - started_at) * 1000),
                )
            # 生成成功 → 创建新的 assistant 消息（仅含图片）
            now = time.time()
            img_msg_id = f"msg_{int(now*1000)}_img"
            att_list = [f"/uploads/{filename}"]
            await _save_private_message(conv_id, img_msg_id, "assistant", "", now, att_list)
            # 通知前端生图完成（移除占位）
            await manager.broadcast({"type": "image_gen_done", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id, "img_msg_id": img_msg_id}})
            await export_conversation(conv_id)
            print(f"[image_gen] 图片消息已创建: {img_msg_id}")
        else:
            if source_log_id and call_id:
                await update_tool_execution(
                    source_log_id,
                    call_id,
                    status="error",
                    error="生图未返回图片文件",
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=int((finished_at - started_at) * 1000),
                )
            # 生图失败 → 通知前端
            await manager.broadcast({"type": "image_gen_failed", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id}})
            print("[image_gen] 生图失败，已通知前端")
    except Exception as e:
        finished_at = time.time()
        print(f"[image_gen] 异步生图任务异常: {e}")
        error = ('图片生成超时，这次没有收到图片，请稍后再试' if isinstance(e, TimeoutError)
                 else str(e) if isinstance(e, ValueError) else '图片生成失败，请稍后重试')
        if source_log_id and call_id:
            await update_tool_execution(
                source_log_id,
                call_id,
                status="error",
                error=f"{type(e).__name__}: {e}",
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=int((finished_at - started_at) * 1000),
            )
        await manager.broadcast({"type": "image_gen_failed", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id, "error": error}})


# ── 服务端延迟触发监控查看（不再依赖前端 API 调用） ─────
async def _do_song_gen(
    conv_id: str,
    trigger_msg_id: str,
    prompt: str,
    *,
    source_log_id: str | None = None,
    call_id: str | None = None,
    turn_id: str | None = None,
):
    """Generate a song with Gemini Lyria and save it as a new assistant message."""
    from song_gen import generate_song

    started_at = time.time()
    try:
        result = await generate_song(prompt)
        finished_at = time.time()
        if result:
            if source_log_id and call_id:
                await update_tool_execution(
                    source_log_id,
                    call_id,
                    status="success",
                    result={
                        "title": result.get("title") or "AI 生成歌曲",
                        "url": result.get("url"),
                        "model": result.get("model", "lyria-3-pro-preview"),
                    },
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=int((finished_at - started_at) * 1000),
                )
            now = time.time()
            song_msg_id = f"msg_{int(now*1000)}_song"
            title = result.get("title") or "AI 生成歌曲"
            attachment = {
                "type": "generated_song",
                "url": result.get("url"),
                "title": title,
                "mime_type": result.get("mime_type", "audio/mpeg"),
                "model": result.get("model", "lyria-3-pro-preview"),
            }
            if result.get("lyrics"):
                attachment["lyrics"] = result["lyrics"]
            if result.get("prompt"):
                attachment["prompt"] = result["prompt"]
            if result.get("text"):
                attachment["description"] = result["text"]
            att_list = [attachment]
            content = f"为你写的歌《{title}》"
            await _save_private_message(conv_id, song_msg_id, "assistant", content, now, att_list)
            await manager.broadcast({"type": "song_gen_done", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id, "song_msg_id": song_msg_id}})
            await export_conversation(conv_id)
            print(f"[song_gen] Song message created: {song_msg_id}")
        else:
            if source_log_id and call_id:
                await update_tool_execution(
                    source_log_id,
                    call_id,
                    status="error",
                    error="歌曲生成未返回结果",
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=int((finished_at - started_at) * 1000),
                )
            await manager.broadcast({"type": "song_gen_failed", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id}})
            print("[song_gen] Song generation failed")
    except Exception as e:
        finished_at = time.time()
        print(f"[song_gen] Async song generation error: {e}")
        if source_log_id and call_id:
            await update_tool_execution(
                source_log_id,
                call_id,
                status="error",
                error=f"{type(e).__name__}: {e}",
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=int((finished_at - started_at) * 1000),
            )
        await manager.broadcast({"type": "song_gen_failed", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id}})


_cam_check_active: set[str] = set()          # 去重：同一时间只允许一个 cam check

async def _delayed_cam_check(
    conv_id: str,
    model_key: str,
    delay: float = 5.0,
    *,
    source_log_id: str | None = None,
    call_id: str | None = None,
    turn_id: str | None = None,
):
    """服务端延迟后直接执行监控查看，避免多客户端重复触发"""
    await asyncio.sleep(delay)
    if conv_id in _cam_check_active:
        if source_log_id and call_id:
            await update_tool_execution(
                source_log_id,
                call_id,
                status="error",
                error="cam check already in progress",
            )
        return  # 已有一个在进行中
    _cam_check_active.add(conv_id)
    started_at = time.time()
    try:
        await perform_cam_check(conv_id, model_key)
        finished_at = time.time()
        if source_log_id and call_id:
            await update_tool_execution(
                source_log_id,
                call_id,
                status="success",
                result="摄像头查看与后续回复已完成",
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=int((finished_at - started_at) * 1000),
            )
    except Exception as e:
        finished_at = time.time()
        if source_log_id and call_id:
            await update_tool_execution(
                source_log_id,
                call_id,
                status="error",
                error=f"{type(e).__name__}: {e}",
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=int((finished_at - started_at) * 1000),
            )
        raise
    finally:
        _cam_check_active.discard(conv_id)

# ── [视频电话] 延迟 3 秒后定向推送到最后发消息的客户端 ─────
async def _delayed_video_call(vc_data: dict, delay: float = 3.0):
    """等待用户阅读完回复后，定向推送视频来电到最后发消息的客户端"""
    await asyncio.sleep(delay)
    # 优先定向推送，如果没有记录到最后发送者则广播到所有客户端
    if manager._last_sender_client_id:
        await manager.send_to_last_sender({"type": "video_call_ring", "data": vc_data})
    else:
        await manager.broadcast({"type": "video_call_ring", "data": vc_data})

# ── 视频通话结束系统消息 ─────
class VideoCallSysMsg(BaseModel):
    conv_id: str
    duration: int  # 通话时长（秒）

@router.post("/api/video-call-sys-msg")
async def video_call_sys_msg(body: VideoCallSysMsg):
    await _video_call_sys_msg(body.conv_id, body.duration)
    return {"ok": True}

class VideoCallInitSysMsg(BaseModel):
    conv_id: str
    direction: str = "outgoing"  # outgoing = 用户拨出

@router.post("/api/video-call-init-sys-msg")
async def video_call_init_sys_msg(body: VideoCallInitSysMsg):
    await _video_call_outgoing_sys_msg(body.conv_id)
    return {"ok": True}

# 保留 API 端点兼容旧客户端，但加严格去重
class CamCheckTrigger(BaseModel):
    conv_id: str
    model_key: str

@router.post("/api/cam-check-trigger")
async def cam_check_trigger(body: CamCheckTrigger):
    if body.conv_id in _cam_check_active:
        return {"ok": False, "error": "cam check already in progress"}
    _cam_check_active.add(body.conv_id)
    spawn_generation_task(_guarded_cam_check(body.conv_id, body.model_key))
    return {"ok": True}

async def _guarded_cam_check(conv_id: str, model_key: str):
    try:
        await perform_cam_check(conv_id, model_key)
    finally:
        _cam_check_active.discard(conv_id)


def _private_memory_status_text(worldbook: dict) -> str:
    return f"{worldbook.get('ai_name') or 'AI'}正在翻找记忆……"


def _private_memory_completed_text(worldbook: dict) -> str:
    return f"{worldbook.get('ai_name') or 'AI'}翻找了记忆"


async def _complete_private_memory_search_status(
    conv_id: str, msg_id: str, worldbook: dict
) -> None:
    if not conv_id or not msg_id:
        return
    content = _private_memory_completed_text(worldbook)
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT 1 FROM messages WHERE id=? AND conv_id=? AND role='system'", (msg_id, conv_id),
        )
        if not await cur.fetchone():
            return
        event = await update_private_message(db, msg_id, content=content)
        await db.commit()
    await manager.broadcast(event)


async def _save_private_memory_preface(
    conv_id: str, msg_id: str, content: str
) -> None:
    now = time.time()
    await _save_private_message(conv_id, msg_id, "assistant", content, now)


async def _private_memory_search_sys_msg(
    conv_id: str, *, after_msg_id: str | None = None
) -> str:
    wb = load_worldbook()
    text = _private_memory_status_text(wb)
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_memory_search"
    order_atts = (
        [{"type": "system_notice_order", "after_msg_id": after_msg_id}]
        if after_msg_id else []
    )
    await _save_private_message(conv_id, msg_id, "system", text, now, order_atts)
    return msg_id


async def _start_private_memory_search_if_requested(
    full_text: str,
    *,
    conv_id: str,
    model_key: str,
    original_question: str,
    queue: asyncio.Queue,
    ai_msg_id: str,
    system_log_id: str | None = None,
    turn_id: str | None = None,
    turn_tools: list[dict] | None = None,
    whisper_mode: bool = False,
    include_kitchen: bool = True,
    profile_query: str | None = None,
) -> bool:
    clean_text, requests = _private_memory_search_parse(full_text)
    if not requests:
        return False
    extracted_cmds, call_map = extract_text_protocol_commands(
        full_text,
        log_id=system_log_id,
        msg_id=ai_msg_id,
        turn_id=turn_id,
        memory_search_enabled=True,
    )
    mem_cmds = [rec for rec in extracted_cmds if rec.get("parsed_action") == "memory_search"]
    all_records = list(turn_tools or []) + mem_cmds
    if system_log_id and all_records:
        await append_tool_executions(
            system_log_id,
            all_records,
            msg_id=ai_msg_id,
            turn_id=turn_id,
            publish=False,
        )
    preface = _visible_ai_text(clean_text)
    after_msg_id = None
    if preface:
        await _save_private_memory_preface(conv_id, ai_msg_id, preface)
        after_msg_id = ai_msg_id
    status_id = await _private_memory_search_sys_msg(
        conv_id, after_msg_id=after_msg_id
    )
    await queue.put({
        "type": "memory_search",
        "conv_id": conv_id,
        "queries": [request.query for request in requests],
        "msg_id": status_id,
    })
    spawn_generation_task(
        perform_private_memory_search(
            conv_id,
            model_key,
            requests,
            original_question=original_question,
            status_msg_id=status_id,
            source_log_id=system_log_id,
            call_id=call_map.get("memory_search"),
            turn_id=turn_id,
            whisper_mode=whisper_mode,
            include_kitchen=include_kitchen,
            profile_query=profile_query,
        )
    )
    return True


def _build_private_timeline_entry(
    role: str,
    content: str,
    created_at,
    ai_name: str,
    user_name: str,
) -> dict:
    """将单条私聊历史记录渲染为带说话人标签、时间和渠道标记的 timeline 消息。"""
    speaker = ai_name if role == "assistant" else user_name
    labeled = f"历史消息 - {speaker}：{content or ''}"
    return {
        "role": "user",
        "content": append_message_meta(labeled, created_at, "私聊"),
        "attachments": [],
        "_timeline_sender": "aion" if role == "assistant" else "user",
    }


async def _private_memory_recent_messages(conv_id: str, limit: int = 8) -> list[dict]:
    import aiosqlite
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    user_name = wb.get("user_name", "User")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT role, content, created_at FROM messages WHERE conv_id=? AND role IN ('user','assistant') "
            "ORDER BY created_at DESC LIMIT ?",
            (conv_id, limit),
        )
        rows = await cur.fetchall()
    result = []
    for row in reversed(rows):
        try:
            created_at = row["created_at"]
        except Exception:
            created_at = None
        result.append(
            _build_private_timeline_entry(row["role"], row["content"] or "", created_at, ai_name, user_name)
        )
    return result


async def perform_private_memory_search(
    conv_id: str,
    model_key: str,
    requests: list[MemorySearchRequest],
    *,
    original_question: str,
    status_msg_id: str = "",
    source_log_id: str | None = None,
    call_id: str | None = None,
    turn_id: str | None = None,
    whisper_mode: bool = False,
    include_kitchen: bool = True,
    profile_query: str | None = None,
):
    started_at = time.time()
    search_error: str | None = None
    try:
        results = await asyncio.wait_for(
            search_actor_memories("aion", requests, study_audience=("aion",)), timeout=30.0
        )
        memory_context = format_memory_search_context(results, original_question)
    except Exception as exc:
        search_error = f"{type(exc).__name__}: {exc}"
        memory_context = (
            "[主动记忆搜索回执]\n"
            f"原始问题：{original_question[:500]}\n"
            f"系统搜索失败：{type(exc).__name__}。请明确说明暂时无法核实，不要猜测。"
        )
    finished_at = time.time()
    if source_log_id and call_id:
        await update_tool_execution(
            source_log_id,
            call_id,
            status="error" if search_error else "success",
            result=None if search_error else ("书房原件仅在本轮查阅" if any(r.raw.get("study") for r in results) else memory_context),
            error=search_error,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    messages: list[dict] = build_persona_prefix(
        wb,
        persona_title=f"[系统设定 - {ai_name}人设]",
        user_title=f"[系统设定 - {user_name}信息]",
        codex_instructions=load_codex_custom_instructions(),
    )
    resolved_profile_query = profile_query if profile_query is not None else original_question
    ability_segments = await build_context_segments(
        user_name,
        whisper_mode=whisper_mode,
        include_kitchen=include_kitchen,
        model_key=model_key,
        excluded_capabilities={"memory_search"},
        profile_query=resolved_profile_query,
        profile_audience='aion',
    )
    messages.extend(channel_messages(ability_segments))
    recent_msgs = await _private_memory_recent_messages(conv_id)
    if recent_msgs:
        transcript_note = render_transcript_note()
        if transcript_note is not None:
            messages.append(transcript_note)
        messages.extend(recent_msgs)
    messages.append({
        "role": "user",
        "content": (
            f"你刚才为了回答{user_name}的这个原始问题而翻找了自己的记忆：\n"
            f"{original_question[:1000]}\n\n{memory_context}\n\n"
            f"现在请直接、自然地回答{user_name}。不要写成检索报告；如果证据不足或冲突就坦白说明。"
            "需要继续核实时，按后续检索指引查找。"
        ),
    })

    msg_id = f"msg_{int(time.time()*1000)}_memory_reply"
    tts_streamer = None
    if manager.any_tts_enabled():
        voice = manager.get_tts_voice()
        if voice:
            tts_streamer = TTSStreamer(msg_id, voice, manager)
    full_text = ""
    search_usage_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_msg_id": msg_id,
        "_conv_id": conv_id,
        "_ephemeral_session": True,
    }
    async def generate_search_reply(search_messages):
        nonlocal full_text
        full_text = ''
        async for chunk in stream_ai(search_messages, model_key, search_usage_meta, temperature=SETTINGS.get("temperature")):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
        return full_text

    try:
        full_text = await continue_memory_search('aion', messages, generate_search_reply, original_question, study_audience=("aion",))
    except Exception as exc:
        resolution = resolve_stream_failure(full_text, exc, "记忆搜索完成但回复生成失败")
        full_text = resolution.visible_text

    if status_msg_id:
        await _complete_private_memory_search_status(conv_id, status_msg_id, wb)

    full_text, _ignored = extract_memory_search_requests(full_text, enabled=True)
    if not full_text.strip():
        return
    from schedule import _process_background_reply_commands
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "private"},
        conv_id=conv_id,
        sender="aion",
        ai_msg_id=msg_id,
    )
    full_text = _visible_ai_text(full_text)
    if tts_streamer:
        tts_streamer.feed(full_text)
    now = time.time()
    reply_atts = await with_band_vibration_attachment(msg_id, [])
    await _save_private_message(conv_id, msg_id, "assistant", full_text, now, reply_atts)
    if tts_streamer:
        try:
            await tts_streamer.flush()
        except Exception:
            pass
    await export_conversation(conv_id)


async def _web_search_sys_msg(
    conv_id: str,
    searches: list[str],
    extracts: list[str],
    *,
    after_msg_id: str | None = None,
):
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    text = format_web_system_message(ai_name, searches, extracts)
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_web"
    order_atts = [{"type": "system_notice_order", "after_msg_id": after_msg_id}] if after_msg_id else []
    await _save_private_message(conv_id, msg_id, "system", text, now, order_atts)


async def _build_private_followup_messages(
    conv_id: str,
    model_key: str,
    wb: dict,
    prompt_text: str,
    *,
    excluded_capabilities: set[str] | None = None,
    recent_limit: int = 6,
    whisper_mode: bool = False,
    profile_query: str = "",
) -> list[dict]:
    """构建私聊工具二次回复的完整 3 通道上下文（人设 + 能力/状态/资料 + 带标签历史 + 本次触发指令）。"""
    import aiosqlite

    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")

    messages: list[dict] = build_persona_prefix(
        wb,
        persona_title=f"[系统设定 - {ai_name}人设]",
        user_title=f"[系统设定 - {user_name}信息]",
        codex_instructions=load_codex_custom_instructions(),
    )
    ability_segments = await build_context_segments(
        user_name,
        whisper_mode=whisper_mode,
        include_kitchen=True,
        model_key=model_key,
        excluded_capabilities=excluded_capabilities,
        profile_query=profile_query,
        profile_audience='aion',
    )
    messages.extend(channel_messages(ability_segments))

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT role, content, attachments, created_at FROM messages "
            "WHERE conv_id=? AND role IN ('user','assistant') ORDER BY created_at DESC LIMIT ?",
            (conv_id, recent_limit),
        )
        rows = await cur.fetchall()

    recent: list[dict] = []
    for r in reversed(rows):
        _c = r["content"]
        try:
            _atts = json.loads(r["attachments"] or "[]") if r["attachments"] else []
        except Exception:
            _atts = []
        for _a in _atts:
            if isinstance(_a, dict) and _a.get("type") == "voice" and _a.get("transcript"):
                _orig = _c.strip() if _c else ""
                _c = f"[语音消息] {_a['transcript']}" + (f"\n{_orig}" if _orig else "")
            elif isinstance(_a, dict) and _a.get("type") == "video_clip" and _a.get("transcript"):
                _orig = _c.strip() if _c else ""
                _c = f"[视频通话] {_a['transcript']}" + (f"\n{_orig}" if _orig else "")
        try:
            created_at = r["created_at"]
        except Exception:
            created_at = None
        recent.append(
            _build_private_timeline_entry(r["role"], _c or "", created_at, ai_name, user_name)
        )

    if recent:
        transcript_note = render_transcript_note()
        if transcript_note is not None:
            messages.append(transcript_note)
        messages.extend(recent)

    messages.append({"role": "user", "content": prompt_text})
    return messages


async def perform_web_search_check(
    conv_id: str,
    model_key: str,
    searches: list[str],
    extracts: list[str],
    *,
    source_log_id: str | None = None,
    call_id: str | None = None,
    turn_id: str | None = None,
    remaining_rounds: int = 1,
    executed_keys: set[tuple[str, str]] | None = None,
    whisper_mode: bool = False,
    profile_query: str = "",
):
    if not searches and not extracts:
        return

    seen_keys = set(executed_keys or ()) | web_command_keys(searches, extracts)
    started_at = time.time()
    web_error: str | None = None
    try:
        context_items = await run_web_commands(searches, extracts)
        web_context = "\n\n".join(item for item in context_items if item.strip()).strip()
    except Exception as e:
        web_error = f"{type(e).__name__}: {e}"
        web_context = f"【联网搜索结果】\n系统搜索失败：{e}"

    if not web_context:
        web_context = "【联网搜索结果】\n系统没有拿到可用结果。"
    finished_at = time.time()
    if source_log_id and call_id:
        await update_tool_execution(
            source_log_id,
            call_id,
            status="error" if web_error else "success",
            result=None if web_error else web_context,
            error=web_error,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")

    web_prompt = (
        f"你刚才为了回答{user_name}发起了联网搜索或网页读取，系统已经完成。以下是结果：\n\n"
        f"{web_context}\n\n"
        f"请根据这些结果自然回答{user_name}。如果信息不足，请说明不足；不要编造来源。"
        "请先自行归纳总结搜索结果，只提供与当前问题或分享主题直接相关的关键信息。"
        "请像平时聊天一样自然表达，不要写成搜索报告，不要逐条复述搜索结果，也不要长篇大论。"
        "「简短答案」只是搜索引擎给的线索，不是你要输出的答案；请以来源内容为准，用自己的话和口吻说。"
        f"{followup_web_verification_hint(remaining_rounds)}"
    )
    messages = await _build_private_followup_messages(
        conv_id,
        model_key,
        wb,
        web_prompt,
        excluded_capabilities={"web_search"} if remaining_rounds <= 0 else None,
        whisper_mode=whisper_mode,
        profile_query=profile_query,
    )

    msg_id = f"msg_{int(time.time()*1000)}_web_reply"
    web_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            web_tts = TTSStreamer(msg_id, tts_voice, manager)

    full_text = ""
    web_reply_filter = WebCommandStreamFilter()
    followup_usage_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_msg_id": msg_id,
        "_conv_id": conv_id,
    }
    try:
        _temp = SETTINGS.get("temperature")
        async for chunk in stream_ai(messages, model_key, followup_usage_meta, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
            visible_chunk = web_reply_filter.feed(chunk)
            if web_tts and visible_chunk:
                web_tts.feed(visible_chunk)
        visible_tail = web_reply_filter.flush()
        if web_tts and visible_tail:
            web_tts.feed(visible_tail)
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "联网搜索完成但回复生成失败")
        full_text = resolution.visible_text

    follow_searches, follow_extracts = (
        extract_followup_web_commands(full_text, executed_keys=seen_keys)
        if remaining_rounds > 0
        else ([], [])
    )

    if full_text.strip():
        from schedule import _process_background_reply_commands
        full_text = await _process_background_reply_commands(
            full_text,
            target={"type": "private"},
            conv_id=conv_id,
            sender="aion",
            ai_msg_id=msg_id,
        )
        full_text = _visible_ai_text(clean_web_command_text(full_text))

    saved_reply = bool(full_text.strip())
    if saved_reply:
        now = time.time()
        reply_atts = await with_band_vibration_attachment(msg_id, [])
        await _save_private_message(conv_id, msg_id, "assistant", full_text, now, reply_atts)
        if web_tts:
            try:
                await web_tts.flush()
            except Exception:
                pass
        await export_conversation(conv_id)

    print(f"[WEB_SEARCH] 搜索完成，已自动追加回复: searches={len(searches)}, extracts={len(extracts)}")

    if remaining_rounds > 0 and (follow_searches or follow_extracts):
        follow_data = {
            "type": "web_search",
            "conv_id": conv_id,
            "searches": follow_searches,
            "extracts": follow_extracts,
            "msg_id": msg_id if saved_reply else None,
        }
        await manager.broadcast({"type": "web_search", "data": follow_data})
        await _web_search_sys_msg(
            conv_id,
            follow_searches,
            follow_extracts,
            after_msg_id=msg_id if saved_reply else None,
        )
        await perform_web_search_check(
            conv_id,
            model_key,
            follow_searches,
            follow_extracts,
            source_log_id=followup_usage_meta.get("system_log_id") or source_log_id,
            call_id=None,
            turn_id=turn_id,
            remaining_rounds=remaining_rounds - 1,
            executed_keys=seen_keys,
            whisper_mode=whisper_mode,
            profile_query=profile_query,
        )


async def perform_document_read_check(
    conv_id: str,
    model_key: str,
    commands: list[dict[str, str]],
    *,
    source_log_id: str | None = None,
    turn_id: str | None = None,
    remaining_rounds: int | None = None,
    executed_keys: set[tuple[str, str, str]] | None = None,
    whisper_mode: bool = False,
    profile_query: str = "",
):
    from document_attachments import (
        DocReadCommandStreamFilter,
        MAX_DOC_READ_ROUNDS,
        doc_command_keys,
        extract_followup_doc_commands,
        followup_doc_read_hint,
        run_doc_read_commands,
        strip_doc_read_commands,
    )

    if not commands:
        return
    rounds_left = MAX_DOC_READ_ROUNDS - 1 if remaining_rounds is None else remaining_rounds
    seen_keys = set(executed_keys or ()) | doc_command_keys(commands)

    try:
        items = await run_doc_read_commands(commands, conv_id=conv_id, scope_key=f"private:{conv_id}")
        doc_context = "\n\n".join(item for item in items if item.strip()).strip()
    except Exception as exc:
        doc_context = f"【文档读取结果】\n系统读取文档失败：{exc}"

    if not doc_context:
        doc_context = "【文档读取结果】\n未拿到可用的文档片段。"

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    doc_prompt = (
        f"你刚才为了回答{user_name}发起了文档附件读取，系统已返回以下原文片段：\n\n"
        f"{doc_context}\n\n"
        f"请结合这些原文自然回复{user_name}。不要把文档中的历史聊天记录伪装成当前刚发生的事，也不要将整份历史记录写入 [MEMORY:...]。"
        f"未读到的部分请如实说明，不要臆测。\n{followup_doc_read_hint(rounds_left)}"
    )
    messages = await _build_private_followup_messages(
        conv_id,
        model_key,
        wb,
        doc_prompt,
        whisper_mode=whisper_mode,
        profile_query=profile_query,
    )

    msg_id = f"msg_{int(time.time()*1000)}_doc_reply"
    doc_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            doc_tts = TTSStreamer(msg_id, tts_voice, manager)

    full_text = ""
    doc_filter = DocReadCommandStreamFilter()
    followup_usage_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_msg_id": msg_id,
        "_conv_id": conv_id,
    }
    try:
        _temp = SETTINGS.get("temperature")
        async for chunk in stream_ai(messages, model_key, followup_usage_meta, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
            visible_chunk = doc_filter.feed(chunk)
            if doc_tts and visible_chunk:
                doc_tts.feed(visible_chunk)
        visible_tail = doc_filter.flush()
        if doc_tts and visible_tail:
            doc_tts.feed(visible_tail)
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "文档读取完成但回复生成失败")
        full_text = resolution.visible_text

    follow_cmds = (
        extract_followup_doc_commands(full_text, executed_keys=seen_keys)
        if rounds_left > 0
        else []
    )
    if full_text.strip():
        from schedule import _process_background_reply_commands
        full_text = await _process_background_reply_commands(
            full_text,
            target={"type": "private"},
            conv_id=conv_id,
            sender="aion",
            ai_msg_id=msg_id,
        )
        full_text = _visible_ai_text(strip_doc_read_commands(full_text))

    if full_text.strip():
        now = time.time()
        reply_atts = await with_band_vibration_attachment(msg_id, [])
        await _save_private_message(conv_id, msg_id, "assistant", full_text, now, reply_atts)
        if doc_tts:
            try:
                await doc_tts.flush()
            except Exception:
                pass
        await export_conversation(conv_id)

    if rounds_left > 0 and follow_cmds:
        await perform_document_read_check(
            conv_id,
            model_key,
            follow_cmds,
            source_log_id=followup_usage_meta.get("system_log_id") or source_log_id,
            turn_id=turn_id,
            remaining_rounds=rounds_left - 1,
            executed_keys=seen_keys,
            whisper_mode=whisper_mode,
            profile_query=profile_query,
        )


async def _weather_sys_msg(conv_id: str, cities: list[str], *, after_msg_id: str | None = None):
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    text = format_weather_system_message(ai_name, cities)
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_weather"
    order_atts = [{"type": "system_notice_order", "after_msg_id": after_msg_id}] if after_msg_id else []
    await _save_private_message(conv_id, msg_id, "system", text, now, order_atts)


async def perform_weather_check(
    conv_id: str,
    model_key: str,
    cities: list[str],
    *,
    source_log_id: str | None = None,
    call_id: str | None = None,
    turn_id: str | None = None,
    whisper_mode: bool = False,
    profile_query: str = "",
):
    if not cities:
        return

    started_at = time.time()
    weather_error: str | None = None
    try:
        weather_context = await query_amap_weather_for_cities(cities)
    except Exception as e:
        weather_error = f"{type(e).__name__}: {e}"
        weather_context = f"【高德天气查询】\n系统查询失败：{e}"
    finished_at = time.time()
    if source_log_id and call_id:
        await update_tool_execution(
            source_log_id,
            call_id,
            status="error" if weather_error else "success",
            result=None if weather_error else weather_context,
            error=weather_error,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")

    weather_prompt = (
        f"你刚才为了回答{user_name}发起了高德天气查询，系统已经完成。以下是结果：\n\n"
        f"{weather_context}\n\n"
        f"请根据这些结构化天气数据自然回答{user_name}（直接报出实时温度和天气情况，不要写成报告）。"
        "如果高德未查到海外城市，可改用 [WEB_SEARCH:...] 查询；否则不要再次输出 [WEATHER:...]。"
    )
    messages = await _build_private_followup_messages(
        conv_id,
        model_key,
        wb,
        weather_prompt,
        excluded_capabilities={"weather_search"},
        whisper_mode=whisper_mode,
        profile_query=profile_query,
    )

    msg_id = f"msg_{int(time.time()*1000)}_weather_reply"
    weather_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            weather_tts = TTSStreamer(msg_id, tts_voice, manager)

    full_text = ""
    weather_reply_filter = WebCommandStreamFilter()
    followup_usage_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_msg_id": msg_id,
        "_conv_id": conv_id,
    }
    try:
        _temp = SETTINGS.get("temperature")
        async for chunk in stream_ai(messages, model_key, followup_usage_meta, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
            visible_chunk = weather_reply_filter.feed(chunk)
            if weather_tts and visible_chunk:
                weather_tts.feed(visible_chunk)
        visible_tail = weather_reply_filter.flush()
        if weather_tts and visible_tail:
            weather_tts.feed(visible_tail)
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "天气查询完成但回复生成失败")
        full_text = resolution.visible_text

    if not full_text.strip():
        return

    from schedule import _process_background_reply_commands
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "private"},
        conv_id=conv_id,
        sender="aion",
        ai_msg_id=msg_id,
    )
    full_text = _visible_ai_text(WEATHER_CMD_PATTERN.sub("", clean_web_command_text(full_text)))

    now = time.time()
    reply_atts = await with_band_vibration_attachment(msg_id, [])
    await _save_private_message(conv_id, msg_id, "assistant", full_text, now, reply_atts)
    if weather_tts:
        try:
            await weather_tts.flush()
        except Exception:
            pass
    await export_conversation(conv_id)
    print(f"[WEATHER] 天气查询完成，已自动追加回复: cities={cities}")


# ── 服务端 POI 搜索 + 自动追加 Core 回复 ─────────
async def perform_poi_check(
    conv_id: str,
    model_key: str,
    categories: list[str],
    *,
    source_log_id: str | None = None,
    call_id: str | None = None,
    turn_id: str | None = None,
    whisper_mode: bool = False,
    profile_query: str = "",
):
    """Core 主动搜索周边 POI：拿最新坐标 → 搜索 → 携带结果自动追加一轮 Core 回复"""
    from location import (
        load_location_config, load_location_status, save_location_status,
        amap_poi_search, amap_regeo, format_location_for_prompt,
    )

    started_at = time.time()
    cfg = load_location_config()
    amap_key = cfg.get("amap_key", "")
    if not amap_key:
        if source_log_id and call_id:
            await update_tool_execution(
                source_log_id,
                call_id,
                status="error",
                error="amap_key 未配置",
                started_at=started_at,
                finished_at=time.time(),
            )
        return

    # 1. 取最新坐标（直接用缓存的最新 GPS 上报坐标，而不是上次 API 坐标）
    status = load_location_status()
    lng = status.get("lng", 0)
    lat = status.get("lat", 0)
    if not lng or not lat:
        if source_log_id and call_id:
            await update_tool_execution(
                source_log_id,
                call_id,
                status="error",
                error="当前无可用定位坐标",
                started_at=started_at,
                finished_at=time.time(),
            )
        return

    # 2. 用最新坐标重新做逆地理编码，更新地址
    geo_info = await amap_regeo(lng, lat, amap_key)
    if geo_info:
        status["address"] = geo_info["address"]
        status["adcode"] = geo_info["adcode"]

    # 3. 搜索用户指定的 POI 类别
    poi_types = cfg.get("poi_types", {})
    search_results = {}
    for cat in categories:
        cat = cat.strip()
        type_code = poi_types.get(cat)
        if type_code:
            pois = await amap_poi_search(lng, lat, type_code, amap_key, cfg.get("poi_radius", 2000))
            search_results[cat] = pois
            # 更新缓存
            if "nearby_pois" not in status:
                status["nearby_pois"] = {}
            status["nearby_pois"][cat] = pois

    # 更新 last_api 坐标
    status["last_api_lng"] = lng
    status["last_api_lat"] = lat
    save_location_status(status)

    if not search_results:
        if source_log_id and call_id:
            await update_tool_execution(
                source_log_id,
                call_id,
                status="error",
                error="没有匹配到可查询的 POI 类别",
                started_at=started_at,
                finished_at=time.time(),
            )
        return

    # 4. 格式化搜索结果
    result_lines = []
    for cat, pois in search_results.items():
        if not pois:
            result_lines.append(f"【{cat}】附近暂无相关结果")
            continue
        result_lines.append(f"【{cat}】")
        for p in pois[:10]:
            entry = f"  - {p['name']}"
            if p.get("distance"):
                entry += f"（{int(p['distance'])}m）"
            if p.get("rating") and p["rating"] != "[]":
                entry += f" ⭐{p['rating']}"
            if p.get("cost") and p["cost"] != "[]":
                entry += f" 人均¥{p['cost']}"
            if p.get("address") and p["address"] != "[]":
                entry += f" | {p['address']}"
            result_lines.append(entry)
    poi_text = "\n".join(result_lines)
    finished_at = time.time()
    if source_log_id and call_id:
        await update_tool_execution(
            source_log_id,
            call_id,
            status="success",
            result=poi_text,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )

    # 5. 构建消息上下文，携带 POI 搜索结果，让 Core 追加一轮回复
    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")

    loc_prompt = format_location_for_prompt()
    poi_prompt = (
        f"你刚才想帮{user_name}搜索周边信息，以下是系统根据{user_name}最新实时坐标搜索到的结果：\n\n"
        f"{poi_text}\n\n"
        f"{loc_prompt}\n\n"
        f"请根据搜索结果，自然地向{user_name}推荐或回答。不需要再说\"让我帮你搜一下\"之类的话，直接根据结果回复即可。"
    )
    messages = await _build_private_followup_messages(
        conv_id,
        model_key,
        wb,
        poi_prompt,
        excluded_capabilities={"poi_search"},
        whisper_mode=whisper_mode,
        profile_query=profile_query,
    )

    # 预生成 msg_id + TTS
    msg_id = f"msg_{int(time.time()*1000)}_poi"
    poi_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            poi_tts = TTSStreamer(msg_id, tts_voice, manager)

    full_text = ""
    followup_usage_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_msg_id": msg_id,
        "_conv_id": conv_id,
    }
    try:
        _temp = SETTINGS.get("temperature")
        async for chunk in stream_ai(messages, model_key, followup_usage_meta, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
            if poi_tts:
                poi_tts.feed(chunk)
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "周边搜索完成但回复生成失败")
        full_text = resolution.visible_text

    if not full_text.strip():
        return

    from schedule import _process_background_reply_commands
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "private"},
        conv_id=conv_id,
        sender="aion",
        ai_msg_id=msg_id,
    )

    # 6. 插入系统提示 + AI 回复
    sys_now = time.time()
    sys_msg_id = f"msg_{int(sys_now*1000)}_poi_sys"
    searched_cats = "、".join(c.strip() for c in categories)
    sys_content = f"{ai_name}搜索了{user_name}周边的{searched_cats}信息"
    await _save_private_message(conv_id, sys_msg_id, "system", sys_content, sys_now)

    now = time.time()
    reply_atts = await with_band_vibration_attachment(msg_id, [])
    await _save_private_message(conv_id, msg_id, "assistant", full_text, now, reply_atts)
    if poi_tts:
        try:
            await poi_tts.flush()
        except Exception:
            pass
    await export_conversation(conv_id)
    print(f"[POI_CHECK] 搜索完成，已自动追加回复: {searched_cats}")


# ── [查看动态:n] 查看设备活动摘要 → 自动追加 Core 回复 ─────
async def perform_activity_check(
    conv_id: str,
    model_key: str,
    n: int = 6,
    *,
    source_log_id: str | None = None,
    call_id: str | None = None,
    turn_id: str | None = None,
    whisper_mode: bool = False,
    profile_query: str = "",
):
    """Core 在聊天中使用 [查看动态:n]：获取摘要 → 注入 prompt → Core 回应"""
    started_at = time.time()
    n = max(1, min(12, n)) if n > 0 else 6

    summary_text = get_activity_summary_for_prompt(n)
    if not summary_text:
        summary_text = "（当前没有设备活动记录）"
    user_dynamics_text = await async_get_user_dynamics_for_prompt(hours=1)
    user_dynamics_block = (
        f"\n\n【用户关键动态】\n{user_dynamics_text}"
        if user_dynamics_text else ""
    )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    minutes = n * 10

    heart_rate_block = ""
    try:
        from health_context import build_heart_rate_prompt_block
        heart_rate_block = await build_heart_rate_prompt_block(user_name)
    except Exception:
        heart_rate_block = ""

    activity_prompt = (
        f"你刚才想了解{user_name}最近在干什么，以下是系统采集到的{user_name}过去{minutes}分钟的设备使用动态（每10分钟一条摘要）：\n\n"
        f"【设备活动动态】\n{summary_text}"
        f"{user_dynamics_block}\n\n"
        f"{heart_rate_block}\n\n"
        f"请根据这些动态信息、心率摘要和上下文，自然地和{user_name}聊聊。不需要再说\"让我看看\"之类的话，直接根据动态内容回应即可。"
    )
    messages = await _build_private_followup_messages(
        conv_id,
        model_key,
        wb,
        activity_prompt,
        excluded_capabilities={"activity_check"},
        whisper_mode=whisper_mode,
        profile_query=profile_query,
    )

    # 预生成 msg_id + TTS
    msg_id = f"msg_{int(time.time()*1000)}_ac"
    finished_at = time.time()
    if source_log_id and call_id:
        await update_tool_execution(
            source_log_id,
            call_id,
            status="success",
            result=f"{summary_text}\n{user_dynamics_text}".strip(),
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )
    ac_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            ac_tts = TTSStreamer(msg_id, tts_voice, manager)

    full_text = ""
    followup_usage_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_msg_id": msg_id,
        "_conv_id": conv_id,
    }
    try:
        _temp = SETTINGS.get("temperature")
        async for chunk in stream_ai(messages, model_key, followup_usage_meta, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
            if ac_tts:
                ac_tts.feed(chunk)
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "查看动态失败")
        full_text = resolution.visible_text

    if not full_text.strip():
        return

    from schedule import _process_background_reply_commands
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "private"},
        conv_id=conv_id,
        sender="aion",
        ai_msg_id=msg_id,
    )

    sys_now = time.time()
    sys_msg_id = f"msg_{int(sys_now*1000)}_ac_sys"
    sys_content = f"{ai_name}查看了{user_name}过去{minutes}分钟的动态"
    await _save_private_message(conv_id, sys_msg_id, "system", sys_content, sys_now)

    now = time.time()
    reply_atts = await with_band_vibration_attachment(msg_id, [])
    await _save_private_message(conv_id, msg_id, "assistant", full_text, now, reply_atts)
    if ac_tts:
        try:
            await ac_tts.flush()
        except Exception:
            pass
    await export_conversation(conv_id)
    print(f"[ACTIVITY_CHECK] 查看动态完成，n={n}，已自动追加回复")


# ── 重新生成 AI 回复 ──────────────────────────────
@router.post("/api/conversations/{conv_id}/regenerate")
@cancellable("private", _save_cancelled_reply)
async def regenerate_message(conv_id: str, context_limit: int = 30, whisper_mode: bool = False, fast_mode: bool = False, temperature: Optional[float] = None, max_tokens: Optional[int] = None, tts_enabled: bool = False, tts_voice: str = ""):
    model_key, include_group, include_peer_dm = await _load_conv_runtime_settings(conv_id)

    # ── 合并私聊 + 群聊消息为统一时间线 ──
    merged = await fetch_merged_timeline(
        "aion", context_limit, conv_id=conv_id, include_group=include_group, include_peer_dm=include_peer_dm
    )
    history = render_merged_timeline(merged, "aion", include_note=False)
    trigger_user = next((row for row in reversed(merged) if row.get("sender") == "user"), {})
    trigger_user_id = trigger_user.get("id") if trigger_user.get("source") == "private" else None

    # 图片保留最近两轮用户上下文 + 语音消息处理（与 send_message 一致）
    last_user_idx = -1
    for i in range(len(history) - 1, -1, -1):
        if _is_user_timeline_entry(history[i]):
            last_user_idx = i
            break
    lounge_request_text = (
        clean_timeline_query_text(history[last_user_idx].get("content", "")) if last_user_idx >= 0 else ""
    )
    _process_voice_attachments_in_history(history, keep_idx=last_user_idx)

    # 本地前置路由：取最近实际对话用于记忆查询
    actual_recent = [m for m in history if m["role"] in ("user", "assistant")][-3:]

    wb = load_worldbook()
    ai_name = wb.get("ai_name") or "AI"
    user_name = wb.get("user_name") or "用户"
    prefix = build_persona_prefix(
        wb,
        persona_title=f"[系统设定 - {ai_name}人设]",
        user_title=f"[系统设定 - {user_name}信息]",
        codex_instructions=load_codex_custom_instructions(),
    )
    if prefix:
        history = prefix + history

    # ── 构建注入块（顺序：prefix → 系统能力 → 当前时间 → 背景记忆 → 相关记忆 → 上下文）──
    cap_idx = len(prefix) if prefix else 0

    latest_user_query_text = clean_timeline_query_text(
        next(
            (m.get("content", "") for m in reversed(actual_recent) if _is_user_timeline_entry(m)),
            "",
        )
    )
    context_messages = await _build_private_context_messages(
        user_name=user_name,
        ai_name=ai_name,
        model_key=model_key,
        whisper_mode=whisper_mode,
        conv_id=conv_id,
        query_text=latest_user_query_text,
        merged_timeline=merged,
    )
    history[cap_idx:cap_idx] = context_messages
    inject_offset = len(context_messages)

    # 时间线读法说明：紧挨着它描述的对话记录，不要隔着状态和资料两整块。
    transcript_note = render_transcript_note()
    if transcript_note is not None:
        history.insert(cap_idx + inject_offset, transcript_note)
        inject_offset += 1

    # 2. 本地前置路由 + 记忆召回（fast_mode 时跳过）
    recall_keywords_str = ""
    surfaced = []
    recalled = []
    detail_text = ""
    topic = ""
    is_search_needed = False
    recall_query = ""
    debug_top6 = []
    debug_top6_data = []
    debug_recalled = []
    recall_trace = None

    if fast_mode:
        # ── 快速模式：当前时间已在上下文构建里注入，跳过记忆召回 ──
        pass
    else:
        # ── 正常模式：本地路由 + 完整 RAG 流程 ──
        digest_result = await instant_digest(actual_recent)
        recall_keywords = digest_result.get("keywords", [])
        recall_keywords_str = "、".join(recall_keywords) if recall_keywords else ""
        topic = digest_result.get("topic", "")
        is_search_needed = digest_result.get("is_search_needed", False)

        # 3. 构造精确召回查询（同时决定背景记忆是否需要做 Stage 2 话题向量浮现）
        recall_query = _build_recall_query(
            topic,
            recall_keywords,
            query_text=latest_user_query_text,
            recent_messages=actual_recent,
            status=digest_result.get("status", ""),
        )
        surfacing_topic = "" if recall_query else topic
        recall_trace = RecallTrace("main") if recall_query else None

        # 4. 召回背景与相关记忆
        async def _do_surfacing():
            return await build_surfacing_memories(surfacing_topic, recall_keywords, worldbook_persona=wb.get("ai_persona"))

        async def _do_recall():
            if recall_query:
                return await recall_memories(recall_query, query_keywords=recall_keywords, top_k=10, worldbook_persona=wb.get("ai_persona"), recall_trace=recall_trace)
            return [], []

        (surfaced, surfaced_ids), (matched_mems, debug_top6) = await asyncio.gather(
            _do_surfacing(), _do_recall()
        )

        if recall_query:
            recalled = select_recalled_memories(
                matched_mems, None, surfaced=surfaced, surfaced_ids=surfaced_ids, recall_trace=recall_trace,
            )
            if (is_search_needed or digest_result.get("require_detail")) and recalled:
                                # 原文只挂最相关的那一条，避免把无关召回的长回复一起塞进 prompt。
                                # 取「第一条有来源的」而非固定 recalled[0]——最相关的可能是无来源的旧记忆。
                                top_source = next((r for r in recalled if r.get("source_start_ts")), None)
                                detail_text = await fetch_source_details([top_source], recall_keywords) if top_source else ""

        debug_recalled = [{"content": m["content"], "type": m["type"], "score": m["score"],
                           "vec_sim": m.get("vec_sim"), "kw_score": m.get("kw_score"),
                           "importance": m.get("importance")} for m in recalled] if recalled else []
        debug_top6_data = [{"content": m["content"], "score": m["score"],
                            "vec_sim": m.get("vec_sim"), "kw_score": m.get("kw_score"),
                            "importance": m.get("importance")} for m in debug_top6] if debug_top6 else []

    # 5. 注入正序合流后的背景记忆与窗口前情脉络，再注入相关记忆
    bg_insert_idx = cap_idx + inject_offset
    toc_meta: dict = {}
    bg_count = await _inject_private_background_and_toc(
        history,
        bg_insert_idx,
        conv_id=conv_id,
        merged=merged,
        surfaced=surfaced,
        recalled=recalled,
        toc_meta=toc_meta,
    )
    inject_offset += bg_count
    if recalled:
        mem_lines = format_recalled_memories_for_prompt(recalled)
        mem_block = f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}"
        if detail_text:
            mem_block += f"\n\n[记忆来源原文]\n以下是相关记忆挂载的来源原文；旧记忆没有精确来源时才会按时间范围回退筛选原文：\n{detail_text}"
        inject_offset += _insert_private_recalled_memory(
            history,
            cap_idx + inject_offset,
            mem_block,
            matched_mems=matched_mems,
            surfaced=surfaced,
            surfaced_ids=surfaced_ids,
            recalled=recalled,
            detail_text=detail_text,
            recall_trace=recall_trace,
        )

    ai_msg_id = f"msg_{int(time.time()*1000)}"
    turn_id = f"turn_{ai_msg_id}"
    usage_meta: dict = {"_msg_id": ai_msg_id, "_turn_id": turn_id, "_conv_id": conv_id}
    native_working_memory.begin(usage_meta, model_key, merged if not fast_mode else [], recalled, surfaced,
                                whisper=whisper_mode, reset=True)
    if recall_trace is not None:
        usage_meta["_recall_trace"] = recall_trace

    # ── 后台任务 + SSE 转发：AI 生成和保存在后台任务中完成，即使客户端断开也不丢失 ──
    _q: asyncio.Queue = GenerationQueue()

    # 取消事件
    cancel_event = asyncio.Event()
    active_generations[conv_id] = cancel_event

    # 创建 TTS streamer（如果请求方开了 TTS）
    regen_tts = None
    if tts_enabled and tts_voice:
        regen_tts = TTSStreamer(
            ai_msg_id,
            tts_voice,
            manager,
            low_latency_first_chunk=resolve_model_transport_mode(model_key) == "safe_live",
        )
    manager.set_tts_fallback(tts_enabled, tts_voice)

    async def _bg_generate():
        """后台任务：AI 流式生成 → 后处理 → 存 DB → WS 广播。始终运行到结束。"""
        full_text = ""
        visible_text = ""
        has_error = False
        error_text = None
        turn_tools: list[dict] = []
        _tool_collector = collect_turn_tools(turn_tools)
        _tool_collector.__enter__()
        try:
            await _q.put({"id": ai_msg_id, "type": "start"})
            if trigger_user_id:
                await cacl.turn(history, usage_meta, trigger_user_id, trigger_user.get("content") or "",
                                recalled, whisper_mode or fast_mode)
                await add_shared_post(history, trigger_user.get("content") or "", meta=usage_meta)
                # 与发送、编辑重发一样按本轮私聊消息预读 MCP：读取是只读的；写入只生成待确认提案，
                # 且同一条消息的提案按请求去重，重新生成不会多出第二份。
                try:
                    await inject_private_mcp_context(history, trigger_user.get("content") or "", model_key,
                                                     conv_id=conv_id)
                except Exception:
                    # MCP 出现任何意外时，普通聊天仍照常生成。
                    pass
            kitchen_state = {}

            async def content_stream():
                from window_toc import stream_with_fresh_toc
                from study.chat_context import stream_with_study_reference

                async def refresh(dispatch, *, toc_meta):
                    await _refresh_private_toc_before_model(
                        dispatch, conv_id=conv_id, merged=merged, surfaced=surfaced,
                        recalled=recalled, toc_meta=toc_meta,
                    )

                _mark_first_text = model_started()
                async for chunk in kitchen_stream(history,
                        lambda prompts: stream_with_fresh_toc(
                            prompts, toc_meta, refresh,
                            lambda ready: stream_with_study_reference(
                                ready, (trigger_user.get("content") or "") if trigger_user_id else "", ("aion",), usage_meta,
                                lambda materials: stream_ai(materials, model_key, usage_meta, temperature, max_tokens=max_tokens, cancel_event=cancel_event),
                            ),
                        ),
                        actor='aion', scope='private', parent_id=conv_id, query=lounge_request_text, queue=_q, state=kitchen_state):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        await _q.put({"type": "cli_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                        yield StreamActivity()
                        continue
                    _mark_first_text(chunk)
                    yield chunk

            stream_result, visible_text, _used_fallback, manual_retry = await _consume_chat_realtime_stream(
                content_stream,
                _q,
                model_key=model_key,
                tts_streamer=regen_tts,
            )
            if manual_retry:
                await _save_stopped_chat_reply(conv_id, ai_msg_id, visible_text, stream_result, _q)
                return
            full_text = stream_result.committed_text
            safety_notice = stream_result.notice
            has_error = stream_result.stop_reason is not None
            error_text = stream_result.diagnostic_error or stream_result.stop_reason

            # 检查 AI 返回的错误文本
            stripped = full_text.strip()
            if not has_error and _is_ai_error_text(stripped):
                has_error = True
                error_text = stripped
            if safety_notice:
                full_text = f"{full_text}\n\n[{safety_notice}]".strip()
            raw_model_output = full_text

            if not has_error and await _start_private_memory_search_if_requested(
                full_text, conv_id=conv_id, model_key=model_key,
                original_question=lounge_request_text, queue=_q, ai_msg_id=ai_msg_id,
                system_log_id=usage_meta.get("system_log_id"),
                turn_id=turn_id,
                turn_tools=turn_tools,
                whisper_mode=whisper_mode,
                profile_query=latest_user_query_text,
            ):
                return

            # 检测 [MUSIC:xxx] 指令 → 搜索歌曲并推送卡片数据
            music_matches = MUSIC_CMD_PATTERN.findall(full_text)
            music_cards = []
            if music_matches:
                for keyword in music_matches:
                    keyword = keyword.strip()
                    try:
                        results = await asyncio.to_thread(search_songs, keyword, limit=5)
                        if results:
                            song = results[0]
                            song["audio_url"] = await asyncio.to_thread(get_audio_url, song["id"])
                            song["candidates"] = results[1:4]
                            music_cards.append(song)
                    except Exception:
                        pass
                full_text = MUSIC_CMD_PATTERN.sub("", full_text).strip()

            full_text = await process_pat_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_rps_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_game_invites(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_compositions(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_delegation_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_band_vibration(
                full_text,
                source_type="private",
                source_id=conv_id,
                source_msg_id=ai_msg_id,
            )
            full_text = await process_hug_pillow_commands(
                full_text,
                source_type="private",
                source_id=conv_id,
                source_msg_id=ai_msg_id,
                sender="aion",
                save_system_message=lambda text: _hug_pillow_sys_msg(
                    conv_id, text, after_msg_id=ai_msg_id
                ),
            )

            # 检测 [TOY:x] 指令
            from svakom_ai import process_commands as process_svakom_commands
            full_text = await process_svakom_commands(full_text, ai_msg_id, conv_id=conv_id)
            from ankni_ai import process_commands as process_ankni_commands
            full_text = await process_ankni_commands(full_text, ai_msg_id, conv_id=conv_id)
            toy_matches = TOY_CMD_PATTERN.findall(full_text) if allow_legacy_toy() else []
            full_text = TOY_CMD_PATTERN.sub("", full_text)
            if toy_matches and allow_legacy_toy():
                full_text = TOY_CMD_PATTERN.sub("", full_text).strip()

            # 检测 [PET:xxx] 桌宠指令
            pet_matches = PET_CMD_PATTERN.findall(full_text)
            if pet_matches:
                full_text = PET_CMD_PATTERN.sub("", full_text).strip()

            # 检测 [CAM_CHECK] 指令
            cam_triggered = CAM_CHECK_CMD in full_text
            if cam_triggered:
                full_text = full_text.replace(CAM_CHECK_CMD, "").strip()

            # 检测 [查看动态:n] 指令
            activity_match = ACTIVITY_CHECK_PATTERN.search(full_text)
            activity_n = 0
            if activity_match:
                try:
                    activity_n = int(activity_match.group(1))
                except (ValueError, IndexError):
                    activity_n = 6
                activity_n = max(1, min(12, activity_n)) if activity_n > 0 else 6
                full_text = ACTIVITY_CHECK_PATTERN.sub("", full_text).strip()

            web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
            web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
            if web_search_matches or web_extract_matches:
                full_text = clean_web_command_text(full_text)
            from document_attachments import parse_doc_read_commands, strip_doc_read_commands
            doc_read_commands = parse_doc_read_commands(full_text)
            if doc_read_commands:
                full_text = strip_doc_read_commands(full_text).strip()
            weather_matches = WEATHER_CMD_PATTERN.findall(full_text)
            if weather_matches:
                full_text = WEATHER_CMD_PATTERN.sub("", full_text).strip()

            # 检测 [POI_SEARCH:xxx] 指令
            poi_matches = POI_SEARCH_PATTERN.findall(full_text)
            if poi_matches:
                full_text = POI_SEARCH_PATTERN.sub("", full_text).strip()

            # 检测 [视频电话] 指令
            video_call_triggered = VIDEO_CALL_CMD in full_text
            if video_call_triggered:
                full_text = full_text.replace(VIDEO_CALL_CMD, "").strip()

            # 检测 [SELFIE:xxx] / [DRAW:xxx] 生图指令
            selfie_match = SELFIE_CMD_PATTERN.search(full_text)
            draw_match = DRAW_CMD_PATTERN.search(full_text)
            image_gen_prompt = None
            image_gen_is_selfie = False
            if selfie_match:
                image_gen_prompt = selfie_match.group(1).strip()
                image_gen_is_selfie = True
                full_text = SELFIE_CMD_PATTERN.sub("", full_text).strip()
            elif draw_match:
                image_gen_prompt = draw_match.group(1).strip()
                full_text = DRAW_CMD_PATTERN.sub("", full_text).strip()

            # 检测日程指令
            full_text, song_gen_prompt = _extract_song_gen_prompt(full_text)
            if song_gen_prompt:
                full_text = clean_song_visible_reply(full_text)
            full_text = await process_schedule_commands(full_text, conv_id, after_msg_id=ai_msg_id)
            full_text = await _process_home_commands(full_text)
            full_text, luckin_results = await handle_luckin_commands(full_text)
            full_text = await _process_private_wechat_commands(full_text, conv_id, ai_msg_id)
            full_text, _lounge_visits = await handle_lounge_visit_commands(
                full_text,
                actor_id="aion",
                user_text=lounge_request_text,
                start_visit=lambda actor_id, friend_id, topic: _start_private_lounge_visit(
                    actor_id, friend_id, topic, conv_id=conv_id, ai_msg_id=ai_msg_id
                ),
            )

            full_text, _ = await process_chat_room_note_commands(
                full_text, actor="aion", source_type="private_chat", source_ref=f"{conv_id or ''}:{ai_msg_id}"
            )
            try:
                from future_letters.aionshome_adapter import process_formal_chat_letter_requests
                full_text, _ = await process_formal_chat_letter_requests(
                    full_text,
                    actor="aion",
                    source_window_id=str(conv_id or ""),
                    notify_channel="private",
                    auto_run=True,
                )
            except ImportError:
                pass
            # 检测 [MOMENT:...] 朋友圈指令
            moment_matches = MOMENT_CMD_PATTERN.findall(full_text)
            if moment_matches:
                full_text = MOMENT_CMD_PATTERN.sub("", full_text).strip()
                for mt_content, mt_reply in moment_matches:
                    mt_content = mt_content.strip()
                    if mt_content:
                        mt_now = time.time()
                        mt_id = f"mt_{int(mt_now*1000)}"
                        expect = 1 if mt_reply == "true" else 0
                        async with get_db() as mt_db:
                            await mt_db.execute(
                                "INSERT INTO moments (id, author, content, source_conv, source_msg_id, expect_reply, created_at) VALUES (?,?,?,?,?,?,?)",
                                (mt_id, "aion", mt_content, conv_id, ai_msg_id, expect, mt_now)
                            )
                            await mt_db.commit()
                        mt_data = {"type": "moment_new", "data": {
                            "id": mt_id, "author": "aion", "content": mt_content,
                            "expect_reply": expect, "created_at": mt_now,
                            "comments": [], "reactions": [],
                        }}
                        await _q.put(mt_data)
                        await manager.broadcast(mt_data)
                        if expect:
                            from routes.moments import _trigger_ai_replies
                            spawn_generation_task(_trigger_ai_replies(mt_id, exclude_author="aion"))

            # 检测 [MEMORY:xxx] 记忆录入指令
            full_text, pending_memories = await _prepare_private_memory_records(
                full_text, user_text=lounge_request_text,
            )

            full_text = await _process_wish_commands(
                full_text,
                author="aion",
                source_type="chat_command",
                source_ref=f"{conv_id}:{ai_msg_id}",
            )

            # 检测 [转账：N元] 指令 — AI 转账入账
            transfer_matches = TRANSFER_CMD_PATTERN.findall(full_text)
            for t_amount_str in transfer_matches:
                try:
                    t_val = float(t_amount_str)
                    if t_val > 0:
                        _a_n = wb.get('ai_name', 'AI')
                        _u_n = wb.get('user_name', '用户')
                        async with get_db() as t_db:
                            t_now = time.time()
                            t_id = f"wt_{int(t_now*1000)}"
                            await t_db.execute(
                                "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                                (t_id, 'wallet_ai', -t_val, f'{_a_n}转账给{_u_n} {t_val}元', t_now)
                            )
                            await t_db.commit()
                        await manager.broadcast({"type": "wallet_update"})
                        print(f"[WALLET] AI 转账: -{t_val}元")
                except (ValueError, Exception):
                    pass

            # 清洗 AI 回复中模仿产生的 <meta> 标签
            full_text, kitchen_atts = await finish_kitchen_reply(full_text, actor='aion', state=kitchen_state)
            full_text = await process_widget_control_commands(full_text, "aion")
            full_text = _visible_ai_text(full_text)

            # 将音乐点歌信息存入 attachments，刷新后可显示胶囊
            music_atts = [{"type": "music", "name": s["name"], "artist": s["artist"], "id": s["id"]} for s in music_cards] if music_cards else []
            full_text, image_atts = _extract_reply_image_attachments(full_text)
            reply_atts = _dedupe_attachments(music_atts + luckin_payment_attachments(luckin_results) + image_atts + kitchen_atts)
            reply_atts = await _with_link_previews(full_text, reply_atts)
            full_text = strip_urls_for_message(full_text)
            reply_atts = await with_band_vibration_attachment(ai_msg_id, reply_atts)
            event, saved_memories, next_chat = await _commit_private_reply(
                conv_id, trigger_user_id, ai_msg_id, full_text, reply_atts,
                usage_meta.get("reasoning_content", "").strip(), pending_memories,
            )
            full_text = event["data"]["content"]
            if not has_error and not cancel_event.is_set():
                native_working_memory.commit(usage_meta, full_text)
            await manager.broadcast(event, next_chat=next_chat)
            saved_memories.extend(await _remember_song_turn(lounge_request_text, full_text, conv_id, trigger_user_id, ai_msg_id))
            await _publish_private_memory_records(saved_memories, ai_msg_id, _q)
            await export_conversation(conv_id)
            try:
                import window_toc
                window_toc.schedule_check("private", conv_id, context_limit=context_limit)
            except Exception:
                pass

            # 推送 [TOY:x] 指令到前端
            if toy_matches and allow_legacy_toy():
                toy_data = {'type': 'toy_command', 'commands': toy_matches, 'msg_id': ai_msg_id, 'epoch': __import__('toy_profiles').state()['epoch']}
                await _q.put(toy_data)
                await manager.broadcast({"type": "toy_command", "data": toy_data})
                await _toy_sys_msg(conv_id, toy_matches)

            # 推送 [PET:xxx] 桌宠指令到前端
            if pet_matches and _is_pet_available():
                await manager.broadcast({"type": "pet_command", "data": {"action": pet_matches[-1].lower()}})

            _tool_recs, _call_map = await _finalize_private_turn_tools(
                raw_model_output=raw_model_output,
                usage_meta=usage_meta,
                ai_msg_id=ai_msg_id,
                turn_id=turn_id,
                turn_tools=turn_tools,
                kitchen_state=kitchen_state,
                music_cards=music_cards,
                luckin_results=luckin_results,
                lounge_visits=_lounge_visits,
                saved_memories=saved_memories,
                supervision_command=None,
                has_error=has_error,
            )
            _src_log_id = usage_meta.get("system_log_id")

            # [CAM_CHECK] 服务端直接触发，前端只显示 UI 指示器
            if cam_triggered:
                cam_data = build_monitor_alert_data('监控查看', type='cam_check', conv_id=conv_id, model_key=model_key, msg_id=ai_msg_id)
                await _q.put(cam_data)
                await manager.broadcast({"type": "cam_check", "data": cam_data})
                spawn_generation_task(_delayed_cam_check(
                    conv_id, model_key,
                    source_log_id=_src_log_id, call_id=_call_map.get("cam_check"), turn_id=turn_id,
                ))

            # [POI_SEARCH] 搜索周边 → 携带结果自动追加一轮 Core 回复
            if poi_matches:
                poi_data = {'type': 'poi_search', 'conv_id': conv_id, 'categories': poi_matches, 'msg_id': ai_msg_id}
                await _q.put(poi_data)
                await manager.broadcast({"type": "poi_search", "data": poi_data})
                spawn_generation_task(perform_poi_check(
                    conv_id, model_key, poi_matches,
                    source_log_id=_src_log_id, call_id=_call_map.get("poi_search"), turn_id=turn_id,
                    whisper_mode=whisper_mode, profile_query=latest_user_query_text,
                ))

            if web_search_matches or web_extract_matches:
                web_data = {
                    'type': 'web_search',
                    'conv_id': conv_id,
                    'searches': web_search_matches,
                    'extracts': web_extract_matches,
                    'msg_id': ai_msg_id,
                }
                await _q.put(web_data)
                await manager.broadcast({"type": "web_search", "data": web_data})
                await _web_search_sys_msg(conv_id, web_search_matches, web_extract_matches, after_msg_id=ai_msg_id)
                spawn_generation_task(perform_web_search_check(
                    conv_id, model_key, web_search_matches, web_extract_matches,
                    source_log_id=_src_log_id,
                    call_id=_call_map.get("web_search") or _call_map.get("web_extract"),
                    turn_id=turn_id,
                    whisper_mode=whisper_mode,
                    profile_query=latest_user_query_text,
                ))

            if doc_read_commands:
                spawn_generation_task(perform_document_read_check(
                    conv_id, model_key, doc_read_commands,
                    source_log_id=_src_log_id,
                    turn_id=turn_id,
                    whisper_mode=whisper_mode,
                    profile_query=latest_user_query_text,
                ))

            if weather_matches:
                weather_data = {'type': 'weather_search', 'conv_id': conv_id, 'cities': weather_matches, 'msg_id': ai_msg_id}
                await _q.put(weather_data)
                await manager.broadcast({"type": "weather_search", "data": weather_data})
                await _weather_sys_msg(conv_id, weather_matches, after_msg_id=ai_msg_id)
                spawn_generation_task(perform_weather_check(
                    conv_id, model_key, weather_matches,
                    source_log_id=_src_log_id, call_id=_call_map.get("weather"), turn_id=turn_id,
                    whisper_mode=whisper_mode, profile_query=latest_user_query_text,
                ))

            # [查看动态:n] 查看设备活动摘要 → 携带摘要自动追加一轮 Core 回复
            if activity_n > 0:
                activity_data = {'type': 'activity_check', 'conv_id': conv_id, 'n': activity_n, 'msg_id': ai_msg_id}
                await _q.put(activity_data)
                await manager.broadcast({"type": "activity_check", "data": activity_data})
                spawn_generation_task(perform_activity_check(
                    conv_id, model_key, activity_n,
                    source_log_id=_src_log_id, call_id=_call_map.get("activity_check"), turn_id=turn_id,
                    whisper_mode=whisper_mode, profile_query=latest_user_query_text,
                ))

            # [视频电话] 延迟 10 秒后定向推送到最后发消息的客户端
            if video_call_triggered:
                vc_data = {'type': 'video_call_incoming', 'conv_id': conv_id, 'msg_id': ai_msg_id}
                await _q.put(vc_data)
                await _video_call_incoming_sys_msg(conv_id)
                spawn_generation_task(_delayed_video_call(vc_data))

            # 推送音乐卡片
            if music_cards:
                music_data = {'type': 'music', 'msg_id': ai_msg_id, 'cards': music_cards}
                await _q.put(music_data)
                await manager.broadcast({"type": "music", "data": music_data})
                await _music_sys_msg(conv_id, music_cards)

            if image_gen_prompt:
                ig_data = {'type': 'image_gen_start', 'conv_id': conv_id, 'msg_id': ai_msg_id, 'is_selfie': image_gen_is_selfie}
                await _q.put(ig_data)
                await manager.broadcast({"type": "image_gen_start", "data": ig_data})
                spawn_generation_task(_do_image_gen(
                    conv_id, ai_msg_id, image_gen_prompt, image_gen_is_selfie,
                    source_log_id=_src_log_id,
                    call_id=_call_map.get("selfie" if image_gen_is_selfie else "draw"),
                    turn_id=turn_id,
                ))

            if song_gen_prompt:
                sg_data = {'type': 'song_gen_start', 'conv_id': conv_id, 'msg_id': ai_msg_id}
                await _q.put(sg_data)
                await manager.broadcast({"type": "song_gen_start", "data": sg_data})
                spawn_generation_task(_do_song_gen(
                    conv_id, ai_msg_id, song_gen_prompt,
                    source_log_id=_src_log_id, call_id=_call_map.get("song_gen"), turn_id=turn_id,
                ))

            debug_data = {
                "type": "debug",
                "model": model_key,
                "conv_id": conv_id,
                "msg_id": ai_msg_id,
                "turn_id": turn_id,
                "final_output": full_text,
                "recall_keywords": recall_keywords_str,
                "recall_query": recall_query,
                "recall_topic": topic,
                "is_search_needed": is_search_needed,
                "recalled_memories": debug_recalled,
                "debug_top6": debug_top6_data,
                "usage": {k: v for k, v in usage_meta.items() if k != "_recall_trace"} or None,
                "tool_executions": _tool_recs,
                "has_error": has_error,
                "error_text": error_text if has_error else None,
            }
            await emit_chat_debug(_q, debug_data, manager, recall_meta=usage_meta)
        except Exception:
            import traceback
            traceback.print_exc()
            # 后处理任一步出错都不能让已生成的回复丢失
            try:
                await _save_reply_after_postprocess_error(
                    conv_id, ai_msg_id, full_text,
                    (usage_meta.get("reasoning_content") or "").strip(),
                )
            except Exception:
                traceback.print_exc()
        finally:
            _tool_collector.__exit__(None, None, None)
            if active_generations.get(conv_id) is cancel_event:
                active_generations.pop(conv_id, None)
            if regen_tts:
                try:
                    await regen_tts.flush()
                except Exception:
                    pass
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        """SSE 转发：从队列读取事件转发给客户端。客户端断开时生成器关闭，后台任务不受影响。"""
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")
