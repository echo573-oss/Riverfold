from collections import Counter

import residents
import resident_scenes as scenes
import resident_runtime
import steward
import resident_memory
import group_turns
import group_room_options
import group_anonymous
import memory_store
from memory_store import (
    CELLAR_EVENT_SOURCE_NAME, ROOM_TABLE, ROOM_SCOPE, cellar_event_source_ids, legacy_source_selection, source_rows,
)
from toy_profiles import allow_legacy as allow_legacy_toy, state as toy_selection_state
"""
聊天室 API 路由：房间 CRUD、发消息(SSE)、AI 互聊、记忆接口
"""

import json, time, asyncio, inspect, random, re, mimetypes
from dataclasses import dataclass, replace
from functools import wraps
from typing import Optional, List, Dict
from pathlib import Path
from datetime import date

import aiosqlite, httpx
import chatroom_image_retry as image_retry
from fastapi import APIRouter, HTTPException, Query, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import config
from config import DEFAULT_MODEL, DATA_DIR, CODEX_UPLOADS_DIR, ALBUM_IMAGES_DIR, MODELS, SETTINGS, get_sentinel_config, resolve_model_key, resolve_model_transport_mode, load_codex_custom_instructions
from database import get_db
from private_messages import insert_private_message
from private_reply import prepare_private_reply
from room_messages import delete_room_message, insert_room_message, update_room_message
from room_reply import prepare_room_reply
from ws import manager
from memory_observability import RecallTrace
import native_working_memory
import cacl
from system_logs import (
    append_tool_executions,
    collect_turn_tools,
    emit_chat_debug,
    room_log_context,
    update_tool_execution,
)
from text_command_logging import (
    extract_text_protocol_commands,
    finalize_text_command_records,
)
from reply_timing import model_started
from generation_control import (cancellable, cancel_generation, generation_status, GenerationQueue, spawn_generation_task, current_generation, has_active_generation)
from cancelled_reply import save_cancelled_replies
from active_window_state import record_chatroom_active
from ai_providers import stream_ai, CLI_STATUS_PREFIX, model_chat_idle_timeout
from kitchen_chat import chat_stream as kitchen_stream, finish_reply as finish_kitchen_reply
from tts import TTSStreamer, synthesize_message_tts_later
from voice_call_context import append_voice_call_runtime_state, consume_voice_call_runtime_block
from message_dedup import build_message_dedupe_key, reserve_message_ingress
from sync_events import append_sync_event, attach_sync_seq, broadcast_synced
from chatroom import (
    send_to_connor, check_connor_online, load_chatroom_config, save_chatroom_config,
    get_chatroom_names, resolve_group_mentioned_speakers, resolve_mentions, member_labels,
    append_intimacy_prompt, append_now_playing_state,
    build_aion_group_context, build_connor_group_context, scene_group_context,
    build_connor_1v1_context, get_main_chat_recent, format_cross_context,
    recall_chatroom_memories, recall_main_chat_memories, save_chatroom_memory,
    digest_chatroom, connor_1v1_on_message, _CONNOR_TIMEOUT_SENTINEL,
    stream_connor_cli,
)
from context_builder import (
    MUSIC_CMD_PATTERN, MOMENT_CMD_PATTERN, MEMORY_CMD_PATTERN,
    ACTIVITY_CHECK_PATTERN, extract_image_command, SONG_CMD_PATTERN,
    POI_SEARCH_PATTERN, TOY_CMD_PATTERN, PET_CMD_PATTERN,
    PRIVATE_WHISPER_CMD_PATTERN, VIDEO_CALL_CMD, META_TAG_PATTERN, strip_tool_commands,
    WISH_CMD_PATTERN,
    append_message_meta,
    build_context_segments,
    render_transcript_note,
)
from context_blocks import (
    CTX_MEMORY,
    CTX_RULES,
    INSTRUCTION_KINDS,
    STATE_KINDS,
    build_persona_prefix,
    context_message,
    insert_context_message,
)
from music_station import record_music_request
from memory import (
    get_embedding, _pack_embedding, memory_kind_for_type, memory_kind_label,
    _memory_time_payload, instant_digest,
)
from memory_write_policy import long_term_promotion_review, resolve_memory_kind
from memory_coverage import mark_covered
from schedule import (
    process_schedule_commands, ALARM_CMD, REMINDER_CMD, MONITOR_CMD,
    SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD, _parse_dt, _is_schedule_time_stale,
)
from music import search_songs, get_audio_url
from camera import cam, CAM_CHECK_CMD
from luckin import handle_luckin_commands, luckin_payment_attachments
from link_preview import build_link_preview_attachments, strip_urls_for_message
from xhs_share import add_shared_post, fill_shared_preview
from song_gen import clean_song_visible_reply
from stream_reply import resolve_stream_failure
from widget_control import process_widget_control_commands
from stream_safety import (
    CHAT_STREAM_POLICY,
    StreamActivity,
    StreamSafetyResult,
    consume_safe_stream,
)
from safe_live_stream import (
    SAFE_LIVE_MAX_VISIBLE_CHARS,
    consume_safe_live_stream,
    KnownCommandStreamFilter,
)
from expressive_voice_markup import VOICE_SPAN
from realtime_stream_transport import consume_realtime_transport
from band_commands import process_band_vibration, with_band_vibration_attachment
from hug_pillow_commands import process_hug_pillow_commands
from capabilities import process_pat_commands
from game_invites import process_game_invites
from compositions import process_compositions
from agent_delegation import process_delegation_commands
from rps import process_rps_commands, notification_message, attach_to_message, validate_send, reply_round_id
from app_supervision_ai import (
    queue_app_supervision_reply_command,
    broadcast_app_supervision_command,
)
from wechat_bridge import (
    dispatch_wechat_message,
    process_wechat_outbound_commands,
    record_wechat_route,
)
from web_search import (
    WEB_EXTRACT_CMD_PATTERN,
    WEB_SEARCH_CMD_PATTERN,
    WebCommandStreamFilter,
    clean_web_command_text,
    extract_followup_web_commands,
    followup_web_verification_hint,
    format_web_system_message,
    is_web_search_available,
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
from capabilities import is_capability_enabled
from mcp_chat import eligible_chatroom_user_request, inject_mcp_context
from intimacy_skill import (
    generation_guard as intimacy_generation_guard,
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

router = APIRouter(prefix="/api/chatroom", tags=["chatroom"])
from routes.peer_dm import router as peer_dm_router

router.include_router(peer_dm_router)


def _chatroom_memory_search_requests(text: str) -> list[MemorySearchRequest]:
    _cleaned, requests = extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )
    return requests


def _chatroom_memory_search_parse(
    text: str,
) -> tuple[str, list[MemorySearchRequest]]:
    return extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )


def _memory_actor_for_speaker(speaker: str) -> str:
    return residents.require_actor(speaker)


def _chatroom_memory_status_text(speaker: str) -> str:
    return f"{_name_for_identity(_memory_actor_for_speaker(speaker))}正在翻找记忆……"


def _chatroom_memory_completed_text(speaker: str) -> str:
    return f"{_name_for_identity(_memory_actor_for_speaker(speaker))}翻找了记忆"


async def _consume_chatroom_stream(
    source,
    queue,
    *,
    chunk_type: str,
    model_key: str = "",
    event_fields: dict | None = None,
) -> StreamSafetyResult:
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()
    fields = event_fields or {}

    async def on_commit(chunk: str) -> None:
        visible = lounge_filter.feed(stream_filter.feed(chunk))
        if visible:
            await queue.put({"type": chunk_type, "content": visible, **fields})

    idle_timeout = model_chat_idle_timeout(model_key)
    policy = replace(CHAT_STREAM_POLICY, idle_timeout=idle_timeout) if idle_timeout is not None else CHAT_STREAM_POLICY
    result = await consume_safe_stream(source, policy, on_commit)
    visible_tail = lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()
    if visible_tail:
        await queue.put({"type": chunk_type, "content": visible_tail, **fields})
    if result.notice:
        await queue.put({
            "type": chunk_type,
            "content": f"\n\n[{result.notice}]",
            **fields,
        })
    return result


async def _consume_safe_chatroom_stream(
    source,
    queue,
    *,
    chunk_type: str,
    model_key: str = "",
    tts_streamer: TTSStreamer | None = None,
    read_private_whispers: bool = False,
    event_fields: dict | None = None,
) -> tuple[StreamSafetyResult, str]:
    visible_text = ""
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()
    display_filter = KnownCommandStreamFilter()
    fields = event_fields or {}

    async def on_commit(chunk: str) -> None:
        nonlocal visible_text
        speech = lounge_filter.feed(stream_filter.feed(chunk))
        visible = display_filter.feed(speech) if read_private_whispers else speech
        if visible:
            visible_text += visible
            await queue.put({"type": chunk_type, "content": visible, **fields})
        if tts_streamer:
            await tts_streamer.feed_async(PRIVATE_WHISPER_CMD_PATTERN.sub(r"\1", speech))

    result = await consume_safe_live_stream(
        source, on_commit, idle_timeout=model_chat_idle_timeout(model_key),
        preserve_private_whispers=read_private_whispers and tts_streamer is not None,
    )
    if result.stop_reason is None:
        visible_tail = lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()
        if visible_tail:
            visible_text += visible_tail
            await queue.put({"type": chunk_type, "content": visible_tail, **fields})
            if tts_streamer:
                await tts_streamer.feed_async(visible_tail)
    return result, visible_text


async def _consume_chatroom_realtime_stream(
    source_factory,
    queue,
    *,
    chunk_type: str,
    model_key: str = "",
    tts_streamer: TTSStreamer | None = None,
    transport_mode: str | None = None,
    read_private_whispers: bool = False,
    sender: str | None = None,
    msg_id: str | None = None,
):
    mode = transport_mode or resolve_model_transport_mode(model_key)
    failed_prefix = ""
    # 每条流事件都带稳定的发言者与消息 ID，前端与生成控制不必靠事件名前缀猜人。
    fields = {"sender": sender, "message_id": msg_id} if sender else {}

    async def checked_source():
        source = source_factory()
        try:
            async for chunk in source:
                # Some providers return errors as text instead of raising.
                detail = _chatroom_provider_error(chunk)
                if detail:
                    raise RuntimeError(detail)
                yield chunk
        except httpx.TimeoutException as exc:
            raise RuntimeError(f"请求超时：{str(exc) or type(exc).__name__}") from exc
        finally:
            if hasattr(source, "aclose"):
                await source.aclose()

    async def safe_consumer(source):
        nonlocal failed_prefix
        result, visible = await _consume_safe_chatroom_stream(
            source,
            queue,
            chunk_type=chunk_type,
            model_key=model_key,
            tts_streamer=tts_streamer,
            read_private_whispers=read_private_whispers,
            event_fields=fields,
        )
        if result.stop_reason:
            failed_prefix = visible
        return result, visible

    async def legacy_consumer(source):
        nonlocal failed_prefix
        result = await _consume_chatroom_stream(source, queue, chunk_type=chunk_type, model_key=model_key,
                                                event_fields=fields)
        if result.stop_reason and result.committed_text:
            failed_prefix = result.committed_text
        return result, ""

    async def reset_visible():
        await queue.put({"type": chunk_type.removesuffix("_chunk") + "_reset", **fields})

    outcome = await consume_realtime_transport(
        mode=mode,
        source_factory=checked_source,
        safe_consumer=safe_consumer,
        legacy_consumer=legacy_consumer,
        reset_visible=reset_visible,
        tts_streamer=tts_streamer,
    )
    if outcome.result.stop_reason or outcome.manual_retry_required:
        if tts_streamer:
            tts_streamer.cancel()
        # The shared retry transport clears failed output. Keep the received
        # prefix here so the chatroom can persist it together with the reason.
        outcome = replace(outcome, result=replace(outcome.result,
            committed_text=outcome.result.committed_text or failed_prefix))
    return outcome


def _chatroom_provider_error(chunk: str) -> str:
    text = str(chunk or "").strip()
    if re.match(r"^\[(?:[^\]\n]*错误|[^\]\n]*error)[^\]\n]*\]", text, re.I):
        return text
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return ""
    if isinstance(payload, dict) and payload.get("error"):
        return text
    return ""


def _done_streaming_response() -> StreamingResponse:
    async def generate():
        if False:
            yield ""

    return StreamingResponse(generate(), media_type="text/event-stream")


def _chatroom_msg_from_row(row) -> dict:
    msg = dict(row)
    try:
        msg["attachments"] = json.loads(msg.get("attachments") or "[]") if msg.get("attachments") else []
    except Exception:
        msg["attachments"] = []
    return msg


def _chatroom_reply_failure_text(sender: str, reason: str | None = None) -> str:
    """Build a short, configured-name notice for a reply that produced no message."""
    label = _name_for_identity(sender)
    detail = str(reason or "").strip()
    lowered = detail.lower()
    if "timeout" in lowered or "timed out" in lowered or "超时" in detail:
        if lowered in {"timeout", "request timeout", "idle_timeout", "total_timeout"}:
            return f"{label} 本次回复超时，请重试。"
        return f"{label} 本次回复超时：{detail}"
    if not detail or lowered in {"empty", "empty_response", "no_content"}:
        return f"{label} 本次没有成功返回回复，请重试。"
    detail = {"transport": "连接中断", "quality": "返回内容异常，回复已停止",
              "length": f"回复达到 {SAFE_LIVE_MAX_VISIBLE_CHARS} 字符上限", "repetition": "检测到持续重复，回复已停止"}.get(lowered, detail)
    return f"{label} 本次回复失败：{detail}"


def _active_anonymous_alias(room_id: str, sender: str) -> str | None:
    """匿名讨论未揭晓时这位居民的代号；不在匿名中或是主人/系统时返回 None。"""
    if not room_id or sender in ("user", "system"):
        return None
    try:
        session = group_anonymous.get_active_session(room_id)
    except Exception:
        return None
    if not session:
        return None
    return str((session.get("aliases") or {}).get(sender) or "匿名成员")


async def _save_chatroom_reply_failure(
    room_id: str,
    sender: str,
    queue: asyncio.Queue,
    reason: str | None = None,
    *,
    partial_text: str = "",
    msg_id: str | None = None,
) -> dict:
    """Keep a failed reply under its AI sender so it can be regenerated, without TTS.

    失败提示本身也写不进去时（库不可用、补读登记失败），照样把失败告诉客户端：message 为空，
    客户端在本地留一条失败提示，回复不会静默停住；撤权与成员变化仍按原规则向上抛出。
    """
    anon_alias = _active_anonymous_alias(room_id, sender)
    if anon_alias:
        # 匿名讨论未揭晓：失败提示也进模型上下文与界面，只写代号，不带真实名字与线路报错细节。
        print(f"[CHATROOM] 匿名讨论中 {sender} 回复失败：{reason}")
        content = f"{anon_alias} 本次没有成功返回回复，请重试。"
    else:
        content = _chatroom_reply_failure_text(sender, reason)
    partial_text = _visible_chatroom_text(KnownCommandStreamFilter().feed(partial_text)).strip()
    if partial_text:
        content = f"{partial_text}\n\n[{content}]"
    try:
        message = await _save_msg(
            room_id,
            sender,
            content,
            msg_id=msg_id,
            attachments=[{"type": "chatroom_reply_failure", "sender": sender}],
            auto_tts=False,
        )
    except residents.IdentityError:
        raise
    except Exception as exc:
        print(f"[CHATROOM] 回复失败提示没有保存：{type(exc).__name__}: {exc}")
        message = None
    await queue.put({"type": f"{residents.stream_prefix(sender)}_failed", "content": content,
                     "message": message, "sender": sender})
    return message


async def _save_chatroom_generation_failure(room_id: str, queue: asyncio.Queue, error=None) -> dict:
    """Persist an unexpected request-level failure and its diagnostic."""
    if isinstance(error, residents.IdentityError):
        return {}
    detail = str(error or "").strip() or (type(error).__name__ if error else "")
    content = f"本次回复失败：{detail}" if detail else "本次回复失败，请重试。"
    try:
        message = await _save_msg(
            room_id,
            "system",
            content,
            attachments=[{"type": "chatroom_reply_failure"}],
            auto_tts=False,
        )
    except residents.IdentityError:
        raise
    except Exception as exc:
        # 与回复失败相同：提示写不进库也要让客户端知道这一轮没有完成。
        print(f"[CHATROOM] 失败提示没有保存：{type(exc).__name__}: {exc}")
        message = None
    await queue.put({"type": "error", "content": content, "message": message})
    return message or {}


def _chatroom_reply_guard(function):
    """Bound prompt preparation too, and let the other participant continue.

    被包装函数的前两个参数是发言居民与房间，关键字 scene 是调用方要回复的房型：房型与成员表不符、
    或发言者此刻不在房内，都在准备上下文之前拒绝（IdentityError 原样抛出，不当作回复失败）。
    """
    @wraps(function)
    async def wrapped(actor, room_id, *args, scene, **kwargs):
        queue = kwargs.get("_q")
        if queue is None:
            queue = next(arg for arg in args if isinstance(arg, asyncio.Queue))
        room_roster = await _room_roster(room_id)
        if room_roster.kind != scene:
            raise residents.IdentityError()
        room_roster.require(actor)
        scope = current_generation()
        previous_ids = set(scope.partials) if scope else set()
        try:
            with room_log_context(room_id):
                async with asyncio.timeout(960):
                    return await function(actor, room_id, *args, scene=scene, **kwargs)
        except residents.IdentityError:
            raise
        except Exception as exc:
            reason = "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else (str(exc) or type(exc).__name__)
            partial = next((p for key, p in reversed(list(scope.partials.items()))
                            if key not in previous_ids and p["sender"] == actor
                            and not p.get("saved")), {}) if scope else {}
            await _save_chatroom_reply_failure(room_id, actor, queue, reason,
                partial_text=partial.get("content", ""), msg_id=partial.get("id"))
            return kwargs.get("digest_result")
    return wrapped


def _dedupe_chatroom_attachments(items: list) -> list:
    seen = set()
    out = []
    for item in items or []:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True) if isinstance(item, dict) else str(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


async def _with_link_previews(content: str, attachments: list | None) -> list:
    att_list = _dedupe_chatroom_attachments(list(attachments or []))
    previews = await build_link_preview_attachments(content, att_list)
    return _dedupe_chatroom_attachments(att_list + previews)

TRANSFER_CMD_PATTERN = re.compile(r'\[转账(?:给([^：:]+?))?[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]')
_STRUCTURED_LINE_RE = re.compile(r"^\s*(```|[-*+]\s+|\d+[.)]\s+|[>|#]|\|)")
ORPHAN_HOME_ARGS_PATTERN = re.compile(
    r'(?im)^\s*[^\n\[]+\|(?:mode|hvac_mode|temperature|temp|fan_mode|fan|swing_mode|swing)\s*=[^\n\]]*\]?\s*$'
)
_AMBIENT_LAST_TRIGGER_BY_ROOM: dict[str, float] = {}
_AMBIENT_GENERATING_ROOMS: set[str] = set()
_AMBIENT_LISTENER_TTL = 18.0
_AMBIENT_ACTIVE_LISTENER: dict = {}


def _normalize_cli_bubble_breaks(text: str, model_key: str | None) -> str:
    """Gemini CLI often returns casual chat paragraphs separated by single LF only."""
    resolved_model = resolve_model_key(model_key or DEFAULT_MODEL)
    if (MODELS.get(resolved_model, {}).get("provider") != "gemini_cli"):
        return text

    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip() or VOICE_SPAN.search(normalized):
        return text

    lines = [line.strip() for line in normalized.split("\n") if line.strip()]
    if len(lines) < 2:
        return text
    if any(_STRUCTURED_LINE_RE.match(line) for line in lines):
        return text

    return "\n\n".join(lines)


def _visible_chatroom_text(text: str) -> str:
    """Remove local tool protocol tags and malformed HOME remnants from chatroom replies."""
    if not text:
        return ""

    transfers: list[str] = []

    def _hold_transfer(match: re.Match) -> str:
        transfers.append(match.group(0))
        return f"__AION_CHATROOM_TRANSFER_{len(transfers) - 1}__"

    cleaned = TRANSFER_CMD_PATTERN.sub(_hold_transfer, text)
    cleaned = strip_tool_commands(cleaned)
    for pat in (ALARM_CMD, REMINDER_CMD, MONITOR_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD):
        cleaned = pat.sub("", cleaned)
    cleaned = ORPHAN_HOME_ARGS_PATTERN.sub("", cleaned)
    cleaned = META_TAG_PATTERN.sub("", cleaned).strip()

    for idx, transfer in enumerate(transfers):
        cleaned = cleaned.replace(f"__AION_CHATROOM_TRANSFER_{idx}__", transfer)
    return cleaned.strip()


def _chatroom_auto_tts_voice(sender: str) -> str:
    if sender not in ("aion", "connor"):
        return ""
    cfg = load_chatroom_config()
    if not cfg.get("tts_enabled"):
        return ""
    key = "tts_aion_voice" if sender == "aion" else "tts_connor_voice"
    return (cfg.get(key) or "").strip()


# ══════════════════════════════════════════════════
#  语音附件预处理（与 routes/chat.py 相同逻辑）
# ══════════════════════════════════════════════════

def _process_voice_attachments(history: list):
    """转写注入 content；最近一次真人发言的音频保留至下一次真人发言。"""
    # 群聊时间线把 AI 发言也包装成 user；一轮中的另一位 AI 回复不能消耗音频。
    keep_idx = -1
    for i in range(len(history) - 1, -1, -1):
        if history[i].get("_timeline_sender", history[i].get("role")) == "user":
            keep_idx = i
            break

    for i, msg in enumerate(history):
        atts = msg.get("attachments", [])
        if not atts:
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
        if non_media_atts:
            msg["attachments"] = non_media_atts
        else:
            msg.pop("attachments", None)


# ══════════════════════════════════════════════════
#  群聊工具指令处理
# ══════════════════════════════════════════════════

async def _chatroom_sys_msg(room_id: str, text: str, _q: asyncio.Queue | None = None, after_msg_id: str = None):
    """在聊天室中插入系统消息气泡"""
    now = time.time()
    msg_id = f"cm_{time.time_ns()}_sys"
    order_atts = [{"type": "system_model_context"}]
    if after_msg_id:
        order_atts.append({"type": "system_notice_order", "after_msg_id": after_msg_id})
    msg = {"id": msg_id, "room_id": room_id, "sender": "system", "content": text, "created_at": now, "attachments": order_atts}
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await scenes.check_room(db, room_id, "system")
        event = await insert_room_message(db, msg, touch=False)
        await db.commit()
    if _q is not None:
        await _q.put({"type": "system_msg", "message": msg})
    await broadcast_synced(manager, event)
    return msg


async def _append_system_message_attachment(
    room_id: str,
    msg_id: str,
    attachment: dict | None,
) -> dict | None:
    if not room_id or not msg_id or not attachment:
        return None
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            SELECT content, created_at, attachments
            FROM chatroom_messages
            WHERE id=? AND room_id=? AND sender='system'
            """,
            (msg_id, room_id),
        )
        row = await cur.fetchone()
        if not row:
            return None
        try:
            attachments = json.loads(row[2] or "[]")
        except (TypeError, json.JSONDecodeError):
            attachments = []
        if not isinstance(attachments, list):
            attachments = []
        if attachment not in attachments:
            attachments.append(attachment)
        msg = {
            "id": msg_id,
            "room_id": room_id,
            "sender": "system",
            "content": row[0],
            "created_at": row[1],
            "attachments": attachments,
        }
        event = await update_room_message(db, msg, attachments=attachments)
        await db.commit()
    await broadcast_synced(manager, event)
    return msg


async def _complete_chatroom_memory_search_status(
    room_id: str, msg_id: str, speaker: str
) -> None:
    if not room_id or not msg_id:
        return
    content = _chatroom_memory_completed_text(speaker)
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT created_at, attachments FROM chatroom_messages WHERE id=? AND room_id=? AND sender='system'",
            (msg_id, room_id),
        )
        row = await cur.fetchone()
        if not row:
            return
        try:
            attachments = json.loads(row[1] or "[]")
        except (TypeError, json.JSONDecodeError):
            attachments = []
        msg = {
            "id": msg_id,
            "room_id": room_id,
            "sender": "system",
            "content": content,
            "created_at": row[0],
            "attachments": attachments,
        }
        event = await update_room_message(db, msg, content=content)
        await db.commit()
    await broadcast_synced(manager, event)


def _name_for_identity(identity: str) -> str:
    user_name, ai_name, connor_name = get_chatroom_names()
    labels = dict(zip(("user", *residents.LEGACY_IDS), (user_name, ai_name, connor_name)))
    if identity in labels:
        return labels[identity]
    try:
        return residents.DIRECTORY.history(identity).name
    except residents.IdentityError:
        return identity


def _prefix_for_sender(sender: str) -> str:
    if sender in ("aion", "connor"):
        return f"[{_name_for_identity(sender)}] "
    return ""


async def _save_main_memory_from_chatroom(
    room_id: str,
    msg_id: str,
    content: str,
    memory_kind: str = "daily",
    source_ids: list[str] | None = None,
) -> dict:
    """Save an Aion-authored chatroom MEMORY command into the main Aion memory table."""
    mem_now = time.time()
    mem_id = f"mem_{int(mem_now * 1000)}"
    vec = await get_embedding(content)
    # 主库用 type 表示分类；显式录入不再一律当「长期重要」。
    mem_type = {"daily": "daily", "long_term": "important", "friend": "friend"}.get(
        memory_kind, "daily",
    )
    source_json = json.dumps(
        source_ids or [f"chatroom:{msg_id}"], ensure_ascii=False,
    )
    async with get_db() as mem_db:
        await mem_db.execute(
            "INSERT INTO memories "
            "(id, content, type, created_at, source_conv, embedding, keywords, importance, "
            "source_start_ts, source_end_ts, unresolved, source_msg_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mem_id, content, mem_type, mem_now, f"chatroom:{room_id}",
                _pack_embedding(vec) if vec else None, "", 0.5,
                None, None, 0, source_json,
            ),
        )
        await mem_db.commit()
    return {
        "id": mem_id,
        "content": content,
        "type": mem_type,
        "created_at": mem_now,
        "keywords": "",
        "importance": 0.5,
        "source_start_ts": None,
        "source_end_ts": None,
        "source_msg_id": source_json,
        "memory_kind": memory_kind_for_type(mem_type),
        "memory_kind_label": memory_kind_label(mem_type),
    }


def _render_recent_room_messages_for_ai(msgs: list[dict]) -> list[dict]:
    """把聊天室临时上下文渲染为带说话人名字和精确时间 meta 的历史记录。

    这里不要把 Aion/Connor 的历史发言渲染成 assistant 消息，否则模型在监控/动态等
    二次回复里容易把输入误当成多人剧本，继续输出 [Aion]/[Connor] 前缀。
    """
    recent = []
    for m in msgs:
        sender = m.get("sender", "")
        if sender == "system":
            continue
        name = "系统事件" if sender == "system" else _name_for_identity(sender)
        text = f"历史消息 - {name}：{m.get('content') or ''}"
        content = append_message_meta(text, m.get("created_at"), "聊天室")
        recent.append({"role": "user", "content": content, "_timeline_sender": sender or "user"})
    return recent


async def _get_room_type(room_id: str) -> str:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,))
        row = await cur.fetchone()
    return row["type"] if row else ""


async def _room_roster(room_id: str) -> scenes.Roster:
    async with get_db() as db:
        return await scenes.roster(db, room_id)


def _member_labels(audience) -> dict:
    """房内显示名只用于展示与点名消歧，不参与身份判断。"""
    user_name, ai_name, connor_name = get_chatroom_names()
    labels = dict(zip(("user", *residents.LEGACY_IDS), (user_name, ai_name, connor_name)))
    return {key: labels[key] if key in labels else residents.DIRECTORY.history(key).name for key in audience}


async def _get_or_create_aion_private_conv() -> str:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT id FROM conversations ORDER BY updated_at DESC LIMIT 1")
        row = await cur.fetchone()
        if row:
            return row["id"]

        now = time.time()
        conv_id = f"conv_{time.time_ns()}"
        await db.execute(
            "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
            (conv_id, "悄悄话", DEFAULT_MODEL, now, now),
        )
        await db.commit()

    conv = {"id": conv_id, "title": "悄悄话", "model": DEFAULT_MODEL, "created_at": now, "updated_at": now}
    await manager.broadcast({"type": "conv_created", "data": conv})
    return conv_id


async def _send_aion_private_whisper(content: str):
    content = content.strip()
    if not content:
        return

    conv_id = await _get_or_create_aion_private_conv()
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_whisper"
    async with get_db() as db:
        msg = {"id": msg_id, "conv_id": conv_id, "role": "assistant", "content": content, "created_at": now, "attachments": []}
        msg, next_chat = prepare_private_reply(msg)
        event = await insert_private_message(db, msg)
        await db.commit()
    await manager.broadcast(event, next_chat=next_chat)
    return {"target_type": "conversation", "target_id": conv_id}


async def _get_or_create_connor_private_room() -> str:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # 悄悄话只投递到原第二槽自己的单聊，不落到别的居民的单聊里。
        mine = await scenes.direct_room_filter(db, residents.COMPANION)
        cur = await db.execute(
            f"SELECT r.id FROM chatroom_rooms r WHERE {mine} ORDER BY r.updated_at DESC LIMIT 1"
        )
        row = await cur.fetchone()
        if row:
            return row["id"]

        now = time.time()
        room_id = f"cr_{time.time_ns()}"
        connor_name = _name_for_identity("connor")
        title = f"和 {connor_name} 私聊"
        await db.execute(
            "INSERT INTO chatroom_rooms (id, title, type, created_at, updated_at) "
            "VALUES (?,?,?,?,?)",
            (room_id, title, "connor_1v1", now, now),
        )
        await db.commit()

    room = {
        "id": room_id, "title": title, "type": "connor_1v1",
        "aion_persona": "", "connor_persona": "",
        "context_minutes": 30, "ai_chat_rounds": 1,
        "created_at": now, "updated_at": now, "message_count": 0,
    }
    await manager.broadcast({"type": "chatroom_room_created", "data": room})
    return room_id


async def _send_connor_private_whisper(content: str):
    content = content.strip()
    if not content:
        return

    private_room_id = await _get_or_create_connor_private_room()
    # The originating group reply owns playback, preserving its text order.
    await _save_msg(private_room_id, "connor", content, msg_id=f"cm_{time.time_ns()}_w", auto_tts=False)
    return {"target_type": "room", "target_id": private_room_id}


async def _send_private_whisper(who_identity: str, content: str):
    residents.require_actor(who_identity)
    if who_identity == "connor":
        return await _send_connor_private_whisper(content)
    else:
        return await _send_aion_private_whisper(content)


async def _register_explicit_memory_coverage(
    owner_id: str,
    source_ids,
    memory_id: str = "",
) -> None:
    """仅接受目录适配后的覆盖键。"""
    memory_store.coverage_actor(owner_id)
    try:
        async with get_db() as db:
            await mark_covered(db, owner_id, source_ids, memory_id=memory_id, origin="explicit")
            await db.commit()
    except Exception as exc:
        print(f"[CHATROOM_MEMORY] 覆盖登记失败，不影响写入: {type(exc).__name__}")


async def _explicit_memory_source_ids(room_id: str, reply_msg_id: str) -> list[str]:
    """取显式录入这轮对话的来源消息 id。

    显式记忆是对「这一轮」的记录，只挂 AI 回复自己那条不够——digest 生成的
    记忆引用的多是用户消息，两边 id 对不上就判不出重复。这里取
    「触发这轮的用户消息 + AI 回复」，与 digest 的来源集合能够对上。
    """
    source_ids = [f"chatroom:{reply_msg_id}"]
    try:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT id FROM chatroom_messages WHERE room_id=? AND sender='user' "
                "AND created_at < (SELECT created_at FROM chatroom_messages WHERE id=?) "
                "ORDER BY created_at DESC LIMIT 1",
                (room_id, reply_msg_id),
            )
            row = await cur.fetchone()
            if row:
                source_ids.insert(0, f"chatroom:{row['id']}")
    except Exception as exc:
        print(f"[CHATROOM_MEMORY] 取来源消息失败，保留 AI 回复 id: {type(exc).__name__}")
    return source_ids


async def _process_chatroom_commands(
    full_text: str,
    room_id: str,
    who: str,
    msg_id: str,
    _q: asyncio.Queue,
    *,
    user_text: str = "",
    trigger_id: str | None = None,
    rejected_actions: list[str] | None = None,
) -> tuple[str, dict]:
    """处理 AI 回复中的工具指令，执行副作用，返回 (清理后的文本, 触发的后续动作信息)。
    who: 内部身份 aion 或 connor"""
    from ws import manager as ws_manager
    triggered = {}  # 收集需要后续处理的动作
    who_identity = residents.require_actor(who)
    room_roster = await _room_roster(room_id)
    room_roster.require(who_identity)
    room_type = room_roster.kind
    who_label = _name_for_identity(who_identity)
    # 执行前核对收款人。严格调用方收到错误；聊天入口只剔除被拒的指令，另发提示。
    original_transfers = Counter()
    if TRANSFER_CMD_PATTERN.search(full_text):
        labels = _member_labels(room_roster.ids)

        def validate_transfer(match):
            try:
                scenes.transfer_recipient(match.group(1) or "", labels, room_roster.ids, sender=who_identity)
            except scenes.TransferError:
                if rejected_actions is None:
                    raise
                rejected_actions.append("未能确认收款人，这笔转账没有执行。")
                return ""
            original_transfers[match.groups("")] += 1
            return match.group(0)

        full_text = TRANSFER_CMD_PATTERN.sub(validate_transfer, full_text)

    memory_clean_text, memory_requests = _chatroom_memory_search_parse(full_text)
    if memory_requests:
        notice = await _chatroom_sys_msg(
            room_id, _chatroom_memory_status_text(who_identity), _q,
            after_msg_id=msg_id if memory_clean_text.strip() else None,
        )
        triggered["memory_search"] = {
            "requests": memory_requests,
            "original_question": user_text,
            "system_msg_id": notice["id"],
        }
        return memory_clean_text.strip(), triggered

    full_text, supervision_command = await queue_app_supervision_reply_command(
        full_text,
        source_message_id=msg_id,
        role_id=who_identity,
        source_kind="chatroom",
        source_ref=room_id,
    )
    if supervision_command:
        triggered["app_supervision_command"] = supervision_command
        await broadcast_app_supervision_command(supervision_command)

    full_text, _lounge_visits = await handle_lounge_visit_commands(
        full_text,
        actor_id=who_identity,
        user_text=user_text,
        start_visit=lambda actor_id, friend_id, topic: _start_chatroom_lounge_visit(
            actor_id,
            friend_id,
            topic,
            room_id=room_id,
            msg_id=msg_id,
            queue=_q,
        ),
    )
    if _lounge_visits:
        triggered["lounge_visits"] = _lounge_visits

    # ── 群聊悄悄话：只在 group 房间生效，内容投递到各自私聊窗口 ──
    private_whispers = PRIVATE_WHISPER_CMD_PATTERN.findall(full_text)
    if private_whispers:
        full_text = PRIVATE_WHISPER_CMD_PATTERN.sub("", full_text)
        if await _get_room_type(room_id) == "group":
            for whisper_text in private_whispers:
                if not whisper_text.strip():
                    continue
                try:
                    target = await _send_private_whisper(who_identity, whisper_text)
                    triggered["private_whisper_count"] = triggered.get("private_whisper_count", 0) + 1
                    triggered["private_whisper_target"] = target
                    print(f"[CHATROOM_WHISPER] {who_label} -> private: {whisper_text[:80]}")
                except Exception as e:
                    print(f"[CHATROOM_WHISPER] 发送失败: {e}")

    # ── 微信消息：隐藏本地指令，插入系统记录，并交给微信发送出口 ──
    async def _save_wechat_system(system_text: str):
        await _chatroom_sys_msg(room_id, system_text, _q, after_msg_id=msg_id)

    full_text, wechat_messages = await process_wechat_outbound_commands(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        sender=who_identity,
        source_msg_id=msg_id,
        save_system_message=_save_wechat_system,
        send_wechat_message=dispatch_wechat_message,
        record_route=record_wechat_route,
    )
    if wechat_messages:
        triggered["wechat_messages"] = wechat_messages

    async def _save_pat_event(message):
        await _q.put({"type": "system_msg", "message": message})

    full_text = await process_pat_commands(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_rps_commands(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_game_invites(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_compositions(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_delegation_commands(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id,
    )
    from agent_delegation import SHARE_WORK_RE, agent_delegation_mgr
    if SHARE_WORK_RE.search(full_text):
        async with get_db() as db:
            audience = await scenes.roster(db, room_id)
        full_text, work_atts = agent_delegation_mgr.work_attachments(
            full_text, actor=who_identity, message_id=msg_id,
            private=audience.kind == scenes.DIRECT and who_identity in audience.ids,
        )
        if work_atts:
            triggered["delegation_works"] = work_atts
    full_text = await process_band_vibration(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        source_msg_id=msg_id,
        sender=who_identity,
    )
    full_text = await process_hug_pillow_commands(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        source_msg_id=msg_id,
        sender=who_identity,
        sender_name=who_label,
        save_system_message=lambda text: _chatroom_sys_msg(
            room_id, text, _q, after_msg_id=msg_id
        ),
    )

    # ── 点歌 ──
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
        full_text = MUSIC_CMD_PATTERN.sub("", full_text)

    if music_cards:
        parts = [f"《{s['name']}》- {s['artist']}" for s in music_cards]
        await _chatroom_sys_msg(room_id, f"🎵 {who_label}点了一首{' / '.join(parts)}", _q, after_msg_id=msg_id)
        music_data = {"type": "music", "msg_id": msg_id, "cards": music_cards, "autoplay": True}
        triggered["music_cards"] = music_cards
        await _q.put(music_data)
        await ws_manager.broadcast({"type": "music", "data": {**music_data, "source": "chatroom"}})
        for song in music_cards:
            try:
                await record_music_request(
                    song,
                    requester_identity=who_identity,
                    requester_name=who_label,
                    source_type="chatroom",
                    source_id=room_id,
                    source_message_id=msg_id,
                )
            except Exception as exc:
                print(f"[music_station] 聊天室点歌记录失败: {exc}")

    # ── 日程/闹钟（先检测指令生成系统消息，再交给 schedule 模块处理） ──
    for match in ALARM_CMD.finditer(full_text):
        try:
            raw_dt, content = match.group(1), match.group(2)
            dt = _parse_dt(raw_dt)
            if dt and content.strip() and not _is_schedule_time_stale(dt):
                await _chatroom_sys_msg(room_id, f"⏰ 【{who_label}】设定了闹铃：{dt.replace('T', ' ')}，内容：{content.strip()}", _q, after_msg_id=msg_id)
        except Exception:
            pass
    for match in REMINDER_CMD.finditer(full_text):
        try:
            raw_dt, content = match.group(1), match.group(2)
            dt = _parse_dt(raw_dt)
            if dt and content.strip() and not _is_schedule_time_stale(dt):
                await _chatroom_sys_msg(room_id, f"📅 【{who_label}】设定了日程：{dt.replace('T', ' ')}，内容：{content.strip()}", _q, after_msg_id=msg_id)
        except Exception:
            pass
    for match in MONITOR_CMD.finditer(full_text):
        try:
            raw_dt, content = match.group(1), match.group(2)
            dt = _parse_dt(raw_dt)
            if dt and content.strip() and not _is_schedule_time_stale(dt):
                await _chatroom_sys_msg(room_id, f"👀 【{who_label}】设定了监督：{dt.replace('T', ' ')}，内容：{content.strip()}", _q, after_msg_id=msg_id)
        except Exception:
            pass
    full_text = await process_schedule_commands(full_text, None, origin=who_identity, origin_room_id=room_id)

    # ── 智能家居 ──
    from routes.chat import _process_home_commands
    full_text = await _process_home_commands(full_text)

    full_text, luckin_results = await handle_luckin_commands(full_text)
    if luckin_results:
        triggered["luckin_results"] = luckin_results
        luckin_atts = luckin_payment_attachments(luckin_results)
        if luckin_atts:
            triggered["luckin_payment"] = luckin_atts
        if any(item.get("ok") for item in luckin_results):
            await _chatroom_sys_msg(room_id, f"{who_label}创建了瑞幸咖啡订单，等待支付确认", _q, after_msg_id=msg_id)
        else:
            await _chatroom_sys_msg(room_id, f"{who_label}的瑞幸咖啡下单未完成", _q, after_msg_id=msg_id)

    # ── 查岗 ──
    cam_triggered = CAM_CHECK_CMD in full_text
    if cam_triggered:
        full_text = full_text.replace(CAM_CHECK_CMD, "")
        cam_notice = await _chatroom_sys_msg(
            room_id,
            f"📷 {who_label}查看了监控",
            _q,
            after_msg_id=msg_id,
        )
        triggered["cam_check"] = cam_notice["id"]

    # ── 查看动态 ──
    activity_match = ACTIVITY_CHECK_PATTERN.search(full_text)
    if activity_match:
        try:
            activity_n = int(activity_match.group(1))
        except (ValueError, IndexError):
            activity_n = 6
        activity_n = max(1, min(12, activity_n)) if activity_n > 0 else 6
        full_text = ACTIVITY_CHECK_PATTERN.sub("", full_text)
        await _chatroom_sys_msg(room_id, f"📊 {who_label}查看了用户动态", _q, after_msg_id=msg_id)
        triggered["activity"] = activity_n

    # ── 联网搜索 / 网页读取 ──
    web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
    web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
    if web_search_matches or web_extract_matches:
        full_text = clean_web_command_text(full_text)
        await _chatroom_sys_msg(
            room_id,
            format_web_system_message(who_label, web_search_matches, web_extract_matches),
            _q,
            after_msg_id=msg_id,
        )
        triggered["web_search"] = {"searches": web_search_matches, "extracts": web_extract_matches}

    # ── 文档附件按需阅读 ──
    from document_attachments import parse_doc_read_commands, strip_doc_read_commands
    doc_read_commands = parse_doc_read_commands(full_text)
    if doc_read_commands:
        full_text = strip_doc_read_commands(full_text).strip()
        triggered["doc_read"] = doc_read_commands

    # ── 高德天气查询 ──
    weather_matches = WEATHER_CMD_PATTERN.findall(full_text)
    if weather_matches:
        full_text = WEATHER_CMD_PATTERN.sub("", full_text).strip()
        await _chatroom_sys_msg(
            room_id,
            format_weather_system_message(who_label, weather_matches),
            _q,
            after_msg_id=msg_id,
        )
        triggered["weather"] = weather_matches

    # ── ROOM_NOTE (房间笔记静默随手写，不在聊天里剧透) ──
    from rooms import process_chat_room_note_commands
    full_text, _ = await process_chat_room_note_commands(
        full_text,
        actor=who_identity,
        source_type="chatroom",
        source_ref=f"chatroom:{room_id}:{msg_id}",
    )
    try:
        from future_letters.aionshome_adapter import process_formal_chat_letter_requests
        full_text, _ = await process_formal_chat_letter_requests(
            full_text,
            actor=who_identity,
            source_window_id=str(room_id or ""),
            notify_channel="chatroom",
            auto_run=True,
        )
    except ImportError:
        pass
    try:
        from cellar import format_cellar_failure_notices, process_reply_commands
        _cellar_space_type = "chatroom_direct" if await _get_room_type(room_id) == scenes.DIRECT else "chatroom_group"
        full_text, _cellar_results = await process_reply_commands(
            full_text,
            actor_id=who_identity,
            space_type=_cellar_space_type,
            space_id=str(room_id or ""),
            source_msg_id=str(msg_id or ""),
        )
        if _cellar_results:
            triggered["cellar"] = _cellar_results
            _cellar_errs = format_cellar_failure_notices(_cellar_results)
            if _cellar_errs:
                if rejected_actions is not None:
                    rejected_actions.extend(_cellar_errs)
                else:
                    for _ce in _cellar_errs:
                        await _chatroom_sys_msg(room_id, f"🍷 {_ce}", _q, after_msg_id=msg_id)
    except Exception:
        pass

    # ── MOMENT (朋友圈) ──
    moment_matches = MOMENT_CMD_PATTERN.findall(full_text)
    if moment_matches:
        full_text = MOMENT_CMD_PATTERN.sub("", full_text)
        for mt_content, mt_reply in moment_matches:
            mt_content = mt_content.strip()
            if mt_content:
                try:
                    mt_now = time.time()
                    mt_id = f"mt_{int(mt_now*1000)}"
                    # who 是显示名，需要转为内部标识
                    author = who_identity
                    expect = 1 if mt_reply == "true" else 0
                    async with get_db() as mt_db:
                        await mt_db.execute(
                            "INSERT INTO moments (id, author, content, source_conv, source_msg_id, expect_reply, created_at) VALUES (?,?,?,?,?,?,?)",
                            (mt_id, author, mt_content, f"chatroom:{room_id}", msg_id, expect, mt_now)
                        )
                        await mt_db.commit()
                    mt_data = {"type": "moment_new", "data": {
                        "id": mt_id, "author": author, "content": mt_content,
                        "expect_reply": expect, "created_at": mt_now,
                        "comments": [], "reactions": [],
                    }}
                    await _q.put(mt_data)
                    await broadcast_synced(ws_manager, mt_data)
                    if expect:
                        from routes.moments import _trigger_ai_replies
                        spawn_generation_task(_trigger_ai_replies(mt_id, exclude_author=author))
                except Exception as e:
                    print(f"[CHATROOM_MOMENT] 发布失败: {e}")

    # ── MEMORY ──
    memory_matches = MEMORY_CMD_PATTERN.findall(full_text)
    if memory_matches:
        full_text = MEMORY_CMD_PATTERN.sub("", full_text)
        for mem_content in memory_matches:
            mem_content = mem_content.strip()
            if mem_content:
                try:
                    # 显式录入按内容定分类：模型声明的类型优先，否则按内容判定。
                    mem_kind, mem_content = resolve_memory_kind(
                        mem_content, user_text=user_text,
                    )
                    if not mem_content:
                        continue
                    # 回复尚未落库，不能依赖回复时间反查或把并发新消息算进本轮。
                    coverage_owner = memory_store.coverage_key(who_identity)
                    if trigger_id:
                        async with get_db() as db:
                            row = await (await db.execute(
                                "SELECT 1 FROM chatroom_messages WHERE room_id=? AND id=? AND sender='user'",
                                (room_id, trigger_id),
                            )).fetchone()
                        if not row:
                            if rejected_actions is None:
                                raise residents.IdentityError()
                            rejected_actions.append("原消息已失效，这条记忆没有保存。")
                            continue
                        source_ids = [f"chatroom:{trigger_id}", f"chatroom:{msg_id}"]
                    else:
                        source_ids = await _explicit_memory_source_ids(room_id, msg_id)
                    source_json = json.dumps(source_ids, ensure_ascii=False)
                    if who_identity == "aion":
                        mem_data = await _save_main_memory_from_chatroom(
                            room_id, msg_id, mem_content, memory_kind=mem_kind,
                            source_ids=source_ids,
                        )
                        await broadcast_synced(ws_manager, {"type": "memory_added", "data": mem_data})
                        mem_id = mem_data["id"]
                        target_label = f"{who_label}记忆库"
                        # Aion 的显式记忆落在主库，归属主私聊 digest。
                    else:
                        # Connor 的显式记忆始终进入聊天室/Connor 记忆库；群聊中也按 Connor 作用域保存。
                        mem_id = await save_chatroom_memory(
                            room_id=room_id, scope="connor", content=mem_content,
                            keywords="", importance=0.5,
                            memory_kind=mem_kind,
                            source_msg_id=source_json,
                        )
                        target_label = f"{who_label}记忆库"
                    # 登记这轮消息已被覆盖，digest 再次取数时跳过，避免同一段对话被记两遍。
                    await _register_explicit_memory_coverage(
                        coverage_owner, source_ids, mem_id,
                    )
                    triggered.setdefault("saved_memories", []).append({
                        "content": mem_content,
                        "mem_id": mem_id,
                        "memory_kind": mem_kind,
                    })
                    await _chatroom_sys_msg(room_id, f"💾 {who_label}记住了：{mem_content[:50]}", _q, after_msg_id=msg_id)
                    mr_data = {
                        "type": "memory_record",
                        "msg_id": msg_id,
                        "content": mem_content,
                        "mem_id": mem_id,
                        "memory_kind": mem_kind,
                        "store": "main" if who_identity == "aion" else "chatroom",
                    }
                    await _q.put(mr_data)
                    await ws_manager.broadcast({"type": "memory_record", "data": mr_data})
                    print(f"[CHATROOM_MEMORY] {who_label} -> {target_label}: {mem_content[:80]}")
                except residents.IdentityError:
                    raise
                except Exception as e:
                    print(f"[CHATROOM_MEMORY] 录入失败: {e}")

    # ── 许愿池 ──
    wish_matches = WISH_CMD_PATTERN.findall(full_text)
    if wish_matches:
        full_text = WISH_CMD_PATTERN.sub("", full_text)
        try:
            from wish_pool import create_wish
            for wish_content in wish_matches:
                wish_content = wish_content.strip()
                if not wish_content:
                    continue
                await create_wish(
                    author=who_identity,
                    content=wish_content,
                    visibility="shared",
                    origin="chat_command",
                    source_type="chatroom_command",
                    source_ref=f"{room_id}:{msg_id}",
                )
                print(f"[CHATROOM_WISH] {who_label}: {wish_content[:80]}")
        except Exception as e:
            print(f"[CHATROOM_WISH] 许愿失败: {e}")

    # ── POI 搜索 ──
    poi_matches = POI_SEARCH_PATTERN.findall(full_text)
    if poi_matches:
        full_text = POI_SEARCH_PATTERN.sub("", full_text)
        triggered["poi"] = poi_matches

    # ── 玩具 ──
    from svakom_ai import process_commands as process_svakom_commands
    full_text = await process_svakom_commands(full_text, msg_id, room_id=room_id)
    from ankni_ai import process_commands as process_ankni_commands
    full_text = await process_ankni_commands(full_text, msg_id, room_id=room_id)
    toy_matches = TOY_CMD_PATTERN.findall(full_text) if allow_legacy_toy() else []
    full_text = TOY_CMD_PATTERN.sub("", full_text)
    if toy_matches and allow_legacy_toy():
        full_text = TOY_CMD_PATTERN.sub("", full_text)
        triggered["toy_commands"] = toy_matches
        toy_data = {"type": "toy_command", "commands": toy_matches, "msg_id": msg_id, "epoch": toy_selection_state()["epoch"]}
        await _q.put(toy_data)
        await ws_manager.broadcast({"type": "toy_command", "data": toy_data})

    # ── 桌宠 ──
    pet_matches = PET_CMD_PATTERN.findall(full_text)
    if pet_matches:
        full_text = PET_CMD_PATTERN.sub("", full_text)
        await ws_manager.broadcast({"type": "pet_command", "data": {"action": pet_matches[-1].lower()}})

    # ── 钱包转账（AI 侧） ──
    transfer_matches = TRANSFER_CMD_PATTERN.findall(full_text)
    if transfer_matches and Counter(transfer_matches) - original_transfers:
        # 不执行清洗其他指令后才拼出的转账，也不能把它渲染成已到账的卡片。
        if rejected_actions is None:
            raise residents.IdentityError()
        rejected_actions.append("转账内容不完整，本次转账没有执行。")
        full_text = TRANSFER_CMD_PATTERN.sub("", full_text)
        transfer_matches = []
    for _, t_amount_str in transfer_matches:
        try:
            t_val = float(t_amount_str)
            if t_val > 0:
                if who_identity == residents.COMPANION:
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"cwt_{int(t_now*1000)}"
                        await t_db.execute(
                            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                            (t_id, 'connor_wallet_ai', -t_val, f'{who_label}转账给用户 {t_val}元', t_now)
                        )
                        await t_db.commit()
                    await ws_manager.broadcast({"type": "connor_wallet_update"})
                    print(f"[CONNOR_WALLET] {who_label} 转账: -{t_val}元")
                elif who_identity == residents.PRIMARY:
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"wt_{int(t_now*1000)}"
                        await t_db.execute(
                            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                            (t_id, 'wallet_ai', -t_val, f'{who_label}转账给用户 {t_val}元', t_now)
                        )
                        await t_db.commit()
                    await ws_manager.broadcast({"type": "wallet_update"})
                    print(f"[WALLET] {who_label} 转账: -{t_val}元")
        except (ValueError, Exception):
            pass

    # ── 图片生成 ──
    full_text, image_prompt, is_selfie = extract_image_command(full_text)
    if image_prompt:
        triggered["image_gen"] = {"prompt": image_prompt, "is_selfie": is_selfie}

    # ── 视频通话 ──
    song_match = SONG_CMD_PATTERN.search(full_text)
    if song_match:
        song_prompt = None
        if SETTINGS.get("song_gen_enabled", False):
            prompt = song_match.group(1).strip()
            if prompt:
                triggered["song_gen"] = {"prompt": prompt}
                song_prompt = prompt
        full_text = SONG_CMD_PATTERN.sub("", full_text)
        if song_prompt:
            full_text = clean_song_visible_reply(full_text)

    if VIDEO_CALL_CMD in full_text:
        full_text = full_text.replace(VIDEO_CALL_CMD, "")

    # 清理 META 标签
    full_text = META_TAG_PATTERN.sub("", full_text)

    full_text = await process_widget_control_commands(full_text, who_identity)
    visible = _visible_chatroom_text(full_text)
    try:
        from music_presence import record_song_turn
        await record_song_turn(
            user_text,
            visible,
            source_conv=f"chatroom:{room_id}",
            ai_msg_id=msg_id,
        )
    except Exception as exc:
        print(f"[music_presence] 聊天室听歌记录失败: {type(exc).__name__}: {exc}")
    return visible, triggered


async def _process_model_reply(full_text, room_id, sender, msg_id, queue, query_text, msgs, turn_tools):
    """三个聊天回复入口共用。只隔离附属动作失败，不绕开发言和投递校验。"""
    rejected = []
    try:
        with collect_turn_tools(turn_tools):
            text, triggered = await _process_chatroom_commands(
                full_text, room_id, sender, msg_id, queue, user_text=query_text,
                trigger_id=next((m["id"] for m in reversed(msgs) if m.get("sender") == "user" and m.get("id")), None),
                rejected_actions=rejected,
            )
    except residents.IdentityError:
        raise
    except Exception as exc:
        print(f"[CHATROOM] 附属动作处理失败: {type(exc).__name__}")
        text = _visible_chatroom_text(TRANSFER_CMD_PATTERN.sub("", full_text))
        triggered = {}
    for notice in dict.fromkeys(rejected):
        try:
            await _chatroom_sys_msg(room_id, notice, queue, after_msg_id=msg_id if text else None)
        except residents.IdentityError:
            raise
        except Exception as exc:
            print(f"[CHATROOM] 动作提示发送失败: {type(exc).__name__}")
    if rejected:
        triggered["action_rejected"] = True
    return text, triggered


async def _start_chatroom_lounge_visit(
    actor_id: str,
    friend_id: str,
    topic: str,
    *,
    room_id: str,
    msg_id: str,
    queue: asyncio.Queue,
) -> str:
    """Start only an enabled friend owned by the chatroom reply's real actor."""
    from lounge_visit import LoungeVisitCoordinator
    from lounge_visit_reporting import publish_outbound_report
    from lounge_visit_status import (
        create_chatroom_status,
        settle_status,
    )
    from mcp_client import mcp_manager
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
            status_handle, status_event = await create_chatroom_status(
                db,
                room_id,
                actor_name(actor_id),
                friend.display_name,
                msg_id,
            )
        await queue.put({"type": "system_msg", "message": status_event["data"]})
        await broadcast_synced(manager, status_event)
    except Exception:
        status_handle = None

    async def run() -> None:
        with room_log_context(room_id):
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
                    await broadcast_synced(manager, event)
            except Exception:
                pass

    spawn_generation_task(run())
    return friend.id


def _toy_attachments_from_triggered(triggered: dict) -> list[dict]:
    commands = triggered.get("toy_commands") or []
    if not commands:
        return []
    return [{"type": "toy", "commands": commands}]


def _private_whisper_attachments(triggered: dict) -> list[dict]:
    count = triggered.get("private_whisper_count", 0)
    # UI receipt only; no private content or display text enters model history.
    target = triggered.get("private_whisper_target") or {}
    return [{"type": "private_whisper_sent", "count": count, **target}] if count else []


def _music_attachments_from_triggered(triggered: dict) -> list[dict]:
    cards = triggered.get("music_cards") or []
    if not cards:
        return []
    attachments = []
    for song in cards:
        if not isinstance(song, dict):
            continue
        item = {
            "type": "music",
            "id": song.get("id"),
            "name": song.get("name", ""),
            "artist": song.get("artist", ""),
            "album": song.get("album", ""),
            "cover": song.get("cover", ""),
        }
        if song.get("audio_url"):
            item["audio_url"] = song.get("audio_url")
        candidates = []
        for candidate in song.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            candidates.append({
                "id": candidate.get("id"),
                "name": candidate.get("name", ""),
                "artist": candidate.get("artist", ""),
                "album": candidate.get("album", ""),
                "cover": candidate.get("cover", ""),
            })
        if candidates:
            item["candidates"] = candidates
        attachments.append(item)
    return attachments


def _luckin_attachments_from_triggered(triggered: dict) -> list[dict]:
    attachments = triggered.get("luckin_payment") or []
    return [item for item in attachments if isinstance(item, dict)]


# ══════════════════════════════════════════════════
#  群聊工具指令后续动作（异步执行）
# ══════════════════════════════════════════════════

def _followup_tool_ctx(tool_log: dict | None, *actions: str) -> dict | None:
    if not isinstance(tool_log, dict):
        return None
    call_map = tool_log.get("call_map") or {}
    call_id = None
    for act in actions:
        if call_map.get(act):
            call_id = call_map[act]
            break
    source_log_id = tool_log.get("source_log_id")
    turn_id = tool_log.get("turn_id")
    if not source_log_id and not turn_id and not call_id:
        return None
    return {"source_log_id": source_log_id, "call_id": call_id, "turn_id": turn_id}


def _fire_chatroom_followups(triggered: dict, room_id: str, sender: str, model_key: str, trigger_msg_id: str | None = None):
    """根据 _process_chatroom_commands 返回的 triggered dict，启动异步后续任务"""
    tool_log = triggered.get("_tool_log") if isinstance(triggered, dict) else None
    if triggered.get("cam_check"):
        spawn_generation_task(
            _chatroom_cam_check(
                room_id,
                sender,
                model_key,
                system_msg_id=str(triggered["cam_check"]),
                tool_log=_followup_tool_ctx(tool_log, "cam_check"),
            )
        )
    if triggered.get("activity"):
        spawn_generation_task(_chatroom_activity_check(
            room_id, sender, model_key, triggered["activity"],
            tool_log=_followup_tool_ctx(tool_log, "activity_check"),
        ))
    if triggered.get("poi"):
        spawn_generation_task(_chatroom_poi_check(
            room_id, sender, model_key, triggered["poi"],
            tool_log=_followup_tool_ctx(tool_log, "poi_search"),
        ))
    if triggered.get("web_search"):
        spawn_generation_task(_chatroom_web_search(
            room_id, sender, model_key, triggered["web_search"],
            tool_log=_followup_tool_ctx(tool_log, "web_search", "web_extract"),
        ))
    if triggered.get("doc_read"):
        spawn_generation_task(_chatroom_document_read(
            room_id, sender, model_key, triggered["doc_read"],
            tool_log=_followup_tool_ctx(tool_log, "doc_read"),
        ))
    if triggered.get("weather"):
        spawn_generation_task(_chatroom_weather_search(
            room_id, sender, model_key, triggered["weather"],
            tool_log=_followup_tool_ctx(tool_log, "weather"),
        ))
    if triggered.get("memory_search"):
        spawn_generation_task(
            _chatroom_memory_search(
                room_id, sender, model_key, triggered["memory_search"],
                tool_log=_followup_tool_ctx(tool_log, "memory_search"),
            )
        )
    if triggered.get("image_gen"):
        ig = triggered["image_gen"]
        spawn_generation_task(_chatroom_image_gen(
            room_id, sender, ig["prompt"], ig["is_selfie"],
            tool_log=_followup_tool_ctx(tool_log, "selfie" if ig.get("is_selfie") else "draw"),
        ))
    if triggered.get("song_gen"):
        sg = triggered["song_gen"]
        spawn_generation_task(_chatroom_song_gen(
            room_id, sender, sg["prompt"], trigger_msg_id,
            tool_log=_followup_tool_ctx(tool_log, "song_gen"),
        ))


async def _broadcast_chatroom_ai_status(room_id: str, sender: str, text: str):
    await manager.broadcast({
        "type": "chatroom_ai_status",
        "data": {"room_id": room_id, "sender": sender, "text": text},
    })


async def _chatroom_cam_check(
    room_id: str,
    sender: str,
    model_key: str,
    delay: float = 5.0,
    system_msg_id: str = "",
    *,
    tool_log: dict | None = None,
):
    """聊天室版监控查看：播放提示音 → 延迟截图 → AI 追加回复到聊天室"""
    from config import load_worldbook, SETTINGS
    from camera import cam, build_monitor_alert_data

    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    call_id = t_cfg.get("call_id")
    turn_id = t_cfg.get("turn_id")
    started_at = time.time()

    # 播放摄像头调起提示音，给用户反应时间
    await manager.broadcast({
        "type": "monitor_alert",
        "data": build_monitor_alert_data("监控查看"),
    })
    if cam.cfg.get("active_source", "local") != "phone":
        await asyncio.sleep(delay)

    await _broadcast_chatroom_ai_status(room_id, sender, "正在获取监控画面...")

    from camera import acquire_monitor_image, save_monitor_camera_snapshot, save_monitor_screenshot
    image_result = await acquire_monitor_image(
        "ai_cam_check",
        force_pc_screen=True,
    )
    snapshot_attachment = save_monitor_camera_snapshot(
        image_result.camera_jpeg,
        "chatroom_cam_check",
    )
    if system_msg_id:
        if snapshot_attachment:
            await _append_system_message_attachment(
                room_id,
                system_msg_id,
                snapshot_attachment,
            )
    else:
        system_atts = [{"type": "system_model_context"}]
        if snapshot_attachment:
            system_atts.append(snapshot_attachment)
        notice = await _save_msg(
            room_id,
            "system",
            f"📷 {_name_for_identity(sender)}查看了监控",
            attachments=system_atts,
            auto_tts=False,
        )
        system_msg_id = notice["id"]
    jpg_bytes = image_result.jpeg
    frame_source = image_result.source
    fname = None
    if jpg_bytes:
        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = f"cam_check_{ts}_{time.time_ns()}.jpg"
        save_monitor_screenshot(jpg_bytes, fname)

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")

    cam_prompt = (
        f"你刚才想看看{user_name}在干什么，这是系统抓取的实时监控画面。"
        f"画面可能包含摄像头、电脑屏幕和手机屏幕；如果没有摄像头画面，就只根据电脑/手机屏幕内容说明设备使用情况，不要推断身体位置。"
        f"请根据画面内容，自然地描述你看到的情况并和{user_name}互动。"
        f"不需要再说\"让我看看\"之类的话，直接说你看到了什么。"
    )
    if frame_source == "device":
        cam_prompt += "本次没有可用摄像头画面，系统改用电脑屏幕和/或手机屏幕截图。"
    if image_result.no_image_context:
        cam_prompt += image_result.no_image_context

    messages = await _build_chatroom_followup_messages(
        room_id,
        sender,
        model_key,
        wb,
        cam_prompt,
        excluded_capabilities={"cam_check"},
    )
    if fname and messages:
        messages[-1]["attachments"] = [f"/screenshots/{fname}"]

    full_text = ""
    tts_from_model = True
    followup_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_room_log": {"room_id": room_id, "actor": sender},
    }
    if source_log_id and call_id:
        finished_at = time.time()
        await update_tool_execution(
            source_log_id,
            call_id,
            status="success" if (jpg_bytes or image_result.camera_jpeg) else "error",
            result={"source": frame_source, "screenshot": fname} if (jpg_bytes or image_result.camera_jpeg) else None,
            error=None if (jpg_bytes or image_result.camera_jpeg) else (image_result.no_image_context or "未获取到监控画面"),
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )
    with room_log_context(room_id):
        try:
            if sender == "aion":
                _temp = SETTINGS.get("temperature")
                async for chunk in stream_ai(messages, model_key, followup_meta, temperature=_temp):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        await _broadcast_chatroom_ai_status(room_id, sender, chunk[len(CLI_STATUS_PREFIX):])
                        continue
                    full_text += chunk
            else:
                async for chunk in _stream_connor_model(messages, model_key, followup_meta):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        await _broadcast_chatroom_ai_status(room_id, sender, chunk[len(CLI_STATUS_PREFIX):])
                        continue
                    full_text += chunk
        except Exception as e:
            resolution = resolve_stream_failure(full_text, e, "监控查看失败")
            full_text = resolution.visible_text
            tts_from_model = resolution.had_partial_text

        if not full_text.strip():
            await _save_msg(room_id, "system", "监控画面已获取，但模型没有返回分析结果。", auto_tts=False)
            return

        from schedule import _process_background_reply_commands
        reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
        full_text = await _process_background_reply_commands(
            full_text,
            target={"type": "chatroom", "room_id": room_id},
            conv_id=None,
            sender=sender,
            ai_msg_id=reply_msg_id,
        )
    full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(full_text), model_key)
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model)
    print(f"[CHATROOM_CAM_CHECK] {sender} 查看监控完成, room={room_id}")


async def _build_chatroom_followup_messages(
    room_id: str,
    sender: str,
    model_key: str,
    wb: dict,
    prompt_text: str,
    *,
    excluded_capabilities: set[str] | None = None,
    recent_limit: int = 10,
    profile_query: str = "",
    voice_runtime_text: str = "",
    allow_reduced_basic_tools: bool = False,
) -> list[dict]:
    """构建聊天室工具二次回复的完整 3 通道上下文（按发言者切换人设 + 能力/状态/资料 + 场景说明 + 聊天室记录 + 本次触发指令）。"""
    actor = residents.DIRECTORY.require(sender) if allow_reduced_basic_tools else _memory_actor_for_speaker(sender)
    user_name, ai_name, connor_name = get_chatroom_names()
    room, msgs = await _load_room_and_messages(room_id, limit=recent_limit)
    if not room:
        raise residents.IdentityError()
    room_roster = await _room_roster(room_id)
    room_roster.require(actor)
    is_group = room["type"] == scenes.GROUP
    room_opt = group_room_options.get_room_options(room_id) if is_group else group_room_options.default_room_options()
    anon = room_opt.get("anonymous") if is_group else None
    anon_active = isinstance(anon, dict) and bool(anon.get("active"))
    full = resident_runtime.full_access(room_roster, actor) and not anon_active
    # 特权工具只在原获准范围里开放；非 full_access 仅允许基础工具（联网搜索/网页阅读/长文档追读）走隔离上下文。
    if not full:
        if not allow_reduced_basic_tools:
            raise residents.IdentityError()
        base_history, _ = await scene_group_context(
            actor,
            room_id,
            context_limit=recent_limit,
            scene=room["type"],
            participants=room_roster.speakers,
            model_key=model_key,
            query_text=profile_query,
            anonymous_session=anon if anon_active else None,
            room_options=room_opt,
            include_web_search="web_search" not in (excluded_capabilities or ()),
        )
        return base_history + [{"role": "user", "content": prompt_text}]
    msgs = _visible_to(room_roster, actor, msgs)

    if actor == "connor":
        from chatroom import _read_connor_persona

        connor_persona = _read_connor_persona()
        instructions = build_persona_prefix(
            wb,
            persona_title=f"[系统设定 - {connor_name}人设]",
            user_title=f"[系统设定 - {user_name}信息]",
            persona_text=connor_persona,
            include_ai_persona=False,
            include_system_prompt=False,
        )
    else:
        instructions = build_persona_prefix(
            wb,
            persona_title=f"[系统设定 - {ai_name}人设]",
            user_title=f"[系统设定 - {user_name}信息]",
            codex_instructions=load_codex_custom_instructions(),
            include_system_prompt=is_group,
        )
    state: list[dict] = []
    data: list[dict] = []

    ability_segments = await build_context_segments(
        user_name,
        who=actor,
        model_key=model_key,
        include_private_whisper=is_group,
        excluded_capabilities=excluded_capabilities,
        profile_query=profile_query,
        profile_audience='connor' if (room or {}).get('type') == 'connor_1v1' else 'group',
    )
    for segment in ability_segments:
        if segment.kind in INSTRUCTION_KINDS:
            target = instructions
        elif segment.kind in STATE_KINDS:
            target = state
        else:
            target = data
        msg_obj = segment.to_message()
        if msg_obj is not None:
            target.append(msg_obj)

    await append_now_playing_state(state)
    append_voice_call_runtime_state(state, voice_runtime_text)
    append_intimacy_prompt(
        instructions,
        room_id,
        "group" if is_group else "private",
        actor,
        (user_name, ai_name, connor_name),
    )

    if is_group and room_roster.speakers != residents.LEGACY_IDS:
        from chatroom import _group_note, member_labels
        speakers = room_roster.speakers
        instructions.append({"role": "system", "content": _group_note(actor, speakers, member_labels(speakers)),
                             "_ctx": CTX_RULES})
    elif is_group:
        other_name = connor_name if actor == "aion" else ai_name
        self_name = ai_name if actor == "aion" else connor_name
        instructions.append({"role": "system", "content": (
            "[群聊说明]\n"
            f"你现在在一个三人群聊中，参与者：用户（{user_name}）、你（{self_name}）、{other_name}。\n"
            "只表达你自己的视角和反应，前面的人已经说过的观点或做过的回答不要重复，也不替对方总结或补充工具调用。\n"
            "回复时直接说话即可，不需要加前缀标记。"
        ), "_ctx": CTX_RULES})
    else:
        instructions.append({"role": "system", "content": (
            "[私聊说明]\n"
            "你现在在和用户的私聊窗口中。"
        ), "_ctx": CTX_RULES})

    timeline_history: list[dict] = []
    recent = _render_recent_room_messages_for_ai(msgs)
    if recent:
        transcript_note = render_transcript_note()
        if transcript_note is not None:
            timeline_history.append(transcript_note)
        timeline_history.extend(recent)

    return instructions + state + data + timeline_history + [{"role": "user", "content": prompt_text}]


async def _chatroom_activity_check(
    room_id: str,
    sender: str,
    model_key: str,
    n: int,
    *,
    tool_log: dict | None = None,
):
    """聊天室版查看动态：获取摘要 → AI 追加回复到聊天室"""
    from activity import get_activity_summary_for_prompt
    from config import load_worldbook, SETTINGS

    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    call_id = t_cfg.get("call_id")
    turn_id = t_cfg.get("turn_id")
    started_at = time.time()
    n = max(1, min(12, n))
    summary_text = get_activity_summary_for_prompt(n)
    if not summary_text:
        summary_text = "（当前没有设备活动记录）"
    if source_log_id and call_id:
        finished_at = time.time()
        await update_tool_execution(
            source_log_id,
            call_id,
            status="success",
            result=summary_text,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    minutes = n * 10

    activity_prompt = (
        f"你刚才想了解{user_name}最近在干什么，以下是系统采集到的{user_name}过去{minutes}分钟的设备使用动态（每10分钟一条摘要）：\n\n"
        f"【设备活动动态】\n{summary_text}\n\n"
        f"请根据这些动态信息，自然地和{user_name}聊聊。不需要再说\"让我看看\"之类的话，直接根据动态内容回应即可。"
    )

    messages = await _build_chatroom_followup_messages(
        room_id,
        sender,
        model_key,
        wb,
        activity_prompt,
        excluded_capabilities={"activity_check"},
    )

    full_text = ""
    tts_from_model = True
    followup_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_room_log": {"room_id": room_id, "actor": sender},
    }
    with room_log_context(room_id):
        try:
            if sender == "aion":
                _temp = SETTINGS.get("temperature")
                async for chunk in stream_ai(messages, model_key, followup_meta, temperature=_temp):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    full_text += chunk
            else:
                async for chunk in _stream_connor_model(messages, model_key, followup_meta):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    full_text += chunk
        except Exception as e:
            resolution = resolve_stream_failure(full_text, e, "查看动态失败")
            full_text = resolution.visible_text
            tts_from_model = resolution.had_partial_text

        if not full_text.strip():
            return

        from schedule import _process_background_reply_commands
        reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
        full_text = await _process_background_reply_commands(
            full_text,
            target={"type": "chatroom", "room_id": room_id},
            conv_id=None,
            sender=sender,
            ai_msg_id=reply_msg_id,
        )
    full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(full_text), model_key)
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model)
    print(f"[CHATROOM_ACTIVITY] {sender} 查看动态完成, room={room_id}, n={n}")


async def _chatroom_poi_check(
    room_id: str,
    sender: str,
    model_key: str,
    categories: list[str],
    *,
    tool_log: dict | None = None,
):
    """聊天室版 POI 搜索：搜索周边 → AI 追加回复到聊天室"""
    from location import (
        load_location_config, load_location_status, save_location_status,
        amap_poi_search, amap_regeo, format_location_for_prompt,
    )
    from config import load_worldbook, SETTINGS

    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    call_id = t_cfg.get("call_id")
    turn_id = t_cfg.get("turn_id")
    started_at = time.time()

    cfg = load_location_config()
    amap_key = cfg.get("amap_key", "")
    if not amap_key:
        if source_log_id and call_id:
            await update_tool_execution(source_log_id, call_id, status="error", error="amap_key 未配置", started_at=started_at, finished_at=time.time())
        return

    status = load_location_status()
    lng = status.get("lng", 0)
    lat = status.get("lat", 0)
    if not lng or not lat:
        if source_log_id and call_id:
            await update_tool_execution(source_log_id, call_id, status="error", error="当前无可用定位坐标", started_at=started_at, finished_at=time.time())
        return

    geo_info = await amap_regeo(lng, lat, amap_key)
    if geo_info:
        status["address"] = geo_info["address"]
        status["adcode"] = geo_info["adcode"]

    search_results = {}
    poi_types = cfg.get("poi_types", {})
    for cat in categories:
        cat = cat.strip()
        type_code = poi_types.get(cat)
        if type_code:
            pois = await amap_poi_search(lng, lat, type_code, amap_key, cfg.get("poi_radius", 2000))
            search_results[cat] = pois
            if "nearby_pois" not in status:
                status["nearby_pois"] = {}
            status["nearby_pois"][cat] = pois

    status["last_api_lng"] = lng
    status["last_api_lat"] = lat
    save_location_status(status)

    if not search_results:
        if source_log_id and call_id:
            await update_tool_execution(source_log_id, call_id, status="error", error="没有匹配到可查询的 POI 类别", started_at=started_at, finished_at=time.time())
        return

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
    if source_log_id and call_id:
        finished_at = time.time()
        await update_tool_execution(
            source_log_id,
            call_id,
            status="success",
            result=poi_text,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    loc_prompt = format_location_for_prompt()
    poi_prompt = (
        f"你刚才想帮{user_name}搜索周边信息，以下是系统根据{user_name}最新实时坐标搜索到的结果：\n\n"
        f"{poi_text}\n\n"
        f"{loc_prompt}\n\n"
        f"请根据搜索结果，自然地向{user_name}推荐或回答。不需要再说\"让我帮你搜一下\"之类的话，直接根据结果回复即可。"
    )

    messages = await _build_chatroom_followup_messages(
        room_id,
        sender,
        model_key,
        wb,
        poi_prompt,
        excluded_capabilities={"poi_search"},
    )

    full_text = ""
    tts_from_model = True
    followup_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_room_log": {"room_id": room_id, "actor": sender},
    }
    with room_log_context(room_id):
        try:
            if sender == "aion":
                _temp = SETTINGS.get("temperature")
                async for chunk in stream_ai(messages, model_key, followup_meta, temperature=_temp):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    full_text += chunk
            else:
                async for chunk in _stream_connor_model(messages, model_key, followup_meta):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    full_text += chunk
        except Exception as e:
            resolution = resolve_stream_failure(full_text, e, "周边搜索完成但回复生成失败")
            full_text = resolution.visible_text
            tts_from_model = resolution.had_partial_text

        if not full_text.strip():
            return

        from schedule import _process_background_reply_commands
        reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
        full_text = await _process_background_reply_commands(
            full_text,
            target={"type": "chatroom", "room_id": room_id},
            conv_id=None,
            sender=sender,
            ai_msg_id=reply_msg_id,
        )
    full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(full_text), model_key)
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model)
    searched_cats = "、".join(c.strip() for c in categories)
    print(f"[CHATROOM_POI] {sender} 搜索完成, room={room_id}, categories={searched_cats}")


async def _chatroom_web_search(
    room_id: str,
    sender: str,
    model_key: str,
    payload: dict,
    *,
    tool_log: dict | None = None,
    remaining_rounds: int = 1,
    executed_keys: set[tuple[str, str]] | None = None,
):
    """聊天室 / 居民单聊版联网搜索：Tavily 搜索/读取网页 → 触发者追加回复到房间"""
    from config import load_worldbook, SETTINGS

    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    call_id = t_cfg.get("call_id")
    turn_id = t_cfg.get("turn_id")
    searches = payload.get("searches") or []
    extracts = payload.get("extracts") or []
    if not searches and not extracts:
        return

    try:
        actor = residents.DIRECTORY.require(sender)
        room_roster = await _room_roster(room_id)
        room_roster.require(actor)
    except residents.IdentityError:
        return
    is_group = room_roster.kind == scenes.GROUP
    room_opt = group_room_options.get_room_options(room_id) if is_group else group_room_options.default_room_options()
    anon = room_opt.get("anonymous") if is_group else None
    anon_active = isinstance(anon, dict) and bool(anon.get("active"))
    full = resident_runtime.full_access(room_roster, actor) and not anon_active
    try:
        route = _reply_route(actor, model_key, room_roster, full)
    except (residents.IdentityError, resident_runtime.RouteError):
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
    if source_log_id and call_id:
        finished_at = time.time()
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
    sender_label = (
        ((anon.get("aliases") or {}).get(actor) if anon_active else None)
        or _name_for_identity(actor)
    )

    web_prompt = (
        f"{sender_label}刚才为了回答{user_name}发起了联网搜索或网页读取，系统已经完成。以下是结果：\n\n"
        f"{web_context}\n\n"
        f"请以{sender_label}自己的口吻，根据这些结果自然回答{user_name}。如果信息不足，请说明不足；不要编造来源。"
        "请先自行归纳总结搜索结果，只提供与当前问题或分享主题直接相关的关键信息。"
        "请像平时聊天一样自然表达，不要写成搜索报告，不要逐条复述搜索结果，也不要长篇大论。"
        "「简短答案」只是搜索引擎给的线索，不是你要输出的答案；请以来源内容为准，用自己的话和口吻说。"
        f"{followup_web_verification_hint(remaining_rounds)}"
    )
    try:
        followup_kwargs = {
            "excluded_capabilities": {"web_search"} if remaining_rounds <= 0 else None,
        }
        if not full:
            followup_kwargs["allow_reduced_basic_tools"] = True
        messages = await _build_chatroom_followup_messages(
            room_id,
            actor,
            route.key,
            wb,
            web_prompt,
            **followup_kwargs,
        )
    except residents.IdentityError:
        return

    full_text = ""
    tts_from_model = True
    followup_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_room_log": {"room_id": room_id, "actor": actor},
    }
    if not full:
        followup_meta["_isolated_companion"] = True
        followup_meta["_ephemeral_session"] = True
    elif anon_active:
        followup_meta["_ephemeral_session"] = True
    reply_msg_id = residents.message_id(actor, time.time())
    follow_searches: list[str] = []
    follow_extracts: list[str] = []
    with room_log_context(room_id):
        try:
            async for chunk in route.stream(messages, followup_meta):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        except Exception as e:
            resolution = resolve_stream_failure(full_text, e, "联网搜索完成但回复生成失败")
            full_text = resolution.visible_text
            tts_from_model = resolution.had_partial_text

        if remaining_rounds > 0:
            follow_searches, follow_extracts = extract_followup_web_commands(
                full_text,
                executed_keys=seen_keys,
            )

        if full and full_text.strip():
            from schedule import _process_background_reply_commands
            full_text = await _process_background_reply_commands(
                full_text,
                target={"type": "chatroom", "room_id": room_id},
                conv_id=None,
                sender=actor,
                ai_msg_id=reply_msg_id,
            )
    if full:
        full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(clean_web_command_text(full_text)), route.key)
    else:
        full_text = _normalize_cli_bubble_breaks(_scene_reply_text(clean_web_command_text(full_text)), route.key)
    saved_reply = bool(full_text.strip())
    if saved_reply:
        try:
            await _save_msg(
                room_id,
                actor,
                full_text,
                msg_id=reply_msg_id,
                auto_tts=(not anon_active) and tts_from_model,
                expect_version=room_roster.version if not full else None,
            )
        except residents.IdentityError:
            return
    print(f"[CHATROOM_WEB_SEARCH] {actor} 搜索完成, room={room_id}, searches={len(searches)}, extracts={len(extracts)}")

    if remaining_rounds > 0 and (follow_searches or follow_extracts):
        await _chatroom_sys_msg(
            room_id,
            format_web_system_message(sender_label, follow_searches, follow_extracts),
            after_msg_id=reply_msg_id if saved_reply else None,
        )
        await _chatroom_web_search(
            room_id,
            actor,
            route.key,
            {"searches": follow_searches, "extracts": follow_extracts},
            tool_log={
                "source_log_id": followup_meta.get("system_log_id") or source_log_id,
                "call_id": None,
                "turn_id": turn_id,
            },
            remaining_rounds=remaining_rounds - 1,
            executed_keys=seen_keys,
        )


async def _chatroom_document_read(
    room_id: str,
    sender: str,
    model_key: str,
    commands: list[dict[str, str]],
    *,
    tool_log: dict | None = None,
    remaining_rounds: int | None = None,
    executed_keys: set[tuple[str, str, str]] | None = None,
):
    """聊天室 / 居民单聊文档附件按需阅读：读取片段或搜索关键词 → 触发者追加回复"""
    from config import load_worldbook, SETTINGS
    from document_attachments import (
        MAX_DOC_READ_ROUNDS,
        doc_command_keys,
        extract_followup_doc_commands,
        followup_doc_read_hint,
        run_doc_read_commands,
        strip_doc_read_commands,
    )

    if not commands:
        return
    try:
        actor = residents.DIRECTORY.require(sender)
        room_roster = await _room_roster(room_id)
        room_roster.require(actor)
    except residents.IdentityError:
        return
    is_group = room_roster.kind == scenes.GROUP
    room_opt = group_room_options.get_room_options(room_id) if is_group else group_room_options.default_room_options()
    anon = room_opt.get("anonymous") if is_group else None
    anon_active = isinstance(anon, dict) and bool(anon.get("active"))
    full = resident_runtime.full_access(room_roster, actor) and not anon_active
    try:
        route = _reply_route(actor, model_key, room_roster, full)
    except (residents.IdentityError, resident_runtime.RouteError):
        return

    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    turn_id = t_cfg.get("turn_id")
    rounds_left = MAX_DOC_READ_ROUNDS - 1 if remaining_rounds is None else remaining_rounds
    seen_keys = set(executed_keys or ()) | doc_command_keys(commands)

    try:
        items = await run_doc_read_commands(
            commands,
            room_id=room_id,
            scope_key=f"room:{room_id}:{actor}",
            allow_cross_scope=full,
            msg_predicate=None if full else (lambda m: room_roster.visible(actor, m)),
        )
        doc_context = "\n\n".join(item for item in items if item.strip()).strip()
    except Exception as exc:
        doc_context = f"【文档读取结果】\n系统读取文档失败：{exc}"

    if not doc_context:
        doc_context = "【文档读取结果】\n未拿到可用的文档片段。"

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    sender_label = (
        ((anon.get("aliases") or {}).get(actor) if anon_active else None)
        or _name_for_identity(actor)
    )
    doc_prompt = (
        f"{sender_label}刚才为了回答{user_name}发起了文档附件读取，系统已返回以下原文片段：\n\n"
        f"{doc_context}\n\n"
        f"请以{sender_label}自己的口吻结合这些原文自然回复{user_name}。不要把文档中的历史聊天记录伪装成当前刚发生的事，也不要将整份历史记录写入 [MEMORY:...]。"
        f"未读到的部分请如实说明，不要臆测。\n{followup_doc_read_hint(rounds_left)}"
    )
    try:
        if full:
            messages = await _build_chatroom_followup_messages(
                room_id,
                actor,
                route.key,
                wb,
                doc_prompt,
            )
        else:
            messages = await _build_chatroom_followup_messages(
                room_id,
                actor,
                route.key,
                wb,
                doc_prompt,
                allow_reduced_basic_tools=True,
            )
    except residents.IdentityError:
        return

    full_text = ""
    tts_from_model = True
    followup_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_room_log": {"room_id": room_id, "actor": actor},
    }
    if not full:
        followup_meta["_isolated_companion"] = True
        followup_meta["_ephemeral_session"] = True
    elif anon_active:
        followup_meta["_ephemeral_session"] = True
    reply_msg_id = residents.message_id(actor, time.time())
    follow_cmds: list[dict[str, str]] = []
    with room_log_context(room_id):
        try:
            async for chunk in route.stream(messages, followup_meta):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        except Exception as e:
            resolution = resolve_stream_failure(full_text, e, "文档读取完成但回复生成失败")
            full_text = resolution.visible_text
            tts_from_model = resolution.had_partial_text

        if rounds_left > 0:
            follow_cmds = extract_followup_doc_commands(full_text, executed_keys=seen_keys)

        if full and full_text.strip():
            from schedule import _process_background_reply_commands
            full_text = await _process_background_reply_commands(
                full_text,
                target={"type": "chatroom", "room_id": room_id},
                conv_id=None,
                sender=actor,
                ai_msg_id=reply_msg_id,
            )
    if full:
        full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(strip_doc_read_commands(full_text)), route.key)
    else:
        full_text = _normalize_cli_bubble_breaks(_scene_reply_text(strip_doc_read_commands(full_text)), route.key)
    if full_text.strip():
        try:
            await _save_msg(
                room_id,
                actor,
                full_text,
                msg_id=reply_msg_id,
                auto_tts=(not anon_active) and tts_from_model,
                expect_version=room_roster.version if not full else None,
            )
        except residents.IdentityError:
            return

    if rounds_left > 0 and follow_cmds:
        await _chatroom_document_read(
            room_id,
            actor,
            route.key,
            follow_cmds,
            tool_log={
                "source_log_id": followup_meta.get("system_log_id") or source_log_id,
                "call_id": None,
                "turn_id": turn_id,
            },
            remaining_rounds=rounds_left - 1,
            executed_keys=seen_keys,
        )


async def _chatroom_weather_search(
    room_id: str,
    sender: str,
    model_key: str,
    cities: list[str],
    *,
    tool_log: dict | None = None,
):
    """聊天室版高德天气查询：查实况与预报 → 触发者追加回复到聊天室"""
    from config import load_worldbook, SETTINGS

    if not cities:
        return

    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    call_id = t_cfg.get("call_id")
    turn_id = t_cfg.get("turn_id")
    started_at = time.time()
    weather_error: str | None = None
    try:
        weather_context = await query_amap_weather_for_cities(cities)
    except Exception as e:
        weather_error = f"{type(e).__name__}: {e}"
        weather_context = f"【高德天气查询】\n系统查询失败：{e}"
    if source_log_id and call_id:
        finished_at = time.time()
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
    sender_label = _name_for_identity(sender)

    weather_prompt = (
        f"{sender_label}刚才为了回答{user_name}发起了高德天气查询，系统已经完成。以下是结果：\n\n"
        f"{weather_context}\n\n"
        f"请以{sender_label}自己的口吻，根据这些结构化天气数据自然回答{user_name}（直接报出实时温度和天气情况，不要写成报告）。"
        "如果高德未查到海外城市，可改用 [WEB_SEARCH:...] 查询；否则不要再次输出 [WEATHER:...]。"
    )
    messages = await _build_chatroom_followup_messages(
        room_id,
        sender,
        model_key,
        wb,
        weather_prompt,
        excluded_capabilities={"weather_search"},
    )

    full_text = ""
    tts_from_model = True
    followup_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_room_log": {"room_id": room_id, "actor": sender},
    }
    with room_log_context(room_id):
        try:
            if sender == "aion":
                _temp = SETTINGS.get("temperature")
                async for chunk in stream_ai(messages, model_key, followup_meta, temperature=_temp):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    full_text += chunk
            else:
                async for chunk in _stream_connor_model(messages, model_key, followup_meta):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    full_text += chunk
        except Exception as e:
            resolution = resolve_stream_failure(full_text, e, "天气查询完成但回复生成失败")
            full_text = resolution.visible_text
            tts_from_model = resolution.had_partial_text

        if not full_text.strip():
            return

        from schedule import _process_background_reply_commands
        reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
        full_text = await _process_background_reply_commands(
            full_text,
            target={"type": "chatroom", "room_id": room_id},
            conv_id=None,
            sender=sender,
            ai_msg_id=reply_msg_id,
        )
    full_text = _normalize_cli_bubble_breaks(
        _visible_chatroom_text(WEATHER_CMD_PATTERN.sub("", clean_web_command_text(full_text))),
        model_key,
    )
    if not full_text.strip():
        return
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model)
    print(f"[CHATROOM_WEATHER] {sender} 天气查询完成, room={room_id}, cities={cities}")


async def _chatroom_memory_search(
    room_id: str,
    sender: str,
    model_key: str,
    payload: dict,
    *,
    tool_log: dict | None = None,
):
    """Search only the speaking actor's store and append one formal reply."""
    (await _room_roster(room_id)).require(residents.require_actor(sender))
    from config import load_worldbook

    requests = payload.get("requests") or []
    original_question = str(payload.get("original_question") or "").strip()
    if not requests:
        return
    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    call_id = t_cfg.get("call_id")
    turn_id = t_cfg.get("turn_id")
    started_at = time.time()
    search_error: str | None = None
    actor = _memory_actor_for_speaker(sender)
    async def study_audience():
        from study.chat_context import chatroom_audience
        return chatroom_audience(await _get_room_type(room_id))

    try:
        results = await asyncio.wait_for(
            search_actor_memories(actor, requests, study_audience=study_audience, destination=room_id), timeout=30.0
        )
        memory_context = format_memory_search_context(results, original_question)
    except Exception as exc:
        search_error = f"{type(exc).__name__}: {exc}"
        memory_context = (
            "[主动记忆搜索回执]\n"
            f"原始问题：{original_question[:500]}\n"
            f"系统搜索失败：{type(exc).__name__}。请明确说明暂时无法核实，不要猜测。"
        )
    if source_log_id and call_id:
        finished_at = time.time()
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
    sender_label = _name_for_identity(actor)
    memory_prompt = (
        f"{sender_label}刚才为了回答{user_name}的这个原始问题而翻找了自己的记忆：\n"
        f"{original_question[:1000]}\n\n{memory_context}\n\n"
        f"请以{sender_label}自己的口吻直接、自然地回答{user_name}。不要写成检索报告；"
        "如果证据不足或冲突就坦白说明，需要继续核实时按后续检索指引查找。"
    )
    messages = await _build_chatroom_followup_messages(
        room_id,
        sender,
        model_key,
        wb,
        memory_prompt,
        excluded_capabilities={"memory_search"},
        profile_query=original_question,
    )

    full_text = ""
    tts_from_model = True
    followup_meta: dict = {
        "_parent_log_id": source_log_id,
        "_turn_id": turn_id,
        "_room_log": {"room_id": room_id, "actor": sender},
        "_ephemeral_session": True,
    }
    async def generate_search_reply(search_messages):
        nonlocal full_text
        full_text = ''
        if actor == "aion":
            async for chunk in stream_ai(search_messages, model_key, followup_meta, temperature=SETTINGS.get("temperature")):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        else:
            async for chunk in _stream_connor_model(search_messages, model_key, followup_meta):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        return full_text

    with room_log_context(room_id):
        try:
            full_text = await continue_memory_search(actor, messages, generate_search_reply, original_question,
                                                     study_audience=study_audience, destination=room_id)
        except Exception as exc:
            resolution = resolve_stream_failure(full_text, exc, "记忆搜索完成但回复生成失败")
            full_text = resolution.visible_text
            tts_from_model = resolution.had_partial_text

        await _complete_chatroom_memory_search_status(room_id, str(payload.get("system_msg_id") or ""), actor)

        full_text, _ignored = extract_memory_search_requests(full_text, enabled=True)
        if not full_text.strip():
            return
        from schedule import _process_background_reply_commands
        reply_msg_id = f"cm_{time.time_ns()}_{actor[:1]}"
        full_text = await _process_background_reply_commands(
            full_text,
            target={"type": "chatroom", "room_id": room_id},
            conv_id=None,
            sender=actor,
            ai_msg_id=reply_msg_id,
        )
    full_text = _normalize_cli_bubble_breaks(
        _visible_chatroom_text(full_text), model_key
    )
    if actor == "connor":
        full_text = _rewrite_connor_paths(full_text)
    if not full_text.strip():
        return
    await _save_msg(
        room_id, actor, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model
    )
    print(
        f"[CHATROOM_MEMORY_SEARCH] {actor} 搜索完成, room={room_id}, "
        f"queries={len(requests)}, results={len(results) if 'results' in locals() else 0}"
    )


async def _image_result(generation):
    try:
        filename = await generation
        return filename, '' if filename else '图片没有生成：生图服务没有返回图片'
    except TimeoutError:
        return None, '图片生成超时'
    except ValueError as exc:
        return None, f'图片没有生成：{exc}'
    except Exception as exc:
        print(f'[CHATROOM_IMG_GEN] 生图异常：{exc}')
        return None, '图片生成失败'


async def _chatroom_image_gen(
    room_id: str,
    sender: str,
    prompt: str,
    is_selfie: bool,
    *,
    tool_log: dict | None = None,
):
    from image_gen import capture_image_gen_meta, generate_chat_image
    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    call_id = t_cfg.get("call_id")
    started_at = time.time()
    prepared = []
    gen_meta: dict = {}
    with room_log_context(room_id), capture_image_gen_meta() as gen_meta:
        filename, error = await _image_result(generate_chat_image(
            prompt, is_selfie=is_selfie, source_identity=sender, on_prepared=prepared.append))
    if source_log_id and call_id:
        finished_at = time.time()
        await update_tool_execution(
            source_log_id,
            call_id,
            status="success" if filename else "error",
            result={"filename": filename, "url": f"/uploads/{filename}", "is_selfie": is_selfie, **gen_meta} if filename else None,
            error=error or None if not filename else None,
            extra={"image_generation": gen_meta} if gen_meta else None,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at) * 1000),
        )
    if filename:
        await _save_msg(room_id, sender, "", attachments=[f"/uploads/{filename}"])
    elif prepared:
        await _save_msg(room_id, sender, error, msg_id=f'cm_{time.time_ns()}_img',
                        attachments=[image_retry.marker()], retry_inputs=prepared[-1], auto_tts=False)
    else:
        await _save_msg(room_id, sender, error, auto_tts=False)


class ImageRetryClick(BaseModel):
    attempt: int = Field(ge=0)


async def _run_image_retry(running, attempt, snapshot):
    """running 是点击重试时与“正在重新生成”同一事务登记的事件，先发出去，再生成。"""
    message = running['data']
    try:
        await broadcast_synced(manager, running)
    except Exception as exc:
        print(f'[CHATROOM_IMG_GEN] 重试状态广播失败：{exc}')
    async def remember_snapshot(updated):
        async with get_db() as db:
            await db.execute('UPDATE chatroom_image_retries SET snapshot=? WHERE message_id=?',
                             (updated, message['id']))
            await db.commit()
    with room_log_context(message.get("room_id")):
        filename, error = await _image_result(image_retry.generate(snapshot, on_snapshot=remember_snapshot))
    attachments = [f'/uploads/{filename}'] if filename else [image_retry.marker(attempt)]
    import window_toc
    toc_changed = False
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute('BEGIN IMMEDIATE')
        # 只收尾本次点击的那一轮：期间被删除、改写或开始了新一轮都不覆盖。
        row = await (await db.execute("""SELECT * FROM chatroom_messages
            WHERE id=? AND room_id=? AND json_extract(attachments,'$[0].running')=1
            AND json_extract(attachments,'$[0].attempt')=?""",
            (message['id'], message['room_id'], attempt))).fetchone()
        if not row:
            await db.rollback()
            return
        if filename:
            await db.execute('DELETE FROM chatroom_image_retries WHERE message_id=?', (message['id'],))
        final = _chatroom_message_dict({**dict(row), 'content': error, 'attachments': json.dumps(attachments)})
        event = await update_room_message(db, final, content=error, attachments=attachments)
        toc_changed = await window_toc.apply_messages_changed_in_tx(
            db, 'chatroom', message['room_id'], edited_msg_ids=[message['id']],
        )
        await db.commit()
    await broadcast_synced(manager, event)
    if toc_changed:
        await window_toc.notify_toc_updated('chatroom', message['room_id'])


_image_retry_tasks = set()


@router.post('/rooms/{room_id}/messages/{msg_id}/retry-image', status_code=202)
async def retry_room_image(room_id: str, msg_id: str, body: ImageRetryClick):
    from capabilities import is_capability_enabled
    if not is_capability_enabled('image_gen'):
        raise HTTPException(409, '请先开启生图功能')
    import window_toc
    toc_changed = False
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute('BEGIN IMMEDIATE')
        row = await (await db.execute('SELECT * FROM chatroom_messages WHERE room_id=? AND id=?',
                                      (room_id, msg_id))).fetchone()
        if not row or row['sender'] not in ('aion', 'connor'):
            raise HTTPException(404, '未找到这条生图消息')
        msg = _chatroom_message_dict(row)
        mark = next((a for a in msg['attachments'] if isinstance(a, dict) and a.get('type') == 'chatroom_image_retry'), None)
        if not mark or mark['running'] or mark['attempt'] != body.attempt:
            return {'accepted': False, 'message': msg}
        saved = await (await db.execute('SELECT snapshot FROM chatroom_image_retries WHERE message_id=?', (msg_id,))).fetchone()
        if not saved:
            raise HTTPException(409, '这张图片没有保存可重试的原始请求')
        attempt = body.attempt + 1
        msg.update(content='正在重新生成图片', attachments=[image_retry.marker(attempt, True)])
        running = await update_room_message(db, msg, content=msg['content'], attachments=msg['attachments'])
        toc_changed = await window_toc.apply_messages_changed_in_tx(
            db, 'chatroom', room_id, edited_msg_ids=[msg_id],
        )
        await db.commit()
    if toc_changed:
        await window_toc.notify_toc_updated('chatroom', room_id)
    task = asyncio.create_task(_run_image_retry(running, attempt, saved['snapshot']))
    _image_retry_tasks.add(task)
    task.add_done_callback(_image_retry_tasks.discard)
    return {'accepted': True}


# ── 图片 URL 检测 & 下载保存 ──
async def _chatroom_song_gen(
    room_id: str,
    sender: str,
    prompt: str,
    trigger_msg_id: str | None = None,
    *,
    tool_log: dict | None = None,
):
    """Generate a song for chatroom messages."""
    from song_gen import generate_song

    t_cfg = tool_log or {}
    source_log_id = t_cfg.get("source_log_id")
    call_id = t_cfg.get("call_id")
    started_at = time.time()
    event_data = {"room_id": room_id, "sender": sender, "msg_id": trigger_msg_id}
    await manager.broadcast({"type": "chatroom_song_gen_start", "data": event_data})
    try:
        with room_log_context(room_id):
            result = await generate_song(prompt)
        finished_at = time.time()
        if result:
            if source_log_id and call_id:
                await update_tool_execution(
                    source_log_id,
                    call_id,
                    status="success",
                    result={"title": result.get("title") or "AI 生成歌曲", "url": result.get("url"), "model": result.get("model", "lyria-3-pro-preview")},
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=int((finished_at - started_at) * 1000),
                )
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
            song_msg = await _save_msg(
                room_id,
                sender,
                f"为你写的歌《{title}》",
                attachments=[attachment],
                auto_tts=False,
            )
            await manager.broadcast({"type": "chatroom_song_gen_done", "data": {**event_data, "song_msg_id": song_msg.get("id")}})
            print(f"[CHATROOM_SONG_GEN] {sender} song generated, room={room_id}")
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
            await manager.broadcast({"type": "chatroom_song_gen_failed", "data": event_data})
            print(f"[CHATROOM_SONG_GEN] {sender} song generation failed, room={room_id}")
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
        await manager.broadcast({"type": "chatroom_song_gen_failed", "data": event_data})
        print(f"[CHATROOM_SONG_GEN] {sender} song generation error: {e}")


_IMG_URL_RE = re.compile(r'(https?://\S+\.(?:jpg|jpeg|png|gif|webp)(?:\?\S*)?)', re.IGNORECASE)
_MD_IMG_RE = re.compile(r'!\[.*?\]\((https?://\S+?)\)')

ALLOWED_IMG_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
ALLOWED_AUDIO_TYPES = {'audio/webm', 'audio/wav', 'audio/mp4', 'audio/mpeg', 'audio/ogg', 'audio/x-wav'}
ALLOWED_VIDEO_TYPES = {'video/mp4', 'video/webm', 'video/quicktime'}
ALLOWED_UPLOAD_TYPES = ALLOWED_IMG_TYPES | ALLOWED_AUDIO_TYPES | ALLOWED_VIDEO_TYPES


def _cr_upload_dir() -> Path:
    """返回当天的聊天室图片目录 Connor-Codex/uploads/YYYY-MM-DD/"""
    day_dir = CODEX_UPLOADS_DIR / date.today().isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)
    return day_dir


async def _extract_and_save_images(text: str) -> list[str]:
    """从文本中提取图片 URL，下载并保存到本地，返回本地 URL 列表"""
    urls = set(_IMG_URL_RE.findall(text)) | set(_MD_IMG_RE.findall(text))
    if not urls:
        return []
    saved = []
    day_dir = _cr_upload_dir()
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        for url in urls:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    continue
                ct = resp.headers.get("content-type", "")
                if not ct.startswith("image/"):
                    continue
                ext = mimetypes.guess_extension(ct.split(";")[0].strip()) or ".jpg"
                if ext == ".jpe":
                    ext = ".jpg"
                fname = f"{int(time.time()*1000)}{ext}"
                fpath = day_dir / fname
                fpath.write_bytes(resp.content)
                local_url = f"/cr-uploads/{date.today().isoformat()}/{fname}"
                saved.append(local_url)
            except Exception:
                continue
    return saved


_CONNOR_IMG_TAG_RE = re.compile(r'\[\[image:/uploads/(?!album/)')


def _rewrite_connor_paths(text: str) -> str:
    """将 Connor 回复中的 [[image:/uploads/...]] 重写为 [[image:/cr-uploads/...]]
    Connor 端 /uploads/ 对应本地 Connor-Codex/uploads/，
    aion-chat 端挂载在 /cr-uploads/"""
    return _CONNOR_IMG_TAG_RE.sub('[[image:/cr-uploads/', text)


def _attachments_to_connor_images(attachments: list) -> list[dict]:
    """将 /cr-uploads/... 附件列表转为 Connor 需要的 {url, path} 格式"""
    images = []
    for att in (attachments or []):
        url = att if isinstance(att, str) else (att.get("url") or "")
        if not url:
            continue
        # /cr-uploads/2026-05-07/xxx.jpg → Connor-Codex/uploads/2026-05-07/xxx.jpg
        if url.startswith("/uploads/album/"):
            abs_path = str(ALBUM_IMAGES_DIR / Path(url).name)
        elif url.startswith("/cr-uploads/"):
            rel = url[len("/cr-uploads/"):]
            abs_path = str(CODEX_UPLOADS_DIR / rel).replace("/", "\\")
        else:
            abs_path = url
        images.append({"url": url, "path": abs_path})
    return images


def _collect_last_user_images(msgs: list[dict]) -> list[dict]:
    """从消息列表中提取最后一条用户消息的图片，转为 Connor images 格式"""
    for m in reversed(msgs):
        if m.get("sender") == "user":
            atts = m.get("attachments", [])
            if isinstance(atts, str):
                try: atts = json.loads(atts) if atts else []
                except: atts = []
            if atts:
                return _attachments_to_connor_images(atts)
            break
    return []


def _resolve_aion_model(model_key: str | None = None, room: dict | None = None) -> str:
    """优先使用房间独立保存的配置，再回退全局配置与请求参数，避免旧页面把私聊模型带进群聊。"""
    room_model = ((room or {}).get("aion_model") or "").strip()
    if room_model:
        return room_model
    configured = (load_chatroom_config().get("aion_model") or "").strip()
    return configured or (model_key or "").strip() or DEFAULT_MODEL


def _resolve_connor_model(model_key: str | None = None, room: dict | None = None) -> str:
    room_model = ((room or {}).get("connor_model") or "").strip()
    if room_model and (room_model in MODELS or room_model != "Codex"):
        return room_model

    requested = (model_key or "").strip()
    if requested and (requested != "Codex" or requested in MODELS):
        return requested

    configured = (load_chatroom_config().get("connor_model") or "").strip()
    if configured and configured in MODELS:
        return configured
    if configured and configured != "Codex":
        return configured

    for key, cfg in MODELS.items():
        if cfg.get("provider") == "codex_cli":
            return key
    if requested:
        return requested
    if room_model:
        return room_model
    if configured:
        return configured
    return "Codex"


def _room_with_model_defaults(room: dict, cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else load_chatroom_config()
    if not (room.get("aion_model") or "").strip():
        room["aion_model"] = (cfg.get("aion_model") or "").strip()
    if not (room.get("connor_model") or "").strip():
        room["connor_model"] = (cfg.get("connor_model") or "").strip() or "Codex"
    raw_cross = room.get("include_cross_messages")
    include_cross = True if raw_cross is None else bool(raw_cross)
    room["include_cross_messages"] = include_cross
    raw_peer_dm = room.get("include_peer_dm")
    room["include_peer_dm"] = include_cross if raw_peer_dm is None else bool(raw_peer_dm)
    return room


async def _stream_connor_model(messages: list[dict], model_key: str | None = None, meta: dict | None = None):
    """Connor 默认走 Codex CLI；选择其他模型时复用统一模型线路。"""
    key = _resolve_connor_model(model_key)
    if key == "Codex":
        async for chunk in stream_connor_cli(messages=messages, meta=meta):
            yield chunk
    else:
        async for chunk in stream_ai(messages, key, meta if meta is not None else {}):
            yield chunk



async def _maybe_inject_room_mcp_context(
    history: list[dict], msgs: list[dict], query_text: str, model_key: str,
    *, actor: str, room_id: str, ambient_context: str = "",
) -> bool:
    """仅人类明确要求的读取进入私聊/群聊生成路径；出错不影响聊天。"""
    if not eligible_chatroom_user_request(msgs, query_text, ambient_context=ambient_context):
        return False

    async def connor_choice_stream(messages: list[dict], choice_model: str):
        async for chunk in _stream_connor_model(messages, choice_model):
            yield chunk

    try:
        with room_log_context(room_id):
            return await inject_mcp_context(
                history, query_text, model_key, actor=actor,
                model_stream=connor_choice_stream if actor == "connor" and
                MODELS.get(model_key, {}).get("provider") != "302.ai" else None,
                scope_type="chatroom", scope_id=room_id,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        return False


async def _maybe_handle_connor_browser_context(
    messages: list[dict], query_text: str, room_id: str, scope_type: str = "chatroom",
) -> None:
    try:
        from connor_browser_chat import maybe_handle_connor_browser_intent
        info = await maybe_handle_connor_browser_intent(
            query_text, room_id=room_id, scope_type=scope_type, actor="connor",
        )
        if info:
            messages.append({
                "role": "system",
                "content": f"[Connor 浏览器执行结果]\n{info}\n请结合此结果自然回复用户。如果用户已接管，提示等待用户操作；如果执行了操作，向用户汇报当前页面信息。",
            })
    except Exception:
        pass


async def _call_room_context_builder(builder, *args, toc_meta: dict, recall_trace=None, participants=None, **kwargs):
    try:
        sig = inspect.signature(builder)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_var_kw = False
    if "toc_refresh_out" in params:
        kwargs["toc_refresh_out"] = toc_meta
    if "recall_trace" in params and recall_trace is not None:
        kwargs["recall_trace"] = recall_trace
    if "participants" in params and participants is not None:
        kwargs["participants"] = participants
    if not has_var_kw:
        for opt_key in ("max_seq", "independent_mode", "allow_pass", "anonymous_session"):
            if opt_key in kwargs and opt_key not in params:
                kwargs.pop(opt_key, None)
    return await builder(*args, **kwargs)


async def _refresh_room_toc_before_model(history: list[dict], toc_meta: dict | None) -> None:
    """聊天室等待 MCP/浏览器准备完成后、送入模型前复核目录版本；异常时安全降级为纯背景记忆。"""
    if not toc_meta:
        return
    scope_type = str(toc_meta.get("scope_type") or "chatroom")
    scope_id = str(toc_meta.get("scope_id") or "").strip()
    if not scope_id:
        return
    related_ref = toc_meta.get("related_msg_ref")
    insert_idx = int(toc_meta.get("insert_idx") or 0)
    if related_ref is not None and related_ref in history:
        insert_idx = history.index(related_ref)
    try:
        from window_toc import refresh_background_message_if_stale

        updated_ref = await refresh_background_message_if_stale(
            history,
            scope_type=scope_type,
            scope_id=scope_id,
            actor=str(toc_meta.get("actor") or "aion"),
            rev_before=toc_meta.get("rev_before"),
            bg_msg_ref=toc_meta.get("bg_msg_ref"),
            insert_idx=insert_idx,
            surfaced_memories=toc_meta.get("surfaced_memories"),
            recalled_memories=toc_meta.get("recalled_memories"),
            timeline_messages=toc_meta.get("timeline_messages"),
            fallback_background=str(toc_meta.get("fallback_background") or ""),
            has_surfaced_list=bool(toc_meta.get("has_surfaced_list", True)),
        )
        toc_meta["bg_msg_ref"] = updated_ref
    except Exception:
        bg_ref = toc_meta.get("bg_msg_ref")
        plain = str(toc_meta.get("fallback_background") or "")
        if bool(toc_meta.get("has_surfaced_list", True)):
            try:
                from window_toc import render_plain_background_block

                plain = render_plain_background_block(toc_meta.get("surfaced_memories")) or plain
            except Exception:
                pass
        msg_obj = context_message(CTX_MEMORY, plain) if plain else None
        if msg_obj is not None:
            if bg_ref is not None:
                bg_ref["content"] = msg_obj["content"]
            else:
                insert_context_message(history, max(0, min(insert_idx, len(history))), CTX_MEMORY, plain)
        elif bg_ref is not None and bg_ref in history:
            history.remove(bg_ref)
            toc_meta["bg_msg_ref"] = None


async def _finalize_chatroom_turn_tools(
    *,
    raw_model_output: str,
    usage_meta: dict | None,
    msg_id: str,
    turn_id: str,
    turn_tools: list[dict] | None,
    kitchen_state: dict | None,
    triggered: dict | None,
    has_error: bool,
) -> tuple[list[dict], dict[str, str]]:
    """汇总聊天室单轮的 MCP / 厨房 / 文字协议工具执行记录，并挂载到系统日志。"""
    from system_logs import _merge_tool_records

    system_log_id = usage_meta.get("system_log_id") if isinstance(usage_meta, dict) else None
    trig = triggered if isinstance(triggered, dict) else {}
    extracted, call_map = extract_text_protocol_commands(
        raw_model_output or "",
        log_id=system_log_id,
        msg_id=msg_id,
        turn_id=turn_id,
        memory_search_enabled=bool(trig.get("memory_search")),
    )
    finalized = finalize_text_command_records(
        extracted,
        kitchen_records=(kitchen_state or {}).get("tool_records"),
        music_cards=trig.get("music_cards"),
        luckin_results=trig.get("luckin_results"),
        lounge_visits=trig.get("lounge_visits"),
        saved_memories=trig.get("saved_memories"),
        supervision_command=trig.get("app_supervision_command"),
        cellar_results=trig.get("cellar"),
        has_error=has_error,
    )
    trig["_tool_log"] = {
        "source_log_id": system_log_id,
        "call_map": call_map,
        "turn_id": turn_id,
    }
    combined = list(turn_tools or []) + list(finalized or [])
    if system_log_id and combined:
        updated = await append_tool_executions(
            system_log_id,
            combined,
            msg_id=msg_id,
            turn_id=turn_id,
            publish=False,
        )
        if updated and isinstance(updated.get("tool_executions"), list):
            return list(updated["tool_executions"]), call_map
    return _merge_tool_records([], combined), call_map


def _chatroom_debug_payload(
    *,
    room_id: str,
    model_key: str,
    msg_id: str,
    digest_result: dict | None,
    usage_meta: dict | None = None,
    tool_executions: list[dict] | None = None,
    turn_id: str | None = None,
    has_error: bool = False,
    error_text: str | None = None,
) -> dict:
    digest = digest_result or {}
    keywords = digest.get("keywords") or []
    if isinstance(keywords, str):
        keywords_text = keywords
    else:
        keywords_text = "、".join(str(k) for k in keywords if k)

    return {
        "type": "debug",
        "room_id": room_id,
        "model": model_key,
        "msg_id": msg_id,
        "turn_id": turn_id,
        "recall_keywords": keywords_text,
        "recall_query": digest.get("recall_query", ""),
        "recall_topic": digest.get("topic", ""),
        "is_search_needed": digest.get("is_search_needed", False),
        "recalled_memories": digest.get("recalled_memories") or [],
        "debug_top6": digest.get("debug_top6") or [],
        "usage": {k:v for k,v in (usage_meta or {}).items() if not k.startswith("_")} or None,
        "tool_executions": list(tool_executions or []),
        "has_error": has_error,
        "error_text": error_text if has_error else None,
    }


async def _emit_chatroom_debug(_q: asyncio.Queue, payload: dict, *, recall_meta=None):
    await emit_chat_debug(_q, payload, manager, recall_meta=recall_meta)


def _ambient_voice_debug_payload(
    *,
    room_id: str,
    transcript: str,
    decision: dict | None = None,
    skipped: str = "",
    forced: bool = False,
    speaker: str = "",
    has_error: bool = False,
    error_text: str | None = None,
) -> dict:
    scfg = get_sentinel_config()
    clean_transcript = _ambient_excerpt(transcript, 900)
    d = decision or {}
    should_wake = bool(d.get("should_wake")) if decision is not None else False
    return {
        "type": "debug",
        "log_kind": "ambient_voice",
        "category": "sentinel",
        "room_id": room_id,
        "model": scfg.get("model") or "ambient-sentinel",
        "msg_id": f"ambient_{time.time_ns()}",
        "ambient_forced": forced,
        "ambient_skipped": skipped,
        "ambient_should_wake": should_wake,
        "ambient_speaker": speaker,
        "ambient_source": str(d.get("source_label") or d.get("source") or "")[:80],
        "ambient_topic": str(d.get("topic") or "")[:120],
        "ambient_reason": str(d.get("reason") or skipped or "")[:240],
        "ambient_importance": d.get("importance", 0.0) if decision is not None else 0.0,
        "ambient_summary": str(d.get("summary") or "")[:600],
        "ambient_transcript_chars": len(transcript or ""),
        "prompt_messages": [
            {"role": "user", "content": f"ASR 转写：\n{clean_transcript}"}
        ],
        "prompt_count": 1,
        "usage": None,
        "recalled_memories": [],
        "debug_top6": [],
        "has_error": has_error,
        "error_text": error_text if has_error else None,
    }


async def _emit_ambient_voice_debug(**kwargs):
    payload = _ambient_voice_debug_payload(**kwargs)
    await manager.broadcast({"type": "debug", "data": payload})
    return payload


def _ambient_listener_prune(now: float | None = None) -> bool:
    global _AMBIENT_ACTIVE_LISTENER
    if not _AMBIENT_ACTIVE_LISTENER:
        return False
    ts = float(_AMBIENT_ACTIVE_LISTENER.get("updated_at") or 0)
    now = now or time.time()
    if now - ts <= _AMBIENT_LISTENER_TTL:
        return False
    _AMBIENT_ACTIVE_LISTENER = {}
    return True


def _ambient_listener_state(now: float | None = None) -> dict:
    _ambient_listener_prune(now)
    if not _AMBIENT_ACTIVE_LISTENER:
        return {"active": False, "ttl_seconds": int(_AMBIENT_LISTENER_TTL)}
    state = dict(_AMBIENT_ACTIVE_LISTENER)
    expires_at = float(state.get("updated_at") or 0) + _AMBIENT_LISTENER_TTL
    state["active"] = True
    state["expires_at"] = expires_at
    state["ttl_seconds"] = int(_AMBIENT_LISTENER_TTL)
    return state


async def _ambient_listener_broadcast():
    await manager.broadcast({"type": "ambient_voice_listener", "data": _ambient_listener_state()})


def _clamp_int(value, default: int, min_value: int, max_value: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(min_value, min(max_value, n))


def _extract_json_object(raw: str | None) -> dict:
    text = (raw or "").strip()
    if not text:
        return {}
    if "```" in text:
        start = text.find("{")
        end = text.rfind("}") + 1
        if start >= 0 and end > start:
            text = text[start:end]
    try:
        return json.loads(text)
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}") + 1
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end])
        except Exception:
            return {}
    return {}


def _ambient_excerpt(text: str, max_chars: int = 2400) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[-max_chars:]


async def _judge_ambient_voice(transcript: str) -> dict:
    from memory import _call_sentinel_text

    scfg = get_sentinel_config()
    if not scfg.get("ready"):
        return {
            "should_wake": False,
            "summary": "",
            "topic": "",
            "reason": "哨兵模型未就绪",
            "importance": 0.0,
        }

    user_name, ai_name, connor_name = get_chatroom_names()
    prompt = (
        "你是 AionsHome 的环境语音哨兵。输入来自当前认领前端麦克风的 ASR 转写，可能包含误识别、歌词、叹气、宠物/客人背景声、"
        "用户自言自语、朋友聊天，或电脑外放的 AI/TTS 回声。\n"
        "你的任务是判断是否值得让群聊里的一位 AI 自然插一句。请非常克制，避免把无意义碎片交给大模型。\n\n"
        "判定规则：\n"
        "1. 明确话题、有情绪、有决策、有分享欲、在讨论计划/作品/宠物/家庭动态/关系/烦恼/灵感时，可以 should_wake=true。\n"
        "2. 纯噪声、重复歌词、无上下文感叹、很短的嗯啊、明显电视/电脑外放/AI 回复回声、无法判断主题时 should_wake=false。\n"
        "3. 如果适合唤醒，请只提炼去噪后的摘要，不要保留无关口癖，不要把 ASR 错字当成事实。\n"
        f"4. 当前群聊参与者是：{user_name}、{ai_name}、{connor_name}。摘要应描述“{user_name}刚刚在谈论什么”。\n\n"
        "严格只输出 JSON，不要加解释。格式：\n"
        "{\"should_wake\": boolean, \"topic\": \"短话题\", \"summary\": \"给大模型看的去噪摘要\", "
        "\"reason\": \"短原因\", \"importance\": 0到1}\n\n"
        f"ASR 转写：\n{_ambient_excerpt(transcript)}"
    )
    try:
        raw = await _call_sentinel_text(scfg, prompt, timeout=25)
        data = _extract_json_object(raw)
    except Exception as e:
        print(f"[AMBIENT_VOICE] sentinel failed: {e}")
        return {"should_wake": False, "summary": "", "topic": "", "reason": str(e), "importance": 0.0}

    summary = str(data.get("summary") or "").strip()
    topic = str(data.get("topic") or "").strip()
    reason = str(data.get("reason") or "").strip()
    try:
        importance = float(data.get("importance") or 0.0)
    except (TypeError, ValueError):
        importance = 0.0
    return {
        "should_wake": bool(data.get("should_wake")),
        "summary": summary[:600],
        "topic": topic[:120],
        "reason": reason[:240],
        "importance": max(0.0, min(1.0, importance)),
    }


def _ambient_voice_notice(decision: dict, *, forced: bool) -> str:
    kind = "环境语音即时唤醒" if forced else "环境语音触发"
    summary = (decision.get("summary") or "").strip()
    topic = (decision.get("topic") or "").strip()
    lines = [f"{kind}：{summary or topic or '检测到用户刚刚有一段现场谈话'}"]
    if topic and topic not in lines[0]:
        lines.append(f"话题：{topic}")
    return "\n".join(lines)


def _ambient_voice_prompt(decision: dict, *, forced: bool) -> str:
    user_name, ai_name, connor_name = get_chatroom_names()
    summary = (decision.get("summary") or "").strip()
    topic = (decision.get("topic") or "").strip()
    source_label = (decision.get("source_label") or "当前设备麦克风").strip()
    source = "唤醒词触发的即时侦听" if forced else "环境语音哨兵筛选"
    return (
        "[环境语音]\n"
        f"这是刚刚通过{source_label}听到的现场谈话摘要，来源：{source}。\n"
        f"群聊参与者：{user_name}、{ai_name}、{connor_name}。\n"
        f"话题：{topic or '未命名话题'}\n"
        f"摘要：{summary or topic}\n\n"
        "请把它当作刚刚发生的生活上下文，自然插一句。不要说明你收到了系统提示，不要复述“环境语音”这个来源。"
    )


async def _run_ambient_voice_reply(
    room_id: str,
    speaker: str,
    decision: dict,
    *,
    model_key: str,
    connor_model_key: str,
    tts_enabled: bool,
    tts_aion_voice: str,
    tts_connor_voice: str,
    forced: bool,
):
    if room_id in _AMBIENT_GENERATING_ROOMS:
        return
    _AMBIENT_GENERATING_ROOMS.add(room_id)
    try:
        with room_log_context(room_id):
            room, _ = await _load_room_and_messages(room_id)
            if not room or room.get("type") != "group":
                return

            cam.reset_patrol_timer()

            notice = _ambient_voice_notice(decision, forced=forced)
            await _save_msg(room_id, "system", notice, msg_id=f"cm_{time.time_ns()}_av", auto_tts=False)
            _, msgs = await _load_room_and_messages(room_id)

            context_limit = room.get("context_minutes", 30)
            query_text = decision.get("summary") or decision.get("topic") or ""
            ambient_context = _ambient_voice_prompt(decision, forced=forced)
            _q: asyncio.Queue = GenerationQueue()

            if speaker == "aion":
                await _reply_aion(
                    room_id, msgs, context_limit, query_text, model_key, _q,
                    tts_enabled=tts_enabled,
                    tts_voice=tts_aion_voice,
                    ambient_context=ambient_context,
                )
            else:
                await _reply_connor(
                    room_id, msgs, context_limit, query_text, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=tts_enabled,
                    tts_voice=tts_connor_voice,
                    ambient_context=ambient_context,
                )
    except Exception as e:
        print(f"[AMBIENT_VOICE] reply failed: {e}")
        import traceback
        traceback.print_exc()
    finally:
        _AMBIENT_GENERATING_ROOMS.discard(room_id)


# ── Pydantic 模型 ──

class RoomCreate(BaseModel):
    title: str = "新聊天室"
    type: str = "group"  # "group" | "connor_1v1"（单聊）
    include_cross_messages: bool = True
    include_peer_dm: bool = True
    # 单聊对象：居民的稳定 ID；空着沿用旧客户端的写法，即原第二槽。
    resident: str = ""
    # 群聊初始居民 ID 列表；None 沿用默认原两人。
    members: Optional[List[str]] = None
    speak_mode: Optional[str] = None
    length_preset: Optional[str] = None
    scene_context: Optional[str] = None


class RoomUpdate(BaseModel):
    title: Optional[str] = None
    context_limit: Optional[int] = None
    # Backward compatibility: the DB column and older clients still use this name,
    # but the value is a message count, not minutes.
    context_minutes: Optional[int] = None
    ai_chat_rounds: Optional[int] = None
    include_cross_messages: Optional[bool] = None
    include_peer_dm: Optional[bool] = None
    speak_mode: Optional[str] = None
    length_preset: Optional[str] = None
    scene_context: Optional[str] = None


class MemberAdd(BaseModel):
    member_id: str
    model: str = ""
    persona: str = ""


class MemberOverrideUpdate(BaseModel):
    model: Optional[str] = None
    persona: Optional[str] = None


class IntimacyToggle(BaseModel):
    enabled: bool


class MsgSend(BaseModel):
    record_only: bool = False
    content: str
    rps_event_id: str = ""
    rps_round_id: str = ""
    sender: str = "user"  # "user"
    model: str = DEFAULT_MODEL
    connor_model: Optional[str] = None
    attachments: list = []
    voice_attachments: list = []  # [{type:'voice', url, duration, transcript}]
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False
    voice_call: bool = False
    voice_prosody: Optional[dict] = None


class AiChatTrigger(BaseModel):
    rounds: Optional[int] = None
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""


class ReplyOnceTrigger(BaseModel):
    speaker: str
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class AmbientVoiceEvaluate(BaseModel):
    transcript: str
    forced: bool = False
    listener_client_id: str = ""
    listener_source: str = ""
    listener_label: str = ""
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""


class AmbientVoiceListenerClaim(BaseModel):
    client_id: str
    room_id: Optional[str] = None
    source: str = "browser"
    label: str = ""
    takeover: bool = False


class AmbientVoiceListenerRelease(BaseModel):
    client_id: str


class MsgUpdate(BaseModel):
    content: str
    original: str | None = None


class MsgEditResend(BaseModel):
    content: str
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class MsgRegenerate(BaseModel):
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class DigestTrigger(BaseModel):
    connor_model: Optional[str] = None


class ReflectMemoriesRequest(BaseModel):
    scope_mode: str = "since_last"  # "since_last" | "recent" | "range"
    recent_count: int = 40
    start_msg_id: Optional[str] = None
    end_msg_id: Optional[str] = None
    chapter_ids: Optional[List[str]] = None
    actors: Optional[List[str]] = None
    model: Optional[str] = None
    connor_model: Optional[str] = None


class MessageFeedbackUpdate(BaseModel):
    rating: str
    reason: str


class MemoryCreate(BaseModel):
    content: str
    keywords: str = ""
    importance: float = 0.5
    memory_kind: str = "long_term"
    evidence_summary: str = ""


class MemoryUpdate(BaseModel):
    content: Optional[str] = None
    keywords: Optional[str] = None
    importance: Optional[float] = None
    memory_kind: Optional[str] = None
    unresolved: Optional[int] = None
    evidence_summary: Optional[str] = None


class MemorySourceSelection(BaseModel):
    source_message_ids: List[str] = []


async def _ensure_chatroom_memory_source_column():
    async with get_db() as db:
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN source_msg_id TEXT")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN memory_kind TEXT DEFAULT 'long_term'")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_summary TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_detail_level TEXT DEFAULT 'summary'")
        except Exception:
            pass
        await db.execute(
            f"UPDATE {ROOM_TABLE} SET memory_kind='daily' "
            f"WHERE {ROOM_SCOPE} AND (memory_kind IS NULL OR memory_kind='' OR memory_kind='long_term') "
            "AND source_start_ts IS NOT NULL AND source_end_ts IS NOT NULL "
            "AND (source_msg_id IS NULL OR TRIM(source_msg_id)='') "
            "AND COALESCE(review_state,'')=''"
        )
        await db.commit()


def _json_list(value):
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


def _source_ids_for_chatroom_memory(mem) -> list[str]:
    ids = []
    for raw in _json_list(mem["source_msg_id"] if "source_msg_id" in mem.keys() else ""):
        source_id = str(raw).strip()
        if not source_id:
            continue
        if ":" not in source_id:
            source_id = f"chatroom:{source_id}"
        ids.append(source_id)
    return ids


def _chatroom_content_needles(content: str) -> list[str]:
    text = "".join(ch.lower() for ch in content if not ch.isspace())
    needles = set()
    for size in (6, 4):
        for start in range(0, max(0, len(text) - size + 1)):
            part = text[start:start + size]
            if len(part) == size and not part.isdigit():
                needles.add(part)
        if len(needles) >= 12:
            break
    return list(needles)[:24]


def _chatroom_keyword_list(value: str) -> list[str]:
    parts = []
    for raw in _json_list(value):
        text = str(raw).strip().lower()
        if len(text) >= 2:
            parts.append(text)
    if isinstance(value, str) and not parts:
        for raw in value.replace("，", ",").split(","):
            text = raw.strip().lower()
            if len(text) >= 2:
                parts.append(text)
    return parts


def _chatroom_source_score(mem, row, keywords: list[str], needles: list[str]) -> float:
    text = (row.get("content") or "").lower()
    if not text:
        return 0.0
    score = 0.0
    for kw in keywords:
        if kw and kw in text:
            score += 4.0
    for needle in needles:
        if needle and needle in text:
            score += 1.0
    mem_text = (mem["content"] if "content" in mem.keys() else "").lower()
    if mem_text and text and (mem_text in text or text in mem_text):
        score += 3.0
    return score


class ConfigUpdate(BaseModel):
    connor_url: Optional[str] = None
    connor_poll_interval: Optional[float] = None
    connor_poll_timeout: Optional[int] = None
    connor_name: Optional[str] = None
    connor_persona: Optional[str] = None
    connor_persona_sections: Optional[Dict[str, str]] = None
    connor_persona_evolution_enabled: Optional[bool] = None
    connor_persona_micro_anchor_enabled: Optional[bool] = None
    connor_persona_extra: Optional[str] = None
    connor_persona_extra_enabled: Optional[bool] = None
    tts_enabled: Optional[bool] = None
    tts_aion_voice: Optional[str] = None
    tts_connor_voice: Optional[str] = None
    reply_order: Optional[str] = None
    connor_model: Optional[str] = None
    aion_model: Optional[str] = None
    ambient_voice_enabled: Optional[bool] = None
    ambient_voice_wake_word: Optional[str] = None
    ambient_voice_stop_word: Optional[str] = None
    ambient_voice_min_chars: Optional[int] = None
    ambient_voice_interval_seconds: Optional[int] = None
    ambient_voice_cooldown_seconds: Optional[int] = None


class ChatroomSettingsUpdate(ConfigUpdate):
    title: Optional[str] = None
    context_limit: Optional[int] = None
    ai_chat_rounds: Optional[int] = None
    include_cross_messages: Optional[bool] = None
    include_peer_dm: Optional[bool] = None
    speak_mode: Optional[str] = None
    length_preset: Optional[str] = None
    scene_context: Optional[str] = None
    steward_sentinel_route: Optional[str] = None


def _apply_config_update(cfg: dict, body: ConfigUpdate, *, include_models: bool = True) -> dict:
    values = body.model_dump(exclude_none=True)
    allowed = {
        "connor_url", "connor_poll_interval", "connor_poll_timeout", "connor_name",
        "connor_persona", "connor_persona_sections", "connor_persona_evolution_enabled",
        "connor_persona_micro_anchor_enabled",
        "connor_persona_extra", "connor_persona_extra_enabled", "tts_enabled",
        "tts_aion_voice", "tts_connor_voice",
        "ambient_voice_enabled", "ambient_voice_wake_word", "ambient_voice_stop_word",
        "ambient_voice_min_chars", "ambient_voice_interval_seconds", "ambient_voice_cooldown_seconds",
    }
    if include_models:
        allowed.update({"connor_model", "aion_model"})
    for key in allowed:
        if key in values:
            cfg[key] = values[key]
    if body.connor_persona is not None and body.connor_persona_sections is None:
        cfg["connor_persona_sections"] = {}
    if body.reply_order in ("aion", "connor", "random", "manual"):
        cfg["reply_order"] = body.reply_order
    if include_models and body.connor_model is not None:
        cfg["connor_model"] = body.connor_model or "Codex"
    if body.ambient_voice_wake_word is not None:
        cfg["ambient_voice_wake_word"] = (body.ambient_voice_wake_word or "").strip() or "现在立刻唤醒"
    if body.ambient_voice_stop_word is not None:
        cfg["ambient_voice_stop_word"] = (body.ambient_voice_stop_word or "").strip() or "结束立刻唤醒"
    if body.ambient_voice_min_chars is not None:
        cfg["ambient_voice_min_chars"] = _clamp_int(body.ambient_voice_min_chars, 500, 80, 2000)
    if body.ambient_voice_interval_seconds is not None:
        cfg["ambient_voice_interval_seconds"] = _clamp_int(body.ambient_voice_interval_seconds, 120, 20, 600)
    if body.ambient_voice_cooldown_seconds is not None:
        cfg["ambient_voice_cooldown_seconds"] = _clamp_int(body.ambient_voice_cooldown_seconds, 180, 30, 1800)
    return cfg


# ══════════════════════════════════════════════════
#  配置
# ══════════════════════════════════════════════════

def _public_chatroom_config(cfg: dict, room_id: str = "") -> dict:
    from config import window_effort, window_effort_explicit
    from config import load_worldbook, SETTINGS, normalize_codex_verbosity
    wb = load_worldbook()
    return {
        **cfg,
        "reasoning_effort": window_effort("room", room_id),
        "reasoning_effort_explicit": window_effort_explicit("room", room_id),
        "ai302_effort": window_effort("room", room_id, native=True),
        "ai302_effort_explicit": window_effort_explicit("room", room_id, native=True),
        "codex_verbosity": normalize_codex_verbosity(SETTINGS.get("codex_verbosity")),
        "connor_online": None,
        "ai_name": wb.get("ai_name", "AI"),
        "user_name": wb.get("user_name", "你"),
    }

@router.get("/config")
async def get_config():
    return _public_chatroom_config(load_chatroom_config())


@router.put("/config")
async def update_config(body: ConfigUpdate):
    cfg = _apply_config_update(load_chatroom_config(), body)
    save_chatroom_config(cfg)
    if body.ambient_voice_enabled is False:
        global _AMBIENT_ACTIVE_LISTENER
        if _AMBIENT_ACTIVE_LISTENER:
            _AMBIENT_ACTIVE_LISTENER = {}
            await _ambient_listener_broadcast()
    await broadcast_synced(manager, {
        "type": "chatroom_settings_updated",
        "data": {"room_id": None, "config": cfg},
    })
    return {"ok": True, "config": cfg}


@router.get("/ambient-voice/listener")
async def ambient_voice_listener_state():
    return {"ok": True, "listener": _ambient_listener_state()}


@router.post("/ambient-voice/claim")
async def ambient_voice_listener_claim(body: AmbientVoiceListenerClaim):
    global _AMBIENT_ACTIVE_LISTENER
    cfg = load_chatroom_config()
    if not cfg.get("ambient_voice_enabled"):
        return {"ok": False, "claimed": False, "reason": "disabled", "listener": _ambient_listener_state()}

    client_id = (body.client_id or "").strip()[:120]
    if not client_id:
        raise HTTPException(status_code=400, detail="client_id is required")

    now = time.time()
    _ambient_listener_prune(now)
    room_id = (body.room_id or "").strip()[:120]
    if room_id:
        try:
            roster = await _room_roster(room_id)
            if not resident_runtime.legacy_scene(roster):
                if _AMBIENT_ACTIVE_LISTENER.get("room_id") == room_id:
                    _AMBIENT_ACTIVE_LISTENER = {}
                    await _ambient_listener_broadcast()
                return {"ok": True, "claimed": False, "reason": "scene_restricted", "listener": _ambient_listener_state(now)}
        except residents.IdentityError:
            pass
    current = _AMBIENT_ACTIVE_LISTENER
    if current and current.get("client_id") != client_id and not body.takeover:
        return {"ok": True, "claimed": False, "reason": "occupied", "listener": _ambient_listener_state(now)}

    changed = (
        not current
        or current.get("client_id") != client_id
        or current.get("source") != (body.source or "browser").strip()[:40]
        or current.get("label") != (body.label or "").strip()[:80]
        or current.get("room_id") != (body.room_id or "").strip()[:120]
    )
    _AMBIENT_ACTIVE_LISTENER = {
        "client_id": client_id,
        "room_id": (body.room_id or "").strip()[:120],
        "source": (body.source or "browser").strip()[:40],
        "label": (body.label or "").strip()[:80],
        "updated_at": now,
    }
    if changed:
        await _ambient_listener_broadcast()
    return {"ok": True, "claimed": True, "listener": _ambient_listener_state(now)}


@router.post("/ambient-voice/release")
async def ambient_voice_listener_release(body: AmbientVoiceListenerRelease):
    global _AMBIENT_ACTIVE_LISTENER
    client_id = (body.client_id or "").strip()
    released = False
    _ambient_listener_prune()
    if client_id and _AMBIENT_ACTIVE_LISTENER.get("client_id") == client_id:
        _AMBIENT_ACTIVE_LISTENER = {}
        released = True
        await _ambient_listener_broadcast()
    return {"ok": True, "released": released, "listener": _ambient_listener_state()}


@router.get("/connor-status")
async def connor_status():
    online = await check_connor_online()
    return {"online": online}


# ══════════════════════════════════════════════════
#  聊天室附件上传
# ══════════════════════════════════════════════════

@router.post("/upload")
async def chatroom_upload(file: UploadFile = File(...)):
    """聊天室专用附件上传，保存到 Connor-Codex/uploads/YYYY-MM-DD/"""
    from document_attachments import (
        build_document_metadata,
        is_document_upload,
        validate_document_bytes,
    )

    content = await file.read()
    # 通用文档附件（第一版支持 .md / .txt）
    if is_document_upload(file.filename or "", file.content_type or ""):
        try:
            spec, text = validate_document_bytes(
                content, file.filename or "", file.content_type or ""
            )
        except ValueError as exc:
            return {"error": str(exc)}
        day_dir = _cr_upload_dir()
        fname = f"{time.time_ns()}{spec.ext}"
        fpath = day_dir / fname
        with fpath.open("xb") as stream:
            stream.write(content)
        url = f"/cr-uploads/{day_dir.name}/{fname}"
        return build_document_metadata(
            url=url,
            name=file.filename or fname,
            spec=spec,
            size_bytes=len(content),
            text=text,
        )

    base_type = (file.content_type or "").split(";")[0].strip()
    if base_type not in ALLOWED_UPLOAD_TYPES:
        return {"error": f"不支持的文件类型: {file.content_type}"}
    ext = mimetypes.guess_extension(base_type) or ".jpg"
    if ext == ".jpe":
        ext = ".jpg"
    if len(content) > 100 * 1024 * 1024:
        return {"error": "文件太大，最大 100MB"}
    day_dir = _cr_upload_dir()
    fname = f"{time.time_ns()}{ext}"
    fpath = day_dir / fname
    with fpath.open("xb") as stream:
        stream.write(content)
    url = f"/cr-uploads/{day_dir.name}/{fname}"
    return {"url": url, "type": file.content_type, "name": file.filename}


# ══════════════════════════════════════════════════
#  房间 CRUD
# ══════════════════════════════════════════════════

@router.get("/rooms")
async def list_rooms():
    cfg = load_chatroom_config()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT r.*, "
            "(SELECT COUNT(*) FROM chatroom_messages m WHERE m.room_id = r.id) AS message_count "
            "FROM chatroom_rooms r ORDER BY r.updated_at DESC"
        )
        rows = await cur.fetchall()
        result = []
        for r in rows:
            try:
                cur_roster = await scenes.roster(db, r["id"])
            except residents.IdentityError:
                cur_roster = None
            item = _room_with_model_defaults({**dict(r), **await _legacy_fields_or_blank(db, r["id"])}, cfg)
            item["context_limit"] = item.get("context_minutes", 30)
            result.append(_attach_group_metadata(item, cur_roster))
        return result


@router.get("/residents")
async def list_direct_residents():
    """可以开单聊的在住居民（原第二槽在前，其余按登记顺序），给页面列单聊对象用。原主槽的私聊在主私聊里。"""
    keys = [r.id for r in residents.DIRECTORY.active() if r.id != residents.PRIMARY]
    labels = _member_labels(keys)
    return [{"id": key, "name": labels[key]} for key in keys]


@router.get("/group-candidates")
async def list_group_candidates():
    """所有可以加入群聊的在住居民（含原两人与所有新居民），给自由组局与成员管理用。"""
    cfg = load_chatroom_config()
    active_list = list(residents.DIRECTORY.active())
    labels = _member_labels([r.id for r in active_list])
    result = []
    for rec in active_list:
        default_route = (
            (cfg.get("aion_model") or "").strip() if rec.id == residents.PRIMARY
            else ((cfg.get("connor_model") or "").strip() or "Codex") if rec.id == residents.COMPANION
            else rec.route
        )
        result.append({
            "id": rec.id,
            "name": labels[rec.id],
            "is_legacy": rec.id in residents.LEGACY_IDS,
            "route": default_route,
        })
    return result


def _group_options_projection(room_id: str, room_type: str, participant_ids=None) -> dict:
    if room_type != scenes.GROUP:
        return {}
    raw = group_room_options.get_room_options(room_id)
    proj = group_room_options.public_room_options(raw)
    proj["anonymous"] = group_anonymous.public_anonymous_state(raw, participant_ids)
    return proj


def _attach_group_metadata(room: dict, current_roster: scenes.Roster | None = None) -> dict:
    if room.get("type") != scenes.GROUP:
        return room
    out = dict(room)
    participant_ids = current_roster.ids if current_roster else None
    out["group_options"] = _group_options_projection(room["id"], room["type"], participant_ids)
    if current_roster is not None:
        speakers = current_roster.speakers
        labels = _member_labels(speakers)
        out["current_speakers"] = [{"id": key, "name": labels[key]} for key in speakers]
    return out


async def _room_members_payload(db, room_id: str) -> dict:
    current = await scenes.roster(db, room_id)
    cfg = load_chatroom_config()
    seen_ids = list(dict.fromkeys([
        *(s.member for s in current.stints),
        *(r.id for r in residents.DIRECTORY.active()),
    ]))
    labels = _member_labels(seen_ids)
    current_map = {s.member: s for s in current.current}
    members = []
    for stint in current.current:
        if stint.member == scenes.OWNER:
            continue
        rec = residents.DIRECTORY.history(stint.member)
        members.append({
            "id": stint.member,
            "name": labels[stint.member],
            "active": rec.active,
            "current": True,
            "position": stint.position,
            "joined_seq": stint.joined_seq,
            "model": stint.model,
            "persona": stint.persona,
            "is_legacy": stint.member in residents.LEGACY_IDS,
            "default_route": (
                (cfg.get("aion_model") or "").strip() if stint.member == residents.PRIMARY
                else ((cfg.get("connor_model") or "").strip() or "Codex") if stint.member == residents.COMPANION
                else rec.route
            ),
        })
    available = []
    for rec in residents.DIRECTORY.active():
        available.append({
            "id": rec.id,
            "name": labels[rec.id],
            "is_legacy": rec.id in residents.LEGACY_IDS,
            "in_room": rec.id in current_map,
            "route": (
                (cfg.get("aion_model") or "").strip() if rec.id == residents.PRIMARY
                else ((cfg.get("connor_model") or "").strip() or "Codex") if rec.id == residents.COMPANION
                else rec.route
            ),
        })
    legacy_models = _room_with_model_defaults(scenes.legacy_room_fields(current), cfg)
    return {
        "room_id": room_id,
        "kind": current.kind,
        "version": current.version,
        "member_version": current.version,
        "members": members,
        "available": available,
        "current_speakers": [{"id": key, "name": labels[key]} for key in current.speakers],
        "legacy_scene": resident_runtime.legacy_scene(current),
        "resident_effort_routes": _resident_effort_routes(current),
        "aion_model": legacy_models["aion_model"],
        "connor_model": legacy_models["connor_model"],
    }


@router.get("/rooms/{room_id}/members")
async def get_room_members(room_id: str):
    async with get_db() as db:
        row = await (await db.execute("SELECT id FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="房间不存在")
        try:
            return await _room_members_payload(db, room_id)
        except residents.IdentityError as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@router.post("/rooms/{room_id}/members")
async def add_room_member(room_id: str, body: MemberAdd):
    member_id = str(body.member_id or "").strip()
    if not member_id or member_id == scenes.OWNER:
        raise HTTPException(status_code=400, detail="请选择一位在住居民")
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            row = await (await db.execute("SELECT id, type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="房间不存在")
            if row[1] != scenes.GROUP:
                raise HTTPException(status_code=400, detail="只有群聊可以增减成员")
            current = await scenes.roster(db, room_id)
            if member_id in current.ids:
                raise HTTPException(status_code=409, detail="这位居民已经在这个群聊里了")
            model = str(body.model or "").strip()
            if model and (member_id not in residents.LEGACY_IDS or not resident_runtime.legacy_scene(current)):
                if member_id in residents.LEGACY_IDS:
                    resident_runtime.require_scene_route(model)
                else:
                    resident_runtime.require_companion_route(model)
            await scenes.join(db, room_id, member_id, model=model, persona=str(body.persona or ""))
            payload = await _room_members_payload(db, room_id)
            fields = await _legacy_fields_or_blank(db, room_id)
            await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (time.time(), room_id))
            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except (residents.IdentityError, resident_runtime.RouteError) as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
    group_anonymous.ensure_member_alias(room_id, member_id)
    native_working_memory.clear("room", room_id)
    if not payload["legacy_scene"] and _AMBIENT_ACTIVE_LISTENER.get("room_id") == room_id:
        _AMBIENT_ACTIVE_LISTENER.clear()
        await _ambient_listener_broadcast()
    group_options = _group_options_projection(room_id, scenes.GROUP, ("user", *(m["id"] for m in payload["members"])))
    await manager.broadcast({"type": "chatroom_room_updated", "data": {
        "id": room_id, **fields,
        "aion_model": payload["aion_model"],
        "connor_model": payload["connor_model"],
        "current_speakers": payload["current_speakers"],
        "legacy_scene": payload["legacy_scene"],
        "resident_effort_routes": payload["resident_effort_routes"],
        "group_options": group_options,
    }})
    return {"ok": True, **payload, "group_options": group_options}


@router.delete("/rooms/{room_id}/members/{member_id}")
async def remove_room_member(room_id: str, member_id: str):
    target = str(member_id or "").strip()
    if not target or target == scenes.OWNER:
        raise HTTPException(status_code=400, detail="不能移除当前用户")
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            row = await (await db.execute("SELECT id, type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="房间不存在")
            if row[1] != scenes.GROUP:
                raise HTTPException(status_code=400, detail="只有群聊可以增减成员")
            current = await scenes.roster(db, room_id)
            if target not in current.ids:
                raise HTTPException(status_code=404, detail="这位居民不在当前群聊中")
            remaining_ai = [s.member for s in current.current if s.member not in (scenes.OWNER, target)]
            if not remaining_ai:
                raise HTTPException(status_code=400, detail="群聊至少保留一位居民")
            await scenes.leave(db, room_id, target)
            payload = await _room_members_payload(db, room_id)
            fields = await _legacy_fields_or_blank(db, room_id)
            await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (time.time(), room_id))
            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except residents.IdentityError as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
    native_working_memory.clear("room", room_id)
    group_options = _group_options_projection(room_id, scenes.GROUP, ("user", *(m["id"] for m in payload["members"])))
    await manager.broadcast({"type": "chatroom_room_updated", "data": {
        "id": room_id, **fields,
        "aion_model": payload["aion_model"],
        "connor_model": payload["connor_model"],
        "current_speakers": payload["current_speakers"],
        "legacy_scene": payload["legacy_scene"],
        "resident_effort_routes": payload["resident_effort_routes"],
        "group_options": group_options,
    }})
    return {"ok": True, **payload, "group_options": group_options}


@router.patch("/rooms/{room_id}/members/{member_id}")
async def update_room_member_override(room_id: str, member_id: str, body: MemberOverrideUpdate):
    target = str(member_id or "").strip()
    if not target or target == scenes.OWNER:
        raise HTTPException(status_code=400, detail="不支持修改该成员覆盖")
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            row = await (await db.execute("SELECT id, type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="房间不存在")
            current = await scenes.roster(db, room_id)
            if target not in current.ids:
                raise HTTPException(status_code=404, detail="这位居民不在当前群聊中")
            model_val = body.model.strip() if body.model is not None else None
            if model_val and (target not in residents.LEGACY_IDS or not resident_runtime.legacy_scene(current)):
                if target in residents.LEGACY_IDS:
                    resident_runtime.require_scene_route(model_val)
                else:
                    resident_runtime.require_companion_route(model_val)
            await scenes.set_override(db, room_id, target, model=model_val, persona=body.persona)
            payload = await _room_members_payload(db, room_id)
            fields = await _legacy_fields_or_blank(db, room_id)
            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except (residents.IdentityError, resident_runtime.RouteError) as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
    native_working_memory.clear("room", room_id)
    await manager.broadcast({"type": "chatroom_room_updated", "data": {
        "id": room_id, **fields,
        "aion_model": payload["aion_model"],
        "connor_model": payload["connor_model"],
        "current_speakers": payload["current_speakers"],
        "legacy_scene": payload["legacy_scene"],
        "resident_effort_routes": payload["resident_effort_routes"],
    }})
    return {"ok": True, **payload, "resident_direct": fields["resident_direct"]}


async def _room_current_max_seq(db) -> int:
    row = await (await db.execute("SELECT value FROM chatroom_message_seq WHERE id = 1")).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


@router.get("/rooms/{room_id}/anonymous")
async def get_room_anonymous(room_id: str):
    async with get_db() as db:
        row = await (await db.execute("SELECT id, type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="房间不存在")
        if row[1] != scenes.GROUP:
            raise HTTPException(status_code=400, detail="只有群聊支持匿名模式")
        cur_roster = await scenes.roster(db, room_id)
    opt = group_room_options.get_room_options(room_id)
    return {
        "room_id": room_id,
        "anonymous": group_anonymous.public_anonymous_state(opt, cur_roster.ids),
        "history": opt.get("anonymous_history") or [],
    }


@router.post("/rooms/{room_id}/anonymous/start")
async def start_room_anonymous(room_id: str):
    async with get_db() as db:
        row = await (await db.execute("SELECT id, type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="房间不存在")
        if row[1] != scenes.GROUP:
            raise HTTPException(status_code=400, detail="只有群聊支持匿名模式")
        cur_roster = await scenes.roster(db, room_id)
        max_seq = await _room_current_max_seq(db)
    if group_anonymous.get_active_session(room_id):
        raise HTTPException(status_code=409, detail="这个群聊已经在匿名讨论中")
    if has_active_generation("chatroom", room_id):
        # 正在回复的那一位已经以真实身份出现在输入提示里，此时开启会让它的代号与真实身份对上。
        raise HTTPException(status_code=409, detail="有人正在回复，等这一轮说完再开启匿名")
    try:
        session = group_anonymous.start_anonymous(room_id, cur_roster.ids, max_seq)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    native_working_memory.clear("room", room_id)
    opt = group_room_options.get_room_options(room_id)
    public_view = group_anonymous.public_anonymous_state(opt, cur_roster.ids)
    # 这条系统提示会进所有居民的上下文：只说规则，不写主人的代号（主人的代号只在本人界面横幅与提示里显示）。
    notice = await _chatroom_sys_msg(
        room_id,
        "🎭 已开启匿名讨论模式：所有参与者均以匿名代号发言，结束匿名后可揭晓真实身份。",
    )
    group_options = _group_options_projection(room_id, scenes.GROUP, cur_roster.ids)
    await manager.broadcast({"type": "chatroom_room_updated", "data": {
        "id": room_id, "group_options": group_options,
    }})
    return {"ok": True, "anonymous": public_view, "group_options": group_options, "notice": notice, "session_id": session["session_id"]}


@router.post("/rooms/{room_id}/anonymous/reveal")
async def reveal_room_anonymous(room_id: str):
    async with get_db() as db:
        row = await (await db.execute("SELECT id, type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="房间不存在")
        if row[1] != scenes.GROUP:
            raise HTTPException(status_code=400, detail="只有群聊支持匿名模式")
        cur_roster = await scenes.roster(db, room_id)
        max_seq = await _room_current_max_seq(db)
    try:
        record = group_anonymous.reveal_anonymous(room_id, max_seq)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    native_working_memory.clear("room", room_id)
    all_ids = list(dict.fromkeys([*cur_roster.ids, *record["aliases"].keys()]))
    labels = _member_labels(all_ids)
    summary = group_anonymous.format_reveal_summary(record["aliases"], labels)
    notice = await _chatroom_sys_msg(room_id, summary)
    group_options = _group_options_projection(room_id, scenes.GROUP, cur_roster.ids)
    reveal_payload = {
        "room_id": room_id,
        "session_id": record["session_id"],
        "started_seq": record["started_seq"],
        "ended_seq": record["ended_seq"],
        "aliases": record["aliases"],
        "labels": {pid: labels.get(pid, pid) for pid in record["aliases"]},
        "summary": summary,
        "group_options": group_options,
    }
    await manager.broadcast({"type": "chatroom_anonymous_revealed", "data": reveal_payload})
    await manager.broadcast({"type": "chatroom_room_updated", "data": {
        "id": room_id, "group_options": group_options,
    }})
    return {"ok": True, **reveal_payload, "notice": notice}


def _mask_messages_for_room(room_id: str, messages: list[dict]) -> list[dict]:
    opt = group_room_options.get_room_options(room_id)
    if not opt.get("anonymous") and not opt.get("anonymous_history"):
        return messages
    return [group_anonymous.mask_message_for_client(m, opt) for m in messages]


def _validate_group_option_inputs(speak_mode: str | None, length_preset: str | None) -> None:
    if speak_mode is not None and str(speak_mode).strip().lower() not in group_room_options.SPEAK_MODES:
        raise HTTPException(status_code=400, detail=f"不支持的发言模式：{speak_mode}")
    if length_preset is not None and str(length_preset).strip().lower() not in group_room_options.LENGTH_PRESETS:
        raise HTTPException(status_code=400, detail=f"不支持的篇幅档位：{length_preset}")


def _mask_message_for_room(msg: dict) -> dict:
    """单条消息接口回包（编辑、星标、评价）与列表同一投影。"""
    room_id = str((msg or {}).get("room_id") or "")
    return _mask_messages_for_room(room_id, [msg])[0] if room_id else msg


_ANON_EVENT_SUFFIXES = ("start", "chunk", "done", "status", "failed", "skipped", "reset")


def _mask_sse_event(room_id: str, data: dict) -> dict:
    """匿名未揭晓期间在 SSE 出口统一掩码，内部数据库与 GenerationQueue 仍使用真实参与者 ID。"""
    if not isinstance(data, dict):
        return data
    opt = group_room_options.get_room_options(room_id)
    anon = opt.get("anonymous")
    if not isinstance(anon, dict) or not anon.get("active"):
        return data
    aliases = anon.get("aliases") or {}
    out = dict(data)
    evt_type = str(out.get("type") or "")
    for legacy_prefix in residents.LEGACY_IDS:
        for suffix in _ANON_EVENT_SUFFIXES:
            if evt_type == f"{legacy_prefix}_{suffix}":
                out["type"] = f"resident_{suffix}"
                break
    sender = str(out.get("sender") or "")
    if sender and sender not in ("user", "system"):
        alias = str(aliases.get(sender) or "匿名成员")
        out["sender"] = f"anon:{alias}"
        out["anonymous"] = True
        out["anonymous_alias"] = alias
    elif sender == "user":
        alias = str(aliases.get("user") or "匿名成员")
        out["anonymous"] = True
        out["anonymous_alias"] = alias
    if isinstance(out.get("message"), dict):
        out["message"] = group_anonymous.mask_message_for_client(out["message"], opt)
    if isinstance(out.get("messages"), list):
        out["messages"] = [
            group_anonymous.mask_message_for_client(m, opt) if isinstance(m, dict) else m
            for m in out["messages"]
        ]
    if out.get("type") == "debug" and isinstance(out.get("debug"), dict):
        dbg = dict(out["debug"])
        dbg.pop("model_key", None)
        dbg.pop("model", None)
        dbg["anonymous"] = True
        out["debug"] = dbg
    return out


async def _legacy_fields_or_blank(db, room_id: str) -> dict:
    """房间列表是主人视图：成员异常的房仍列出，只是不翻译覆盖字段、不列成员。

    members 是给页面显示名字与头像的成员投影（含已离开的，按房内顺序），不参与身份判断；
    legacy_scene 直接复用 resident_runtime.legacy_scene，供前后端共用唯一权限口径。
    """
    try:
        current = await scenes.roster(db, room_id)
    except residents.IdentityError:
        return {**scenes.legacy_room_fields(None), "members": [], "legacy_scene": False,
                "resident_effort_routes": [], "resident_direct": None}
    seen = list(dict.fromkeys(s.member for s in sorted(current.stints, key=lambda s: (s.position, s.joined_seq))))
    labels = _member_labels(seen)
    direct = None
    if current.kind == scenes.DIRECT and current.speakers and not resident_runtime.legacy_scene(current):
        actor = current.speakers[0]
        stint = current.stint(actor)
        direct = {"id": actor, "model": stint.model, "default_route": residents.DIRECTORY.history(actor).route,
                  "updated_at": stint.updated_at}
    return {**scenes.legacy_room_fields(current),
            "resident_direct": direct,
            **({"steward": True} if steward.designated(current) else {}),
            "member_version": current.version,
            "legacy_scene": resident_runtime.legacy_scene(current),
            "resident_effort_routes": _resident_effort_routes(current),
            "members": [{"id": key, "name": labels[key]} for key in seen]}


def _resident_effort_routes(current_roster: scenes.Roster | None) -> list[str]:
    """非 legacy_scene 房间里当前在场可发言居民（含岚和 Lumi）的实际执行线路键，供房间设置判断推理强度档位；
    单条无效时跳过，不阻塞打开设置。legacy_scene 房间由表单可见下拉框实时决定，返回空列表。"""
    if current_roster is None or resident_runtime.legacy_scene(current_roster):
        return []
    keys: list[str] = []
    for actor in current_roster.speakers:
        try:
            if actor in residents.LEGACY_IDS:
                stint_model = (current_roster.stint(actor).model or "").strip()
                if actor == residents.PRIMARY:
                    selected = _resolve_aion_model(room={f"{residents.PRIMARY}_model": stint_model})
                else:
                    selected = _resolve_connor_model(room={f"{residents.COMPANION}_model": stint_model})
                key = resident_runtime.require_scene_route(selected)
            else:
                key = resident_runtime.resident_route(current_roster, actor)
        except (residents.IdentityError, resident_runtime.RouteError):
            continue
        if key not in keys:
            keys.append(key)
    return keys


@router.get("/rooms/{room_id}/settings")
async def get_room_settings(room_id: str):
    """One RTT for the setting panel's authoritative room and global values."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        row = await cur.fetchone()
        fields = await _legacy_fields_or_blank(db, room_id) if row else {}
        try:
            cur_roster = await scenes.roster(db, room_id) if row else None
        except residents.IdentityError:
            cur_roster = None
    if not row:
        raise HTTPException(status_code=404, detail="房间不存在")
    cfg = load_chatroom_config()
    room = _room_with_model_defaults({**dict(row), **fields}, cfg)
    room["context_limit"] = room.get("context_minutes", 30)
    room = _attach_group_metadata(room, cur_roster)
    if room.get("steward"):
        room["steward_sentinel_route"] = config.effective_steward_sentinel_route()
    public_cfg = _public_chatroom_config({
        **cfg,
        "aion_model": room["aion_model"],
        "connor_model": room["connor_model"],
    }, room_id)
    if room.get("steward"):
        public_cfg["dtmaas_ready"] = bool(config.get_key("dtmaas"))
    return {"room": room, "config": public_cfg}


@router.patch("/rooms/{room_id}/settings")
async def patch_room_settings(room_id: str, body: ChatroomSettingsUpdate):
    """Save all visible setting fields in one idempotent request."""
    base_cfg = load_chatroom_config()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        if not await cur.fetchone():
            raise HTTPException(status_code=404, detail="房间不存在")

        try:
            room_roster = await scenes.roster(db, room_id)
        except residents.IdentityError:
            room_roster = None
        is_legacy_scene = room_roster is not None and resident_runtime.legacy_scene(room_roster)
        is_steward_room = room_roster is not None and steward.designated(room_roster)
        # 非 legacy_scene 房间禁止修改全局 chatroom_config.json，也忽略旧表单提交的成对模型/跨窗字段。
        cfg = _apply_config_update(dict(base_cfg), body, include_models=False) if is_legacy_scene else base_cfg
        if is_steward_room and body.steward_sentinel_route is not None:
            normalized_route = config.normalize_steward_sentinel_route(body.steward_sentinel_route)
            config.SETTINGS["steward_sentinel_route"] = normalized_route
            config.save_settings()

        sets, values = [], []
        if body.title is not None:
            sets.append("title=?")
            values.append(body.title)
        if body.context_limit is not None:
            sets.append("context_minutes=?")
            values.append(_clamp_int(body.context_limit, 30, 1, 500))
        if body.ai_chat_rounds is not None:
            sets.append("ai_chat_rounds=?")
            values.append(_clamp_int(body.ai_chat_rounds, 1, 1, 20))
        if is_legacy_scene:
            # 旧客户端的成对模型字段翻译为对应成员的房间覆盖；不在房内的成员直接忽略。
            legacy_models = {residents.PRIMARY: (body.aion_model, ""), residents.COMPANION: (body.connor_model, "Codex")}
            if any(value is not None for value, _ in legacy_models.values()):
                for member, (value, fallback) in legacy_models.items():
                    if value is not None and member in room_roster.ids:
                        await scenes.set_override(db, room_id, member, model=(value or "").strip() or fallback)
            if body.include_cross_messages is not None:
                sets.append("include_cross_messages=?")
                values.append(int(bool(body.include_cross_messages)))
            if body.include_peer_dm is not None:
                sets.append("include_peer_dm=?")
                values.append(int(bool(body.include_peer_dm)))
        if sets:
            sets.append("updated_at=?")
            values.extend([time.time(), room_id])
            await db.execute(f"UPDATE chatroom_rooms SET {', '.join(sets)} WHERE id=?", values)

        # Atomic file replacement happens before the DB commit.  A failed file
        # write therefore rolls back the room update instead of reporting a
        # misleading partial success.
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        row_after = await cur.fetchone()
        try:
            cur_roster = await scenes.roster(db, room_id)
        except residents.IdentityError:
            cur_roster = None
        if row_after and row_after["type"] == scenes.GROUP and any(
            v is not None for v in (body.speak_mode, body.length_preset, body.scene_context)
        ):
            try:
                group_room_options.update_room_options(
                    room_id,
                    speak_mode=body.speak_mode,
                    length_preset=body.length_preset,
                    scene_context=body.scene_context,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        room = _room_with_model_defaults(
            {**dict(row_after), **await _legacy_fields_or_blank(db, room_id)}, cfg)
        room["context_limit"] = room.get("context_minutes", 30)
        room = _attach_group_metadata(room, cur_roster)
        room["resident_effort_routes"] = _resident_effort_routes(cur_roster)
        if room.get("steward"):
            room["steward_sentinel_route"] = config.effective_steward_sentinel_route()
        public_cfg = _public_chatroom_config({
            **cfg,
            "aion_model": room["aion_model"],
            "connor_model": room["connor_model"],
        }, room_id)
        if room.get("steward"):
            public_cfg["dtmaas_ready"] = bool(config.get_key("dtmaas"))
        payload = {"room_id": room_id, "room": room, "config": public_cfg}
        sync_event = {"type": "chatroom_settings_updated", "data": payload}
        seq = await append_sync_event(db, sync_event)
        if is_legacy_scene:
            save_chatroom_config(cfg)
        await db.commit()

    if (
        (is_legacy_scene and any(v is not None for v in (body.include_cross_messages, body.include_peer_dm, body.aion_model, body.connor_model)))
        or any(v is not None for v in (body.speak_mode, body.length_preset, body.scene_context))
    ):
        native_working_memory.clear("room", room_id)
    # The HTTP save result no longer waits for every WebSocket client.
    spawn_generation_task(manager.broadcast(attach_sync_seq(sync_event, seq)))
    spawn_generation_task(manager.broadcast({"type": "chatroom_room_updated", "data": {
        "id": room_id,
        "title": room.get("title"),
        "context_limit": room.get("context_limit"),
        "context_minutes": room.get("context_minutes"),
        "ai_chat_rounds": room.get("ai_chat_rounds"),
        "aion_model": room.get("aion_model"),
        "connor_model": room.get("connor_model"),
        "include_cross_messages": room.get("include_cross_messages"),
        "include_peer_dm": room.get("include_peer_dm"),
        **({"member_version": room["member_version"]} if "member_version" in room else {}),
        "legacy_scene": room.get("legacy_scene"),
        "resident_direct": room.get("resident_direct"),
        "resident_effort_routes": room.get("resident_effort_routes"),
        **({"group_options": room["group_options"]} if "group_options" in room else {}),
        **({"current_speakers": room["current_speakers"]} if "current_speakers" in room else {}),
    }}))
    return {"ok": True, **payload}


@router.post("/rooms")
async def create_room(body: RoomCreate):
    import scene_migration
    if body.type not in scene_migration.LEGACY_ROSTERS or (body.resident and body.type != scenes.DIRECT):
        raise residents.IdentityError()
    if body.members is not None and body.type != scenes.GROUP:
        raise HTTPException(status_code=400, detail="只有群聊支持指定初始成员")
    # 先核对再建房：建好房间后才发现档位无效，会留下一个没有设置、客户端又报失败的房间。
    _validate_group_option_inputs(body.speak_mode, body.length_preset)
    now = time.time()
    room_id = f"cr_{int(now * 1000)}"
    cfg = load_chatroom_config()
    aion_model = (cfg.get("aion_model") or "").strip()
    connor_model = (cfg.get("connor_model") or "").strip() or "Codex"
    include_cross_messages = bool(body.include_cross_messages)
    include_peer_dm = bool(body.include_peer_dm)

    async with get_db() as db:
        # 旧房型的默认成员由建房触发器在同一事务写入；这里只补各自的默认线路覆盖。
        await db.execute(
            "INSERT INTO chatroom_rooms (id, title, type, include_cross_messages, include_peer_dm, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (room_id, body.title, body.type, int(include_cross_messages), int(include_peer_dm), now, now),
        )
        room_roster = await scenes.roster(db, room_id)
        if body.resident:
            # 单聊对象按居民登记与成员表定下：不是原第二槽就在同一事务里换成这位居民。
            room_roster = await scenes.open_direct(db, room_id, body.resident.strip())
        elif body.members is not None and body.type == scenes.GROUP:
            try:
                room_roster = await scenes.open_group(db, room_id, body.members)
            except residents.IdentityError as exc:
                await db.rollback()
                raise HTTPException(status_code=400, detail=str(exc))
        for member, model in ((residents.PRIMARY, aion_model), (residents.COMPANION, connor_model)):
            if member in room_roster.ids:
                await scenes.set_override(db, room_id, member, model=model)
        fields = await _legacy_fields_or_blank(db, room_id)
        try:
            import window_toc
            await window_toc.ensure_scope_initialized(db, "chatroom", room_id, msgs=[])
        except Exception:
            pass
        await db.commit()

    if body.type == scenes.GROUP and any(
        v is not None for v in (body.speak_mode, body.length_preset, body.scene_context)
    ):
        try:
            group_room_options.update_room_options(
                room_id,
                speak_mode=body.speak_mode,
                length_preset=body.length_preset,
                scene_context=body.scene_context,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    room = _room_with_model_defaults({
        "id": room_id, "title": body.title, "type": body.type, **fields,
        "include_cross_messages": include_cross_messages,
        "include_peer_dm": include_peer_dm,
        "context_limit": 30, "context_minutes": 30, "ai_chat_rounds": 1,
        "created_at": now, "updated_at": now, "message_count": 0,
    }, cfg)
    room = _attach_group_metadata(room, room_roster)
    await manager.broadcast({"type": "chatroom_room_created", "data": room})
    return room


@router.put("/rooms/{room_id}")
async def update_room(room_id: str, body: RoomUpdate):
    _validate_group_option_inputs(body.speak_mode, body.length_preset)
    room_type = scenes.GROUP
    async with get_db() as db:
        row = await (await db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
        if row:
            room_type = row[0]
        sets, vals = [], []
        for field in ["title", "ai_chat_rounds"]:
            v = getattr(body, field, None)
            if v is not None:
                sets.append(f"{field}=?")
                vals.append(v)
        context_limit = body.context_limit if body.context_limit is not None else body.context_minutes
        if context_limit is not None:
            sets.append("context_minutes=?")
            vals.append(context_limit)
        if body.include_cross_messages is not None:
            sets.append("include_cross_messages=?")
            vals.append(int(bool(body.include_cross_messages)))
        if body.include_peer_dm is not None:
            sets.append("include_peer_dm=?")
            vals.append(int(bool(body.include_peer_dm)))
        if sets:
            sets.append("updated_at=?")
            vals.append(time.time())
            vals.append(room_id)
            await db.execute(f"UPDATE chatroom_rooms SET {', '.join(sets)} WHERE id=?", vals)
            await db.commit()
    group_opt_changed = room_type == scenes.GROUP and any(
        v is not None for v in (body.speak_mode, body.length_preset, body.scene_context)
    )
    if group_opt_changed:
        try:
            group_room_options.update_room_options(
                room_id,
                speak_mode=body.speak_mode,
                length_preset=body.length_preset,
                scene_context=body.scene_context,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    payload = {"id": room_id, **body.model_dump(exclude_none=True)}
    if context_limit is not None:
        payload["context_limit"] = context_limit
        payload["context_minutes"] = context_limit
    if body.include_cross_messages is not None:
        payload["include_cross_messages"] = bool(body.include_cross_messages)
    if body.include_peer_dm is not None:
        payload["include_peer_dm"] = bool(body.include_peer_dm)
    if group_opt_changed:
        payload["group_options"] = _group_options_projection(room_id, room_type)
    if body.include_cross_messages is not None or body.include_peer_dm is not None or group_opt_changed:
        native_working_memory.clear("room", room_id)
    await manager.broadcast({"type": "chatroom_room_updated", "data": payload})
    return {"ok": True}


@router.delete("/rooms/{room_id}")
async def delete_room(room_id: str):
    source_tags = set()
    import window_toc
    async with get_db() as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT id FROM chatroom_messages WHERE room_id=?", (room_id,))
        msg_ids = [row[0] for row in await cur.fetchall()]
        source_tags = {f"chatroom:{mid}" for mid in msg_ids}
        await db.execute("DELETE FROM post_sentinel_jobs WHERE parent_id=?", (room_id,))
        if msg_ids:
            for chunk_start in range(0, len(msg_ids), 100):
                chunk = msg_ids[chunk_start:chunk_start + 100]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(f"DELETE FROM post_sentinel_jobs WHERE message_id IN ({placeholders})", tuple(chunk))
        await db.execute("DELETE FROM chatroom_rooms WHERE id=?", (room_id,))
        # 清理锚点（记忆跨房间共享，不随房间删除）
        await db.execute("DELETE FROM chatroom_digest_anchors WHERE room_id=?", (room_id,))
        await window_toc.delete_scope_in_tx(db, "chatroom", room_id)
        await db.commit()
    native_working_memory.clear("room", room_id)
    group_room_options.delete_room_options(room_id)
    window_toc.cancel_scope_runtime("chatroom", room_id)
    try:
        import post_sentinel
        await post_sentinel.prune_sources(source_tags, parent_id=room_id)
    except Exception:
        pass
    await manager.broadcast({"type": "chatroom_room_deleted", "data": {"id": room_id}})
    return {"ok": True}


@router.get("/rooms/{room_id}")
async def get_room(room_id: str):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        row = await cur.fetchone()
        if not row:
            return {"error": "房间不存在"}
        room = {**dict(row), **await _legacy_fields_or_blank(db, room_id)}
        try:
            cur_roster = await scenes.roster(db, room_id)
        except residents.IdentityError:
            cur_roster = None
        room["context_limit"] = room.get("context_minutes", 30)
        raw_cross = room.get("include_cross_messages")
        include_cross = True if raw_cross is None else bool(raw_cross)
        room["include_cross_messages"] = include_cross
        raw_peer_dm = room.get("include_peer_dm")
        room["include_peer_dm"] = include_cross if raw_peer_dm is None else bool(raw_peer_dm)
        return _attach_group_metadata(room, cur_roster)


# ══════════════════════════════════════════════════
#  消息
# ══════════════════════════════════════════════════

@router.get("/rooms/{room_id}/messages")
async def list_messages(
    room_id: str,
    limit: int = Query(50, ge=1, le=500),
    before: Optional[float] = Query(None),
    before_id: Optional[str] = Query(None),
    after: Optional[float] = Query(None),
    after_id: Optional[str] = Query(None),
):
    from message_paging import fetch_message_page

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        rows = await fetch_message_page(
            db,
            table="chatroom_messages",
            scope_col="room_id",
            scope_id=room_id,
            limit=limit,
            before=before,
            before_id=before_id,
            after=after,
            after_id=after_id,
        )
        return _mask_messages_for_room(room_id, [_chatroom_message_dict(r) for r in rows])


def _like_escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _chatroom_message_dict(row: aiosqlite.Row) -> dict:
    d = dict(row)
    if d["sender"] in ("connor", "aion"):
        # Older scheduled replies can contain an unprocessed image command.
        d["content"], _, _ = extract_image_command(d["content"] or "")
    d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
    return d


@router.get("/rooms/{room_id}/messages/search")
async def search_messages(room_id: str, q: str = Query(..., min_length=1, max_length=80), limit: int = Query(50, ge=1, le=100)):
    keyword = q.strip()
    if not keyword:
        return {"items": []}
    like = f"%{_like_escape(keyword)}%"
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM chatroom_messages "
            "WHERE room_id=? AND COALESCE(content,'') LIKE ? ESCAPE '\\' "
            "ORDER BY created_at DESC LIMIT ?",
            (room_id, like, limit),
        )
        rows = await cur.fetchall()
    return {"items": _mask_messages_for_room(room_id, [_chatroom_message_dict(r) for r in rows])}


@router.get("/rooms/{room_id}/messages/around/{msg_id}")
async def messages_around(room_id: str, msg_id: str, before_count: int = Query(60, ge=10, le=200), after_count: int = Query(30, ge=0, le=100)):
    from message_paging import fetch_messages_around

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        rows, found, has_more_older, has_more_newer = await fetch_messages_around(
            db,
            table="chatroom_messages",
            scope_col="room_id",
            scope_id=room_id,
            msg_id=msg_id,
            before_count=before_count,
            after_count=after_count,
        )
        if not found:
            return {"ok": False, "error": "message not found", "messages": []}

    messages = _mask_messages_for_room(room_id, [_chatroom_message_dict(r) for r in rows])
    return {
        "ok": True,
        "target_id": msg_id,
        "messages": messages,
        "has_more_older": has_more_older,
        "has_more_newer": has_more_newer,
    }


@router.delete("/messages/{msg_id}")
async def delete_message(msg_id: str):
    row = None
    toc_changed = False
    import window_toc
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT room_id FROM chatroom_messages WHERE id=?", (msg_id,))
        row = await cur.fetchone()
        if not row:
            await db.rollback()
        else:
            await db.execute("DELETE FROM post_sentinel_jobs WHERE message_id=?", (msg_id,))
            event = await delete_room_message(db, row["room_id"], msg_id)
            toc_changed = await window_toc.apply_messages_changed_in_tx(
                db, "chatroom", row["room_id"], deleted_msg_ids=[msg_id]
            )
            await db.commit()
    if row:
        native_working_memory.clear("room", row["room_id"])
        await broadcast_synced(manager, event)
        try:
            import post_sentinel
            await post_sentinel.prune_sources({f"chatroom:{msg_id}"})
        except Exception:
            pass
        if toc_changed:
            await window_toc.notify_toc_updated("chatroom", row["room_id"])
    return {"ok": True}


@router.put("/messages/{msg_id}")
async def update_message(msg_id: str, body: MsgUpdate):
    """原位改正 AI 回复或管家私聊记录，不重放命令或删除后续。"""
    notice = ""
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="内容不能为空")
    import window_toc
    toc_changed = False
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        msg = await cur.fetchone()
        if not msg:
            await db.rollback()
            raise HTTPException(status_code=404, detail="消息不存在")
        if msg["sender"] == "user" and steward.designated(await scenes.roster(db, msg["room_id"])):
            await scenes.check_room(db, msg["room_id"], "user", expected=scenes.DIRECT)
            if body.original != msg["content"]:
                await db.rollback()
                raise HTTPException(409, "记录已变化，请刷新后再修改")
            if body.content != msg["content"]:
                notice = await steward.edit(db, msg, body.content)
        else:
            if msg["sender"] in ("user", "system") or _mask_message_for_room(dict(msg)).get("anonymous_masked"):
                await db.rollback()
                raise HTTPException(status_code=400, detail="这条消息不能原位编辑")
            try:
                room_roster = await scenes.roster(db, msg["room_id"])
                room_roster.require_author(msg["sender"], msg["seq"])
            except residents.IdentityError:
                await db.rollback()
                raise HTTPException(status_code=400, detail="这条消息不能原位编辑") from None
        data = _chatroom_message_dict(msg)
        data["content"] = body.content
        event = await update_room_message(db, data, content=body.content)
        toc_changed = await window_toc.apply_messages_changed_in_tx(
            db, "chatroom", data["room_id"], edited_msg_ids=[msg_id]
        )
        await db.commit()
    native_working_memory.clear("room", data["room_id"])
    await broadcast_synced(manager, event)
    if toc_changed:
        await window_toc.notify_toc_updated("chatroom", data["room_id"])
    return {"ok": True, **({"notice": notice} if notice else {}), "message": _mask_message_for_room(data)}


# ── 星标消息 ─────────────────────────────────────
@router.patch("/messages/{msg_id}/star")
async def toggle_star_message(msg_id: str):
    """切换聊天室消息的星标状态"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="message not found")
        new_val = 0 if (row["starred"] or 0) else 1
        data = _chatroom_message_dict({**dict(row), "starred": new_val})
        event = await update_room_message(db, data, starred=new_val)
        await db.commit()
    await broadcast_synced(manager, event)
    return {"ok": True, "starred": new_val, "message": _mask_message_for_room(data)}


@router.get("/rooms/{room_id}/starred-messages")
async def list_starred_messages(room_id: str):
    """获取指定房间的星标消息，按时间倒序"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT m.*, r.title AS room_title FROM chatroom_messages m "
            "LEFT JOIN chatroom_rooms r ON m.room_id = r.id "
            "WHERE m.room_id=? AND m.starred=1 ORDER BY m.created_at DESC",
            (room_id,),
        )
        rows = await cur.fetchall()
    return _mask_messages_for_room(room_id, [_chatroom_message_dict(r) for r in rows])


@router.patch("/messages/{msg_id}/feedback")
async def update_message_feedback(msg_id: str, body: MessageFeedbackUpdate):
    rating = (body.rating or "").strip().lower()
    reason = (body.reason or "").strip()
    if rating not in ("like", "dislike"):
        raise HTTPException(status_code=400, detail="rating must be like or dislike")
    if not reason:
        raise HTTPException(status_code=400, detail="reason is required")
    now = time.time()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT m.*, r.type AS room_type FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id WHERE m.id=?",
            (msg_id,),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="message not found")
        # 评价进入人格演化，只对原有两个槽位且当时在场署名的消息开放。
        try:
            room_roster = await scenes.roster(db, row["room_id"])
            can_rate = (row["sender"] in residents.LEGACY_IDS
                        and room_roster.require_author(row["sender"], row["seq"]) == row["sender"])
        except residents.IdentityError:
            can_rate = False
        if not can_rate:
            raise HTTPException(status_code=400, detail="only AI messages can be rated here")
        created_at = row["ai_feedback_created_at"] or now
        feedback = dict(ai_feedback_rating=rating, ai_feedback_reason=reason,
                        ai_feedback_created_at=created_at, ai_feedback_updated_at=now)
        # 载荷是写入后的整行，与原先提交后回读的一致；房型只用于上面的核对，不进消息。
        data = _chatroom_message_dict({**{k: row[k] for k in row.keys() if k != "room_type"}, **feedback})
        event = await update_room_message(db, data, **feedback)
        await db.commit()
    await broadcast_synced(manager, event)
    return {"ok": True, "message": _mask_message_for_room(data)}


# ══════════════════════════════════════════════════
#  发送消息 + AI 回复 (SSE)
# ══════════════════════════════════════════════════

async def _save_msg(
    room_id: str,
    sender: str,
    content: str,
    msg_id: str = None,
    attachments: list = None,
    *,
    auto_tts: bool = True,
    reasoning_content: str = "",
    dedupe_key: str | None = None,
    dedupe_target_type: str = "chatroom",
    dedupe_target_id: str = "",
    retry_inputs: bytes | None = None,
    expect_version: int | None = None,
    life: bool = False,
    steward_entry: bool = False,
    record_only: bool = False,
) -> dict:
    """保存消息到数据库；expect_version 是生成开始时的成员版本，期间成员变化则作废不落库。

    life=True 用于生活功能（主动醒来、监控卡片、牌局结算、愿望）：在写事务里核对房里没有其他居民，
    署名的原两人之一仍在场（resident_scenes.require_life_room）；不满足时抛 IdentityError，由调用方改投。
    """
    async with get_db() as db:
        await scenes.check_room(db, room_id, sender, version=expect_version)
        if sender == "user":
            await scenes.check_history(db, room_id, recent_only=True)
    now = time.time()
    if not msg_id:
        # 居民发言按目录规则取号：新居民带随机后缀，首字母相同、同一毫秒也不会撞号。
        msg_id = (residents.message_id(sender, now) if sender not in ("user", "system")
                  else f"cm_{int(now * 1000)}_{sender[:1]}")
    att_list = attachments or []
    extracted_svg_atts: list[str] = []
    extracted_web_cards: list[dict] = []
    if sender != "system":
        from capabilities import is_capability_enabled
        from chat_svg_attachments import extract_svg_media
        content, extracted_svg_atts, extracted_web_cards = extract_svg_media(
            content,
            allow_interactive=(sender in ("aion", "connor") and is_capability_enabled("web_cards")),
        )
        extra_svg = list(extracted_svg_atts) + list(extracted_web_cards)
        if extra_svg:
            att_list = _dedupe_chatroom_attachments(list(att_list) + extra_svg)
        att_list = await _with_link_previews(content, att_list)
        if sender == "user":
            att_list = await fill_shared_preview(content, att_list)
        if sender != "user":
            content = strip_urls_for_message(content)
    else:
        att_list = _dedupe_chatroom_attachments(list(att_list))
    att_list = await with_band_vibration_attachment(msg_id, att_list)
    # 写入前准备好要提交的整条消息：落库内容、补读事件与实时帧是同一份。
    msg, next_chat = prepare_room_reply({
        "id": msg_id, "room_id": room_id, "sender": sender, "content": content,
        "created_at": now, "attachments": att_list, "reasoning_content": reasoning_content,
    })
    content = msg["content"]
    duplicate_msg = None
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # 核对与写入在同一个写事务里：成员、成员版本、生活房、唤醒投递都不会在检查之后变化。
        await db.execute("BEGIN IMMEDIATE")
        if life:
            await scenes.require_life_room(db, room_id, sender)
        await scenes.check_room(db, room_id, sender, version=expect_version)
        if sender == "user":
            _require_direct_partner(await scenes.roster(db, room_id))
        if sender in residents.LEGACY_IDS:
            from autonomy_state import check_wake_delivery
            await check_wake_delivery(db)
        if dedupe_key:
            duplicate = await reserve_message_ingress(
                db,
                dedupe_key=dedupe_key,
                target_type=dedupe_target_type,
                target_id=dedupe_target_id or room_id,
                message_id=msg_id,
                now=now,
            )
            if duplicate:
                cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (duplicate.get("message_id", ""),))
                row = await cur.fetchone()
                if row:
                    duplicate_msg = _chatroom_msg_from_row(row)
                    duplicate_msg["duplicate"] = True
                else:
                    await db.execute("DELETE FROM message_ingress_dedupe WHERE dedupe_key=?", (dedupe_key,))
                    duplicate = await reserve_message_ingress(
                        db,
                        dedupe_key=dedupe_key,
                        target_type=dedupe_target_type,
                        target_id=dedupe_target_id or room_id,
                        message_id=msg_id,
                        now=now,
                    )
        if not duplicate_msg:
            event = await insert_room_message(db, msg)
            if steward_entry:
                if sender != "user" or not steward.designated(await scenes.roster(db, room_id)):
                    raise scenes.RosterChanged()
                await steward.enqueue(db, msg, record_only=record_only)
            if retry_inputs is not None:
                await db.execute('INSERT INTO chatroom_image_retries(message_id,snapshot) VALUES (?,?)',
                                 (msg_id, retry_inputs))
        await db.commit()
    if duplicate_msg:
        return duplicate_msg
    if sender in residents.LEGACY_IDS and (extracted_svg_atts or extracted_web_cards):
        from chat_svg_attachments import archive_chat_svgs_to_album
        await asyncio.to_thread(archive_chat_svgs_to_album, extracted_svg_atts, extracted_web_cards, actor=sender)
    scope = current_generation()
    if scope and msg_id in scope.partials:
        scope.partials[msg_id]["saved"] = True
    await broadcast_synced(manager, event, next_chat=next_chat)

    if auto_tts and content.strip():
        voice = _chatroom_auto_tts_voice(sender)
        if voice:
            synthesize_message_tts_later(msg_id, content, voice, manager)

    # Connor 相关消息产生时重置自动总结计时器（私聊和群聊都触发）；别的居民的单聊与原第二槽无关。
    async with get_db() as _db:
        _db.row_factory = aiosqlite.Row
        _cur = await _db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        _room = await _cur.fetchone()
        _room_d = dict(_room) if _room else {}
        if _room_d.get("type") == scenes.GROUP or await scenes.owns_direct(_db, room_id, residents.COMPANION):
            connor_1v1_on_message()
        if _room_d and (record_only or sender not in ("system", "user")):
            try:
                import window_toc
                window_toc.schedule_check(
                    "chatroom",
                    room_id,
                    context_limit=int(_room_d.get("context_minutes") or 30),
                )
            except Exception:
                pass

    return msg


async def _load_room_and_messages(room_id: str, limit: int = scenes.CONTEXT_LIMIT) -> tuple[dict, list[dict]]:
    """加载房间信息和最近消息"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        room = await cur.fetchone()
        if not room:
            return None, []
        room = {**dict(room), **scenes.legacy_room_fields(room_roster := await scenes.roster(db, room_id))}

        cur = await db.execute(
            "SELECT * FROM chatroom_messages WHERE room_id=? ORDER BY created_at DESC LIMIT ?",
            (room_id, limit),
        )
        rows = await cur.fetchall()
        for row in rows:
            room_roster.require_author(row["sender"], row["seq"])
        msgs = [_chatroom_message_dict(r) for r in reversed(rows)]
    return room, msgs


def _is_manual_group_reply_mode(room_roster: scenes.Roster | None = None) -> bool:
    # 全局 manual 模式仅适用于原两人 legacy_scene 群聊；非 legacy_scene 房间已收起回复顺序与手动按钮，不受其阻断。
    if room_roster is not None and not resident_runtime.legacy_scene(room_roster):
        return False
    return load_chatroom_config().get("reply_order", "random") == "manual"


async def _save_cancelled_reply(scope):
    return await save_cancelled_replies(scope, _visible_chatroom_text)


@router.get("/rooms/{room_id}/generation-status")
async def get_generation_status(room_id: str, generation_id: str = Query(..., max_length=128)):
    return generation_status("chatroom", room_id, generation_id)


@router.post("/rooms/{room_id}/abort")
async def abort_generation(room_id: str, generation_id: str | None = Query(None, max_length=128)):
    return await cancel_generation("chatroom", room_id, generation_id)


@router.get("/rooms/{room_id}/intimacy")
async def get_room_intimacy(room_id: str):
    return get_intimacy_state("room", room_id)


@router.get("/rooms/{room_id}/intimacy/preview")
async def get_room_intimacy_preview(room_id: str):
    return get_intimacy_preview("room", room_id)


async def _require_legacy_scene(room_id: str) -> None:
    """互动玩法属于原两人的生活能力：有新居民的房间（含新居民单聊）显式拒绝，不静默开着不生效。"""
    if not resident_runtime.legacy_scene(await _room_roster(room_id)):
        raise residents.IdentityError("这个房间还没有开放这项玩法")


@router.put("/rooms/{room_id}/intimacy")
async def update_room_intimacy(room_id: str, body: IntimacyToggle):
    if body.enabled:
        await _require_legacy_scene(room_id)
    return set_intimacy_enabled("room", room_id, body.enabled)


@router.post("/rooms/{room_id}/intimacy/start")
async def start_room_intimacy(room_id: str):
    room, _messages = await _load_room_and_messages(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="room not found")
    await _require_legacy_scene(room_id)
    mode = "group" if room.get("type") == "group" else "private"
    try:
        return start_intimacy_session("room", room_id, mode)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


async def _dispatch_group_reply(
    room_id: str,
    room: dict,
    msgs: list[dict],
    query_text: str,
    model_key: str,
    connor_model_key: str,
    _q: asyncio.Queue,
    context_limit: int,
    *,
    rps_actor: str | None = None,
    tts_enabled: bool = False,
    tts_aion_voice: str = "",
    tts_connor_voice: str = "",
    whisper_mode: bool = False,
    voice_call: bool = False,
    voice_runtime_text: str = "",
):
    """群聊分支分发：猜拳定向 > 显式 @ 点名 > 手动模式跳过 > 默认双人回复。"""
    if room.get("type") != scenes.GROUP:
        raise residents.IdentityError()
    if rps_actor is not None:
        (await _room_roster(room_id)).require(residents.require_actor(rps_actor))
    if rps_actor == "aion":
        await _reply_aion(
            room_id, msgs, context_limit, query_text, model_key, _q,
            tts_enabled=tts_enabled, tts_voice=tts_aion_voice,
            whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        )
        return
    if rps_actor:
        await _reply_connor(
            room_id, msgs, context_limit, query_text, _q,
            connor_model_key=connor_model_key, tts_enabled=tts_enabled,
            tts_voice=tts_connor_voice, whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        )
        return

    room_roster = await _room_roster(room_id)
    room_opt = group_room_options.get_room_options(room_id)
    speak_mode = room_opt.get("speak_mode", "free")
    anon = room_opt.get("anonymous")
    anon_active = isinstance(anon, dict) and bool(anon.get("active"))
    speakers = room_roster.speakers

    if anon_active:
        mentioned = group_anonymous.resolve_alias_mentions(query_text, anon.get("aliases") or {}, speakers)
    elif speakers == residents.LEGACY_IDS:
        mentioned = resolve_group_mentioned_speakers(query_text, names=get_chatroom_names())
    else:
        mentioned = resolve_mentions(query_text, member_labels(speakers), speakers)

    # 1) 独立作答模式：单人点名走单人追问；否则全员（或多位点名）基于同一作答前上下文快照独立生成、统一公开。
    if speak_mode == "independent":
        if len(mentioned) == 1:
            await _reply_or_skip(mentioned[0], _q, None, _reply_member(
                mentioned[0], room_id, msgs, context_limit, query_text, _q,
                model_key=model_key, connor_model_key=connor_model_key,
                tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice, tts_connor_voice=tts_connor_voice,
                whisper_mode=whisper_mode, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
            ))
            return
        if not mentioned and _is_manual_group_reply_mode(room_roster):
            return
        order = tuple(mentioned) if mentioned else group_turns.ai_chat_order(room_id, speakers)
        await _generate_independent_replies(
            room_id, room_roster, msgs, order, query_text, model_key, connor_model_key, _q, context_limit,
            tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice, tts_connor_voice=tts_connor_voice,
            whisper_mode=whisper_mode, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
            anon_active=anon_active,
        )
        return

    # 2) 全员顺序发言模式：点名优先；否则全员按轮换起点依次发言，后者可见前者公开发言。
    if speak_mode == "all_turn":
        if not mentioned and _is_manual_group_reply_mode(room_roster):
            return
        order = tuple(mentioned) if mentioned else group_turns.ai_chat_order(room_id, speakers)
        await _generate_ordered_replies(
            room_id, room_roster, msgs, order, query_text, model_key, connor_model_key, _q, context_limit,
            tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice, tts_connor_voice=tts_connor_voice,
            whisper_mode=whisper_mode, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
            allow_pass=not bool(mentioned),
            anon_active=anon_active,
        )
        return

    # 3) 自由聊天模式：非匿名且原两人同房时保持 100% 既有路径与提示词；其余走统一场景调度。
    if anon_active or speakers != residents.LEGACY_IDS:
        await _generate_scene_replies(
            room_id, room_roster, msgs, query_text, model_key, connor_model_key, _q, context_limit,
            tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice, tts_connor_voice=tts_connor_voice,
            whisper_mode=whisper_mode, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
            mentioned=mentioned, anon_active=anon_active,
        )
        return

    if mentioned == ["aion"]:
        await _reply_aion(
            room_id, msgs, context_limit, query_text, model_key, _q,
            tts_enabled=tts_enabled, tts_voice=tts_aion_voice,
            whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        )
        return
    if mentioned == ["connor"]:
        await _reply_connor(
            room_id, msgs, context_limit, query_text, _q,
            connor_model_key=connor_model_key, tts_enabled=tts_enabled,
            tts_voice=tts_connor_voice, whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        )
        return
    if len(mentioned) == 2:
        await _generate_group_replies(
            room_id, room, msgs, model_key, connor_model_key, _q, context_limit,
            tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice,
            tts_connor_voice=tts_connor_voice, whisper_mode=whisper_mode,
            first_responder=mentioned[0],
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        )
        return

    if _is_manual_group_reply_mode(room_roster):
        return

    # 群聊：Aion 和 Connor 都回复
    await _generate_group_replies(
        room_id, room, msgs, model_key, connor_model_key, _q, context_limit,
        tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice,
        tts_connor_voice=tts_connor_voice, whisper_mode=whisper_mode,
        voice_call=voice_call, voice_runtime_text=voice_runtime_text,
    )


@router.post("/rooms/{room_id}/send")
@cancellable("chatroom", _save_cancelled_reply)
async def send_message(room_id: str, body: MsgSend):
    """用户发消息，触发 AI 回复"""
    if body.sender != "user":
        raise residents.IdentityError()
    current = await _room_roster(room_id)
    _require_direct_partner(current)
    managed = steward.designated(current)
    if body.record_only and (not managed or body.rps_event_id or body.rps_round_id):
        raise HTTPException(409, "仅管家私聊可记一笔")
    transfers = [] if body.record_only or body.rps_event_id else TRANSFER_CMD_PATTERN.findall(body.content)
    if transfers:
        names = get_chatroom_names()
        audience = (await _room_roster(room_id)).ids
        labels = _member_labels(audience)
        recipients = [scenes.transfer_recipient(name, labels, audience)
                      for name, _ in transfers]
    await validate_send('chatroom', room_id, body.rps_round_id)

    # 保存用户消息（语音消息保存完整附件元数据，文档附件做统一归一化）
    from document_attachments import normalize_message_attachments
    save_atts = normalize_message_attachments(body.voice_attachments if body.voice_attachments else body.attachments)
    dedupe_key = build_message_dedupe_key(
        target_type="chatroom",
        target_id=room_id,
        sender="user",
        content=body.content,
        attachments=save_atts + ([{'type': 'rps_dedupe', 'round_id': body.rps_round_id}] if body.rps_round_id else []),
    )
    rps_actor = None
    if body.rps_event_id:
        user_msg, rps_actor = await notification_message("chatroom", room_id, body.rps_event_id)
        body.content = user_msg["content"]
    else:
        user_msg = await _save_msg(
            room_id,
            "user",
            body.content,
            attachments=save_atts,
            dedupe_key=dedupe_key,
            dedupe_target_type="chatroom",
            dedupe_target_id=room_id,
            steward_entry=managed, record_only=body.record_only, expect_version=current.version if managed else None,
        )
    if user_msg.get("duplicate"):
        # 与私聊相同：只确认重发，带 duplicate 与空游标；既有消息不能再次推进任何设备的补读游标。
        await broadcast_synced(manager, attach_sync_seq({"type": "chatroom_msg_created", "data": user_msg}, None))
        return _done_streaming_response()

    if body.record_only:
        return _done_streaming_response()
    if not body.rps_event_id:
        user_msg, rps_actor = await attach_to_message('chatroom', room_id, user_msg, body.rps_round_id)

    if transfers:
        _, ai_name, connor_name = names
        for recipient, (_, t_amount_str) in zip(recipients, transfers):
            try:
                t_val = float(t_amount_str)
                if recipient == residents.PRIMARY:
                    # Aion 钱包
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"wt_{int(t_now*1000)}"
                        await t_db.execute(
                            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                            (t_id, 'wallet_user', t_val, f'用户转账给{ai_name} {t_val}元', t_now)
                        )
                        await t_db.commit()
                    await manager.broadcast({"type": "wallet_update"})
                    print(f"[WALLET] 用户转账给{ai_name}: {t_val}元")
                else:
                    # Connor 钱包
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"cwt_{int(t_now*1000)}"
                        await t_db.execute(
                            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                            (t_id, 'connor_wallet_user', t_val, f'用户转账给{connor_name} {t_val}元', t_now)
                        )
                        await t_db.commit()
                    await manager.broadcast({"type": "connor_wallet_update"})
                    print(f"[CONNOR_WALLET] 用户转账给{connor_name}: {t_val}元")
            except (ValueError, Exception):
                pass

    # 加载房间信息
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
    if room_type not in scenes.KINDS:
        raise residents.IdentityError()
    await record_chatroom_active(room_id, room_type)
    model_key = _resolve_aion_model(body.model, room=room)
    connor_model_key = _resolve_connor_model(body.connor_model, room=room)

    # ── 更新用户最后活跃窗口追踪 ──
    if room_type == "group":
        # 群聊：两侧都更新为群聊
        # 用户在 Aion 参与的群聊发消息时，也视为正在聊天，推迟哨兵巡逻。
        cam.reset_patrol_timer()
    context_limit = room.get("context_minutes", 30)

    # TTS 参数
    tts_enabled = body.tts_enabled
    tts_aion_voice = body.tts_aion_voice
    tts_connor_voice = body.tts_connor_voice
    whisper_mode = body.whisper_mode
    voice_runtime_text = consume_voice_call_runtime_block("chatroom", room_id, prosody=body.voice_prosody)

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == scenes.DIRECT:
                # 单聊：只请房里那位居民回复（按成员表取）
                await _reply_direct(room_id, room, msgs, _q, context_limit,
                                    steward_request=body.content if managed and not body.rps_event_id else "",
                                    steward_recall=managed and not body.rps_event_id,
                                    connor_model_key=connor_model_key,
                                    tts_enabled=tts_enabled, tts_connor_voice=tts_connor_voice,
                                    whisper_mode=whisper_mode, voice_call=bool(body.voice_call),
                                    voice_runtime_text=voice_runtime_text)
            else:
                await _dispatch_group_reply(
                    room_id, room, msgs, body.content, model_key, connor_model_key, _q, context_limit,
                    rps_actor=rps_actor,
                    tts_enabled=tts_enabled,
                    tts_aion_voice=tts_aion_voice,
                    tts_connor_voice=tts_connor_voice,
                    whisper_mode=whisper_mode,
                    voice_call=bool(body.voice_call),
                    voice_runtime_text=voice_runtime_text,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    token = reply_round_id.set(body.rps_round_id or reply_round_id.get())
    try:
        spawn_generation_task(_bg_generate())
    finally:
        reply_round_id.reset(token)

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(_mask_sse_event(room_id, data), ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.post("/rooms/{room_id}/reply-once")
@cancellable("chatroom", _save_cancelled_reply)
async def reply_once(room_id: str, body: ReplyOnceTrigger):
    """指定群聊中的某一位 AI 单独回复一次。"""
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}
    if room["type"] != "group":
        return {"error": "仅群聊支持指定回复"}

    speaker = body.speaker.strip().lower()
    if speaker not in (await _room_roster(room_id)).speakers:
        return {"error": "speaker must be a current member of this room"}

    cam.reset_patrol_timer()

    context_limit = room.get("context_minutes", 30)
    query_text = msgs[-1]["content"] if msgs else ""
    model_key = _resolve_aion_model(body.model, room=room)
    connor_model_key = _resolve_connor_model(body.connor_model, room=room)

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if speaker == "aion":
                call = _reply_aion(
                    room_id, msgs, context_limit, query_text, model_key, _q,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_aion_voice,
                    whisper_mode=body.whisper_mode,
                )
            elif speaker == residents.COMPANION:
                call = _reply_connor(
                    room_id, msgs, context_limit, query_text, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                )
            else:
                call = _reply_resident(speaker, room_id, msgs, context_limit, query_text, _q,
                                       scene=scenes.GROUP, whisper_mode=body.whisper_mode)
            await _reply_or_skip(speaker, _q, None, call)
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(_mask_sse_event(room_id, data), ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.post("/rooms/{room_id}/ambient-voice/evaluate")
async def ambient_voice_evaluate(room_id: str, body: AmbientVoiceEvaluate):
    """当前前端环境侦听：ASR 文本先经哨兵筛选，必要时随机唤醒一位群聊 AI。"""
    cfg = load_chatroom_config()
    if not cfg.get("ambient_voice_enabled"):
        return {"ok": True, "triggered": False, "skipped": "disabled"}

    transcript = _ambient_excerpt(body.transcript, 3000)
    if len(transcript) < 4:
        return {"ok": True, "triggered": False, "skipped": "too_short"}

    listener = _ambient_listener_state()
    listener_client_id = (body.listener_client_id or "").strip()
    if listener.get("active") and listener_client_id and listener.get("client_id") != listener_client_id:
        return {
            "ok": True,
            "triggered": False,
            "skipped": "listener_lost",
            "listener": listener,
        }
    if listener.get("active") and not listener_client_id:
        return {
            "ok": True,
            "triggered": False,
            "skipped": "listener_required",
            "listener": listener,
        }
    if not listener.get("active") and listener_client_id:
        return {"ok": True, "triggered": False, "skipped": "listener_expired", "listener": listener}

    room, _ = await _load_room_and_messages(room_id, limit=5)
    if not room:
        return {"ok": False, "triggered": False, "error": "room_not_found"}
    if room.get("type") != "group":
        debug_payload = await _emit_ambient_voice_debug(room_id=room_id, transcript=transcript, skipped="not_group_room")
        return {"ok": True, "triggered": False, "skipped": "not_group_room", "debug": debug_payload}
    if not resident_runtime.legacy_scene(await _room_roster(room_id)):
        # 房里有新居民：环境语音属于全家感知，不进扩员房，也不先花一次判断调用。
        return {"ok": True, "triggered": False, "skipped": "scene_restricted"}
    if room_id in _AMBIENT_GENERATING_ROOMS:
        debug_payload = await _emit_ambient_voice_debug(room_id=room_id, transcript=transcript, skipped="already_generating")
        return {"ok": True, "triggered": False, "skipped": "already_generating", "debug": debug_payload}

    forced = bool(body.forced)
    source_label = (body.listener_label or body.listener_source or "当前设备麦克风").strip()[:80]
    now = time.time()
    cooldown = _clamp_int(cfg.get("ambient_voice_cooldown_seconds"), 180, 30, 1800)
    last = _AMBIENT_LAST_TRIGGER_BY_ROOM.get(room_id, 0)
    if not forced and last and now - last < cooldown:
        remaining = max(0, int(cooldown - (now - last)))
        debug_payload = await _emit_ambient_voice_debug(
            room_id=room_id,
            transcript=transcript,
            skipped="cooldown",
            decision={
                "should_wake": False,
                "reason": f"冷却中，剩余 {remaining} 秒",
                "importance": 0.0,
                "source_label": source_label,
                "source": (body.listener_source or "").strip()[:40],
            },
        )
        return {
            "ok": True,
            "triggered": False,
            "skipped": "cooldown",
            "cooldown_remaining": remaining,
            "debug": debug_payload,
        }

    if forced:
        decision = {
            "should_wake": True,
            "topic": "即时语音唤醒",
            "summary": transcript[:600],
            "reason": "wake_word",
            "importance": 1.0,
        }
    else:
        with room_log_context(room_id):
            decision = await _judge_ambient_voice(transcript)
    decision["source_label"] = source_label
    decision["source"] = (body.listener_source or "").strip()[:40]
    if not forced:
        if not decision.get("should_wake"):
            debug_payload = await _emit_ambient_voice_debug(
                room_id=room_id,
                transcript=transcript,
                decision=decision,
                skipped="sentinel_rejected",
            )
            return {"ok": True, "triggered": False, "decision": decision, "debug": debug_payload}

    candidates = [key for key in (await _room_roster(room_id)).speakers if key in residents.LEGACY_IDS]
    if not candidates:
        return {"ok": True, "triggered": False, "skipped": "no_speaker"}
    speaker = random.choice(candidates)
    debug_payload = await _emit_ambient_voice_debug(
        room_id=room_id,
        transcript=transcript,
        decision=decision,
        forced=forced,
        speaker=speaker,
    )
    _AMBIENT_LAST_TRIGGER_BY_ROOM[room_id] = now
    model_key = _resolve_aion_model(body.model, room=room)
    connor_model_key = _resolve_connor_model(body.connor_model or cfg.get("connor_model"), room=room)

    spawn_generation_task(_run_ambient_voice_reply(
        room_id,
        speaker,
        decision,
        model_key=model_key,
        connor_model_key=connor_model_key,
        tts_enabled=bool(body.tts_enabled),
        tts_aion_voice=body.tts_aion_voice or "",
        tts_connor_voice=body.tts_connor_voice or "",
        forced=forced,
    ))

    return {
        "ok": True,
        "triggered": True,
        "speaker": speaker,
        "decision": decision,
        "forced": forced,
        "debug": debug_payload,
    }


@router.post("/messages/{msg_id}/edit-resend")
@cancellable("chatroom", _save_cancelled_reply)
async def edit_resend_chatroom_message(msg_id: str, body: MsgEditResend):
    """编辑用户消息后重发：更新内容，删除后续消息，再按房间类型重新生成回复。"""
    import window_toc
    toc_changed = False
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        orig = await cur.fetchone()
        if not orig:
            await db.rollback()
            return {"error": "message not found"}
        if orig["sender"] != "user":
            await db.rollback()
            return {"error": "only user messages can be edited"}
        room_id = orig["room_id"]
        await scenes.check_room(db, room_id, orig["sender"])
        current = await scenes.check_history(db, room_id)
        _require_direct_partner(current)
        if steward.designated(current):
            await db.rollback()
            raise HTTPException(409, "管家记录仅支持原位修改，请刷新页面")
        msg_created_at = orig["created_at"]
        resent_at = time.time()
        cur2 = await db.execute(
            "SELECT id FROM chatroom_messages WHERE room_id=? AND created_at>?",
            (room_id, msg_created_at),
        )
        later_msgs = await cur2.fetchall()
        updated = dict(orig)
        updated["content"] = body.content
        updated["created_at"] = resent_at
        try:
            updated["attachments"] = json.loads(updated.get("attachments") or "[]") if updated.get("attachments") else []
        except Exception:
            updated["attachments"] = []
        # 改发与删后续是一次操作：全部在同一事务里登记，先改发、再按原顺序删除，提交后照这个顺序广播。
        events = [await update_room_message(db, updated, content=body.content, created_at=resent_at)]
        for lm in later_msgs:
            events.append(await delete_room_message(db, room_id, lm["id"]))
        # 改发等于重新发出：取新序号，按此刻的成员判定谁能看到。
        await scenes.resequence(db, msg_id)
        await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (resent_at, room_id))
        toc_changed = await window_toc.apply_messages_changed_in_tx(
            db,
            "chatroom",
            room_id,
            deleted_msg_ids=[lm["id"] for lm in later_msgs],
            edited_msg_ids=[msg_id],
            moved_msg_ids=[msg_id],
        )
        await db.commit()

    native_working_memory.clear("room", room_id)
    for event in events:
        await broadcast_synced(manager, event)
    if toc_changed:
        await window_toc.notify_toc_updated("chatroom", room_id)

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
    if room_type not in scenes.KINDS:
        raise residents.IdentityError()
    await record_chatroom_active(room_id, room_type)
    model_key = _resolve_aion_model(body.model, room=room)
    connor_model_key = _resolve_connor_model(body.connor_model, room=room)
    context_limit = room.get("context_minutes", 30)
    if room_type == "group":
        cam.reset_patrol_timer()

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == scenes.DIRECT:
                await _reply_direct(
                    room_id, room, msgs, _q, context_limit,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                )
            else:
                await _dispatch_group_reply(
                    room_id, room, msgs, body.content, model_key, connor_model_key, _q, context_limit,
                    tts_enabled=body.tts_enabled,
                    tts_aion_voice=body.tts_aion_voice,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(_mask_sse_event(room_id, data), ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.post("/messages/{msg_id}/regenerate")
@cancellable("chatroom", _save_cancelled_reply)
async def regenerate_chatroom_message(msg_id: str, body: MsgRegenerate):
    """重新生成一条 AI 消息：删除该消息及其后的消息，再让同一位 AI 重答。"""
    import window_toc
    toc_changed = False
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        target = await cur.fetchone()
        if not target:
            await db.rollback()
            return {"error": "message not found"}
        if target["sender"] in ("user", "system"):
            await db.rollback()
            return {"error": "only AI messages can be regenerated"}
        room_id = target["room_id"]
        _require_direct_partner(await scenes.roster(db, room_id))
        await scenes.check_room(db, room_id, target["sender"])
        await scenes.check_history(db, room_id)
        msg_created_at = target["created_at"]
        cur2 = await db.execute(
            "SELECT id FROM chatroom_messages WHERE room_id=? AND created_at>=?",
            (room_id, msg_created_at),
        )
        later_msgs = await cur2.fetchall()
        # 删目标及其后的消息是一次操作：同一事务里逐条登记，提交后按原顺序广播。
        events = [await delete_room_message(db, room_id, lm["id"]) for lm in later_msgs]
        await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (time.time(), room_id))
        if later_msgs:
            toc_changed = await window_toc.apply_messages_changed_in_tx(
                db, "chatroom", room_id, deleted_msg_ids=[lm["id"] for lm in later_msgs]
            )
        await db.commit()

    native_working_memory.clear("room", room_id)
    for event in events:
        await broadcast_synced(manager, event)
    if toc_changed:
        await window_toc.notify_toc_updated("chatroom", room_id)

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    context_limit = room.get("context_minutes", 30)
    query_text = msgs[-1]["content"] if msgs else ""
    model_key = _resolve_aion_model(body.model, room=room)
    connor_model_key = _resolve_connor_model(body.connor_model, room=room)
    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room.get("type") == scenes.DIRECT:
                # 单聊里能重答的只有房里那位居民（写事务里已核对署名在场）。
                await _reply_direct(
                    room_id, room, msgs, _q, context_limit,
                    steward_recall=True,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                )
            elif target["sender"] == "aion":
                await _reply_or_skip(residents.PRIMARY, _q, None, _reply_aion(
                    room_id, msgs, context_limit, query_text, model_key, _q,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_aion_voice,
                    whisper_mode=body.whisper_mode,
                ))
            elif target["sender"] not in residents.LEGACY_IDS:
                await _reply_or_skip(target["sender"], _q, None, _reply_resident(
                    target["sender"], room_id, msgs, context_limit, query_text, _q,
                    scene=scenes.GROUP, whisper_mode=body.whisper_mode,
                ))
            else:
                await _reply_or_skip(residents.COMPANION, _q, None, _reply_connor(
                    room_id, msgs, context_limit, query_text, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                ))
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(_mask_sse_event(room_id, data), ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


async def _reply_member(actor, room_id, msgs, context_limit, query_text, _q, *, model_key="", connor_model_key="Codex",
                        tts_enabled=False, tts_aion_voice="", tts_connor_voice="", digest_result=None,
                        whisper_mode=False, voice_call=False, voice_runtime_text="",
                        max_seq: int | None = None, independent_mode: bool = False,
                        allow_pass: bool = False, hold_save: bool = False, buffered_out: dict | None = None):
    """按发言者进同一条回复核：原两人沿用各自入口（线路与语音参数照旧），新居民不带语音与通话状态。"""
    if actor == residents.PRIMARY:
        return await _reply_aion(
            room_id, msgs, context_limit, query_text, model_key, _q,
            tts_enabled=tts_enabled, tts_voice=tts_aion_voice, digest_result=digest_result,
            whisper_mode=whisper_mode, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
            max_seq=max_seq, independent_mode=independent_mode, allow_pass=allow_pass,
            hold_save=hold_save, buffered_out=buffered_out,
        )
    if actor == residents.COMPANION:
        return await _reply_connor(
            room_id, msgs, context_limit, query_text, _q,
            connor_model_key=connor_model_key, tts_enabled=tts_enabled, tts_voice=tts_connor_voice,
            digest_result=digest_result, whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
            max_seq=max_seq, independent_mode=independent_mode, allow_pass=allow_pass,
            hold_save=hold_save, buffered_out=buffered_out,
        )
    return await _reply_resident(
        actor, room_id, msgs, context_limit, query_text, _q, scene=scenes.GROUP,
        digest_result=digest_result, whisper_mode=whisper_mode,
        max_seq=max_seq, independent_mode=independent_mode, allow_pass=allow_pass,
        hold_save=hold_save, buffered_out=buffered_out,
    )


async def _reply_direct(room_id, room, msgs, _q, context_limit, *, steward_request="", steward_recall=False,
                        connor_model_key="Codex", tts_enabled=False,
                        tts_connor_voice="", whisper_mode=False, voice_call=False, voice_runtime_text=""):
    """单聊房的回复入口（发送、编辑重发、重新生成）：按成员表取房里那位居民，进同一条回复核。

    原第二槽沿用 _generate_connor_reply（线路与语音参数照旧）；新居民与群聊里一样不带语音与通话状态，
    查询词取房里最后一条消息。
    """
    partner = scenes.direct_partner(await _room_roster(room_id))
    call = (
        _generate_connor_reply(
            room_id, room, msgs, _q, context_limit, connor_model_key=connor_model_key,
            tts_enabled=tts_enabled, tts_connor_voice=tts_connor_voice, whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        )
        if partner == residents.COMPANION
        else _reply_resident(
            partner, room_id, msgs, context_limit, msgs[-1]["content"] if msgs else "", _q,
            scene=scenes.DIRECT, whisper_mode=whisper_mode, steward_request=steward_request,
            steward_recall=steward_recall,
        )
    )
    return await _reply_or_skip(partner, _q, None, call)


@intimacy_generation_guard("room", "group")
async def _generate_ordered_replies(
    room_id, room_roster, msgs, order, query_text, model_key, connor_model_key, _q,
    context_limit, *, tts_enabled=False, tts_aion_voice="", tts_connor_voice="",
    whisper_mode=False, voice_call=False, voice_runtime_text="",
    allow_pass: bool = False, anon_active: bool = False,
):
    """按指定顺序依次发言：后发言者能看到前一位已落库的公开发言；允许在合适模式下自然略过。"""
    speakers = room_roster.speakers
    labels = member_labels(speakers)
    digest = None
    if not anon_active and order:
        recent = [
            {"role": "user" if msg.get("sender") == "user" else "assistant", "sender": msg.get("sender"),
             "content": str(msg.get("content") or "")[:200]}
            for msg in msgs[-6:] if msg.get("sender") not in (None, "", "system")
        ]
        try:
            with room_log_context(room_id):
                digest = await instant_digest(recent, group_participants={key: labels[key] for key in ("user", *speakers)})
        except Exception:
            digest = None
    for index, actor in enumerate(order):
        if actor not in (await _room_roster(room_id)).speakers:
            continue
        if index:
            _, msgs = await _load_room_and_messages(room_id)
        try:
            digest = await _reply_member(
                actor, room_id, msgs, context_limit, query_text, _q, model_key=model_key,
                connor_model_key=connor_model_key, tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice,
                tts_connor_voice=tts_connor_voice, digest_result=digest, whisper_mode=whisper_mode,
                voice_call=voice_call, voice_runtime_text=voice_runtime_text,
                allow_pass=allow_pass,
            )
        except residents.IdentityError:
            await _skip_departed(actor, _q)


@intimacy_generation_guard("room", "group")
async def _generate_independent_replies(
    room_id, room_roster, msgs, order, query_text, model_key, connor_model_key, _q,
    context_limit, *, tts_enabled=False, tts_aion_voice="", tts_connor_voice="",
    whisper_mode=False, voice_call=False, voice_runtime_text="", anon_active: bool = False,
):
    """独立作答模式：所有参与居民基于同一份作答前快照（seq <= snapshot_seq）独立生成，
    作答过程中互不可见且不提前写库，全员完成后统一落库并一次性公开。"""
    order = tuple(actor for actor in order if actor in room_roster.speakers)
    if not order:
        return
    snapshot_seq = max((int(m.get("seq") or 0) for m in msgs), default=0)
    snapshot_msgs = list(msgs)
    total = len(order)
    await _q.put({"type": "independent_start", "total": total, "anonymous": bool(anon_active)})

    sem = asyncio.Semaphore(4)
    completed = 0
    failed_count = 0
    outcomes: dict[str, dict] = {}
    errors: dict[str, Exception] = {}

    async def _run_one(actor: str):
        nonlocal completed, failed_count
        buf: dict = {}
        local_q: asyncio.Queue = asyncio.Queue()
        async with sem:
            try:
                await _reply_member(
                    actor, room_id, snapshot_msgs, context_limit, query_text, local_q,
                    model_key=model_key, connor_model_key=connor_model_key,
                    tts_enabled=False, tts_aion_voice="", tts_connor_voice="",
                    digest_result=None, whisper_mode=whisper_mode,
                    voice_call=False, voice_runtime_text=voice_runtime_text,
                    max_seq=snapshot_seq, independent_mode=True,
                    allow_pass=False, hold_save=True, buffered_out=buf,
                )
                outcomes[actor] = buf
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors[actor] = exc
                failed_count += 1
            finally:
                completed += 1
                await _q.put({
                    "type": "independent_progress",
                    "completed": completed,
                    "total": total,
                    "failed": failed_count,
                })

    tasks = [asyncio.create_task(_run_one(actor)) for actor in order]
    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    # 统一公开：按本轮顺序落库并广播，个别成员失败不影响其余已完成的答案保存与公开。
    revealed_messages: list[dict] = []
    final_failed = 0
    for actor in order:
        if actor in errors:
            final_failed += 1
            err = errors[actor]
            if isinstance(err, residents.IdentityError):
                await _skip_departed(actor, _q)
            else:
                await _save_chatroom_reply_failure(room_id, actor, _q, str(err) or type(err).__name__)
            continue
        buf = outcomes.get(actor) or {}
        if buf.get("failed"):
            final_failed += 1
            await _save_chatroom_reply_failure(
                room_id, actor, _q, buf.get("error") or "empty_response",
                partial_text=buf.get("partial_text") or "", msg_id=buf.get("msg_id"),
            )
            continue
        if not buf.get("ready"):
            continue
        try:
            await _require_roster_version(room_id, buf["version"], actor)
            saved_msg = await _save_msg(
                room_id, actor, buf["clean_text"], buf["msg_id"],
                attachments=buf.get("attachments") or [],
                auto_tts=False,
                reasoning_content=buf.get("reasoning_content") or "",
                expect_version=buf["version"],
            )
        except residents.IdentityError:
            await _skip_departed(actor, _q)
            continue
        if buf.get("scene_notes") and saved_msg:
            await _write_scene_notes(
                actor, room_id, buf["version"], buf["msg_id"], snapshot_msgs,
                buf["scene_notes"], query_text,
            )
        if saved_msg:
            revealed_messages.append(saved_msg)
            await _q.put({"type": f"{buf['prefix']}_done", "message": saved_msg, "sender": actor})
        if buf.get("debug_payload"):
            await _emit_chatroom_debug(
                _q, buf["debug_payload"],
                recall_meta=buf.get("recall_meta"),
            )

    await _q.put({
        "type": "independent_reveal",
        "messages": revealed_messages,
        "count": len(revealed_messages),
        "failed": final_failed,
        "anonymous": bool(anon_active),
    })


@intimacy_generation_guard("room", "group")
async def _generate_scene_replies(room_id, room_roster, msgs, query_text, model_key, connor_model_key, _q,
                                  context_limit, *, tts_enabled=False, tts_aion_voice="", tts_connor_voice="",
                                  whisper_mode=False, voice_call=False, voice_runtime_text="",
                                  mentioned=None, anon_active: bool = False):
    """不是原两人同房的群聊（或匿名自由聊天）：点名优先；没点名时最多两位按房内顺序轮换。后一位能看到前一位的回复。"""
    speakers = room_roster.speakers
    labels = member_labels(speakers)
    order = list(mentioned) if mentioned is not None else resolve_mentions(query_text, labels, speakers)
    explicit_mention = bool(order)
    if not order:
        if _is_manual_group_reply_mode(room_roster):
            return
        order = group_turns.unmentioned(room_id, speakers)
    room_opt = group_room_options.get_room_options(room_id)
    allow_pass = (not explicit_mention) and (room_opt.get("length_preset", "unlimited") != "unlimited" or anon_active)
    await _generate_ordered_replies(
        room_id, room_roster, msgs, order, query_text, model_key, connor_model_key, _q, context_limit,
        tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice, tts_connor_voice=tts_connor_voice,
        whisper_mode=whisper_mode, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        allow_pass=allow_pass, anon_active=anon_active,
    )


async def _scene_ai_chat(room_id, msgs, rounds, context_limit, _q, *, model_key, connor_model_key,
                         tts_enabled=False, tts_aion_voice="", tts_connor_voice=""):
    """多居民/匿名/轮换互聊：每轮在场成员各说一次、起点轮换；轮数单独限住，每轮重新核对成员。"""
    digest = None
    total = group_turns.ai_chat_rounds(rounds)
    room_opt = group_room_options.get_room_options(room_id)
    allow_pass = room_opt.get("length_preset", "unlimited") != "unlimited"
    for round_num in range(total):
        speakers = (await _room_roster(room_id)).speakers
        if not speakers:
            return
        await _q.put({"type": "round_start", "round": round_num + 1, "total": total})
        query_text = msgs[-1]["content"] if msgs else ""
        for actor in group_turns.ai_chat_order(room_id, speakers):
            if actor not in (await _room_roster(room_id)).speakers:
                continue
            try:
                digest = await _reply_member(
                    actor, room_id, msgs, context_limit, query_text, _q, model_key=model_key,
                    connor_model_key=connor_model_key, tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice,
                    tts_connor_voice=tts_connor_voice, digest_result=digest,
                    allow_pass=allow_pass,
                )
            except residents.IdentityError:
                await _skip_departed(actor, _q)
            _, msgs = await _load_room_and_messages(room_id)


@intimacy_generation_guard("room", "group")
async def _generate_group_replies(room_id, room, msgs, model_key, connor_model_key, _q, context_limit, *,
                                  tts_enabled=False, tts_aion_voice="", tts_connor_voice="", whisper_mode=False,
                                  first_responder: str | None = None, voice_call: bool = False,
                                  voice_runtime_text: str = ""):
    """群聊回复：顺序执行，第二个 AI 能看到第一个的回复和工具执行结果"""
    query_text = msgs[-1]["content"] if msgs else ""

    reply_order = load_chatroom_config().get("reply_order", "random")
    digest = {
        "is_search_needed": False,
        "keywords": [],
        "require_detail": False,
        "status": "",
        "topic": "",
        "first_responder": "random",
    }

    user_name, ai_name, connor_name = get_chatroom_names()
    recent_for_digest = []
    for msg in msgs[-6:]:
        sender = str(msg.get("sender") or "").strip().lower()
        if sender not in ("user", "aion", "connor"):
            continue
        recent_for_digest.append({
            "role": "assistant" if sender in ("aion", "connor") else "user",
            "sender": sender,
            "content": str(msg.get("content") or "")[:200],
        })
    try:
        with room_log_context(room_id):
            digest = await instant_digest(
                recent_for_digest,
                group_participants={
                    "user": user_name,
                    "aion": ai_name,
                    "connor": connor_name,
                },
            )
    except Exception:
        pass

    resolved_first = first_responder if first_responder in ("aion", "connor") else None
    if resolved_first is None:
        resolved_first = digest.get("first_responder", "random")
        if reply_order == "aion":
            resolved_first = "aion"
        elif reply_order == "connor":
            resolved_first = "connor"
    if resolved_first not in ("aion", "connor"):
        resolved_first = random.choice(residents.LEGACY_IDS)

    if resolved_first == "aion":
        digest = await _reply_or_skip(residents.PRIMARY, _q, digest, _reply_aion(
            room_id, msgs, context_limit, query_text, model_key, _q,
            tts_enabled=tts_enabled, tts_voice=tts_aion_voice,
            digest_result=digest, whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        ))
        _, updated_msgs = await _load_room_and_messages(room_id)
        await _reply_or_skip(residents.COMPANION, _q, digest, _reply_connor(
            room_id, updated_msgs, context_limit, query_text, _q,
            connor_model_key=connor_model_key, tts_enabled=tts_enabled, tts_voice=tts_connor_voice,
            digest_result=digest, whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        ))
    else:
        digest = await _reply_or_skip(residents.COMPANION, _q, digest, _reply_connor(
            room_id, msgs, context_limit, query_text, _q,
            connor_model_key=connor_model_key, tts_enabled=tts_enabled,
            tts_voice=tts_connor_voice, digest_result=digest,
            whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        ))
        _, updated_msgs = await _load_room_and_messages(room_id)
        await _reply_or_skip(residents.PRIMARY, _q, digest, _reply_aion(
            room_id, updated_msgs, context_limit, query_text, model_key, _q,
            tts_enabled=tts_enabled, tts_voice=tts_aion_voice,
            digest_result=digest, whisper_mode=whisper_mode,
            voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        ))


@dataclass(frozen=True)
class _ReplyRoute:
    """一次房间回复的线路：key 交给上下文、工具、排版与调试；resolved 决定传输方式与原生工作记忆。"""
    key: str
    resolved: str
    stream: object


def _legacy_reply_route(actor: str, model_key: str) -> _ReplyRoute:
    """旧两人在只有原成员的房里，线路保持原取法：主槽收到已解析的线路；第二槽保留原 Codex 伪键作具名兼容绑定。"""
    if actor == residents.COMPANION:
        return _ReplyRoute(model_key, _resolve_connor_model(model_key),
                           lambda materials, meta: _stream_connor_model(materials, model_key, meta))
    return _ReplyRoute(model_key, model_key, lambda materials, meta: stream_ai(materials, model_key, meta))


def _reply_route(actor: str, model_key: str, room_roster: scenes.Roster, full: bool) -> _ReplyRoute:
    """原两人在只有原成员的房里走具名兼容绑定；扩员房里的原两人与新居民按同一套已核验隔离陪伴线路放行，无效即显式失败。"""
    if actor in residents.LEGACY_IDS and full:
        return _legacy_reply_route(actor, model_key)
    if actor in residents.LEGACY_IDS:
        # 扩员房里原两人和新居民按同一套隔离陪伴标准核对：先按原取法选出线路（含 Lumi 默认 Codex 映射），
        # 再用与模型调用同一套解析核对并走无设备感知的隔离路径，不会回退到默认线路。
        selected = _resolve_connor_model(model_key) if actor == residents.COMPANION else model_key
        key = resident_runtime.require_scene_route(selected)
    else:
        key = resident_runtime.resident_route(room_roster, actor)
    return _ReplyRoute(key, key, lambda materials, meta: stream_ai(materials, key, meta, include_device_context=False))


def _room_basic_web_enabled() -> bool:
    from capabilities import is_capability_enabled
    return is_capability_enabled("web_search") and is_web_search_available()


def _scene_reply_text(text: str) -> str:
    """扩员房与新居民：未开放的动作标签一律不执行，连同具名转账和工具指令一起从正文里去掉。"""
    from document_attachments import strip_doc_read_commands
    from hug_pillow_commands import HUG_PILLOW_COMMAND_PATTERN
    from lounge_visit_commands import LOUNGE_VISIT_PATTERN
    from widget_control import COMMAND_PATTERN as WIDGET_COMMAND_PATTERN
    text = clean_web_command_text(strip_doc_read_commands(text or ""))
    text = text.replace(CAM_CHECK_CMD, "")
    for pattern in (TRANSFER_CMD_PATTERN, LOUNGE_VISIT_PATTERN, HUG_PILLOW_COMMAND_PATTERN, WIDGET_COMMAND_PATTERN):
        text = pattern.sub("", text)
    return _visible_chatroom_text(text)


async def _extract_scene_basic_tools(
    full_text: str,
    room_id: str,
    actor: str,
    msg_id: str,
    queue: asyncio.Queue,
    *,
    allow_web: bool,
    display_label: str,
) -> tuple[str, dict]:
    """非 full_access 场景（新居民单聊、扩员圆桌、匿名圆桌）的基础工具解析：
    仅开放联网搜索/网页读取（遵循现有 web_search 开关）与长文档按需追读，其余特权动作只剥离不执行。"""
    from document_attachments import parse_doc_read_commands

    triggered: dict = {}
    web_search_matches: list[str] = []
    web_extract_matches: list[str] = []
    if allow_web and _room_basic_web_enabled():
        web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
        web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
    doc_read_commands = parse_doc_read_commands(full_text)
    clean_text = _scene_reply_text(full_text)

    if web_search_matches or web_extract_matches:
        await _chatroom_sys_msg(
            room_id,
            format_web_system_message(display_label, web_search_matches, web_extract_matches),
            queue,
            after_msg_id=msg_id if clean_text else None,
        )
        triggered["web_search"] = {"searches": web_search_matches, "extracts": web_extract_matches}
    if doc_read_commands:
        triggered["doc_read"] = doc_read_commands
    return clean_text, triggered


async def _resolve_independent_basic_tools(
    initial_text: str,
    history: list[dict],
    actor: str,
    room_id: str,
    room_roster: scenes.Roster,
    route: _ReplyRoute,
    *,
    full: bool,
    anon_active: bool,
    anon: dict | None,
    max_seq: int | None,
    allow_web: bool,
    turn_tools: list[dict],
    turn_id: str,
    source_log_id: str | None,
) -> str | None:
    """独立思考模式下原地闭环基础工具（联网搜索/网页读取/长文档追读）：
    不提前落库、不广播房间系统消息，结果只回灌当前居民的私密内存上下文并产出最终答复。"""
    from config import SETTINGS, load_worldbook
    from document_attachments import (
        MAX_DOC_READ_ROUNDS,
        doc_command_keys,
        extract_followup_doc_commands,
        followup_doc_read_hint,
        parse_doc_read_commands,
        run_doc_read_commands,
        strip_doc_read_commands,
    )

    web_allowed = allow_web and _room_basic_web_enabled()
    pending_searches = WEB_SEARCH_CMD_PATTERN.findall(initial_text) if web_allowed else []
    pending_extracts = WEB_EXTRACT_CMD_PATTERN.findall(initial_text) if web_allowed else []
    pending_docs = parse_doc_read_commands(initial_text)
    if not pending_searches and not pending_extracts and not pending_docs:
        return None

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    sender_label = (
        ((anon.get("aliases") or {}).get(actor) if (anon_active and isinstance(anon, dict)) else None)
        or _name_for_identity(actor)
    )
    working_history = list(history)
    seen_web_keys: set[tuple[str, str]] = set()
    seen_doc_keys: set[tuple[str, str, str]] = set()
    web_rounds_left = 1
    doc_rounds_left = MAX_DOC_READ_ROUNDS - 1
    final_visible: str | None = None

    def _visible_in_snapshot(msg: dict) -> bool:
        if not room_roster.visible(actor, msg):
            return False
        if max_seq is not None and int(msg.get("seq") or 0) > int(max_seq):
            return False
        return True

    while pending_searches or pending_extracts or pending_docs:
        sections: list[str] = []
        hints: list[str] = []

        if pending_searches or pending_extracts:
            cur_searches, cur_extracts = list(pending_searches), list(pending_extracts)
            seen_web_keys |= web_command_keys(cur_searches, cur_extracts)
            started_at = time.time()
            web_error: str | None = None
            try:
                items = await run_web_commands(cur_searches, cur_extracts)
                web_context = "\n\n".join(item for item in items if item.strip()).strip()
            except Exception as exc:
                web_error = f"{type(exc).__name__}: {exc}"
                web_context = f"【联网搜索结果】\n系统搜索失败：{exc}"
            if not web_context:
                web_context = "【联网搜索结果】\n系统没有拿到可用结果。"
            finished_at = time.time()
            turn_tools.append({
                "tool_name": "web_search" if cur_searches else "web_extract",
                "status": "error" if web_error else "success",
                "input": {"searches": cur_searches, "extracts": cur_extracts},
                "result": None if web_error else web_context,
                "error": web_error,
                "started_at": started_at,
                "finished_at": finished_at,
                "duration_ms": int((finished_at - started_at) * 1000),
            })
            sections.append(web_context)
            hints.append(
                "请先自行归纳总结搜索结果，只提供与当前问题直接相关的关键信息，不要编造来源，不要写成搜索报告。"
                + followup_web_verification_hint(web_rounds_left)
            )
            web_rounds_left -= 1

        if pending_docs:
            cur_docs = list(pending_docs)
            seen_doc_keys |= doc_command_keys(cur_docs)
            started_at = time.time()
            doc_error: str | None = None
            try:
                items = await run_doc_read_commands(
                    cur_docs,
                    room_id=room_id,
                    scope_key=f"room:{room_id}:{actor}",
                    allow_cross_scope=False,
                    msg_predicate=_visible_in_snapshot,
                )
                doc_context = "\n\n".join(item for item in items if item.strip()).strip()
            except Exception as exc:
                doc_error = f"{type(exc).__name__}: {exc}"
                doc_context = f"【文档读取结果】\n系统读取文档失败：{exc}"
            if not doc_context:
                doc_context = "【文档读取结果】\n未拿到可用的文档片段。"
            finished_at = time.time()
            turn_tools.append({
                "tool_name": "doc_read",
                "status": "error" if doc_error else "success",
                "input": {"commands": cur_docs},
                "result": None if doc_error else doc_context,
                "error": doc_error,
                "started_at": started_at,
                "finished_at": finished_at,
                "duration_ms": int((finished_at - started_at) * 1000),
            })
            sections.append(doc_context)
            hints.append(
                "请结合以上文档原文自然回复，不要将文档内容伪装成刚发生的对话，未读到的部分请如实说明。"
                + followup_doc_read_hint(doc_rounds_left)
            )
            doc_rounds_left -= 1

        prompt = (
            f"{sender_label}刚才为了独立回答{user_name}的问题，系统已取得以下资料：\n\n"
            + "\n\n".join(sections)
            + "\n\n"
            + f"请以{sender_label}自己的口吻自然回答{user_name}。\n"
            + "\n".join(hints)
        )
        working_history = working_history + [{"role": "user", "content": prompt}]
        followup_meta: dict = {
            "_parent_log_id": source_log_id,
            "_turn_id": turn_id,
            "_room_log": {"room_id": room_id, "actor": actor},
            "_ephemeral_session": True,
        }
        if not full:
            followup_meta["_isolated_companion"] = True

        round_text = ""
        with room_log_context(room_id):
            try:
                async for chunk in route.stream(working_history, followup_meta):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    round_text += chunk
            except Exception as exc:
                resolution = resolve_stream_failure(round_text, exc, "资料查询完成但回复生成失败")
                round_text = resolution.visible_text

        next_searches, next_extracts = (
            extract_followup_web_commands(round_text, executed_keys=seen_web_keys)
            if web_allowed and web_rounds_left >= 0
            else ([], [])
        )
        next_docs = (
            extract_followup_doc_commands(round_text, executed_keys=seen_doc_keys)
            if doc_rounds_left >= 0
            else []
        )
        cleaned = _normalize_cli_bubble_breaks(
            _scene_reply_text(clean_web_command_text(strip_doc_read_commands(round_text))),
            route.key,
        )
        if cleaned:
            final_visible = cleaned
        if not next_searches and not next_extracts and not next_docs:
            break
        working_history = working_history + [{"role": "assistant", "content": round_text}]
        pending_searches, pending_extracts, pending_docs = next_searches, next_extracts, next_docs

    return final_visible


async def _write_scene_notes(actor, room_id, version, msg_id, msgs, notes, query_text) -> None:
    """新居民在群聊或自己的单聊里记下的事：回复落库后与覆盖登记同一事务写入，不在房里公布内容；
    写入失败只记日志，不影响已经发出的回复。"""
    items = []
    for note in notes:
        kind, content = resolve_memory_kind(note.strip(), user_text=query_text)
        if content:
            items.append((kind, content))
    trigger = next((m.get("id") for m in reversed(msgs) if m.get("sender") == "user"), None)
    try:
        await resident_memory.write_explicit(actor, room_id, version=version, reply_msg_id=msg_id,
                                             trigger_msg_id=trigger, items=items)
    except Exception as exc:
        print(f"[RESIDENT_MEMORY] 没有记下：{type(exc).__name__}")


def _visible_to(room_roster: scenes.Roster, actor: str, msgs: list[dict]) -> list[dict]:
    """本人在场期间、作者写下时也在场的房内消息；不是从库里读出的临时消息（没有序号）原样保留。"""
    return [m for m in msgs or [] if "seq" not in m or room_roster.visible(actor, m)]


async def _skip_departed(actor: str, _q) -> None:
    """这一位生成期间成员变了或本人已离开：这次输出作废，收起已开始的气泡，其余在场的人照常接着说。"""
    prefix = actor if actor in residents.LEGACY_IDS else "resident"
    await _q.put({"type": f"{prefix}_done", "message": None, "sender": actor})


async def _reply_or_skip(actor: str, _q, digest, call):
    """一位居民这轮作废（成员变了或本人已离开）时收起它的气泡，原摘要交给后面的人照常接着说。"""
    try:
        return await call
    except residents.IdentityError:
        await _skip_departed(actor, _q)
        return digest


def _require_direct_partner(current: scenes.Roster) -> None:
    """停用居民的单聊只能看记录：发送、编辑重发在写入前就拒绝，不留没人回的话，也不删掉他说过的话。"""
    if current.kind == scenes.DIRECT and not current.speakers:
        name = residents.display_name(scenes.direct_partner(current))
        raise HTTPException(status_code=409, detail=f"{name}已停用，重新入住后才能接着聊；之前的聊天记录都还在")


async def _require_roster_version(room_id: str, version: int, actor: str | None = None) -> None:
    current = await _room_roster(room_id)
    if current.version != version:
        native_working_memory.clear("room", room_id)
        raise scenes.RosterChanged()
    if actor is not None:
        try:
            current.require(actor)
        except residents.IdentityError:
            native_working_memory.clear("room", room_id)
            raise


@dataclass(frozen=True)
class _SceneRules:
    """回复核里随场景变化的规则。场景就是房型，以成员表为准（resident_scenes），不按居民或入口判断。"""
    # 悄悄话（S4）：群聊里投递到发言者私聊、实时朗读念出原文、不再安排事后朗读；单聊里与其他标签一样只从正文剥离。
    whispers: bool
    # 缩减范围（扩员房、新居民）能否在这个场景发言。群聊与新居民单聊都开放：上下文由 scene_group_context
    # 按场景写说明、只读本房记录；新居民单聊里的单聊对象只看成员表（resident_scenes.direct_partner）。
    reduced: bool


_SCENE_RULES = {
    scenes.GROUP: _SceneRules(whispers=True, reduced=True),
    scenes.DIRECT: _SceneRules(whispers=False, reduced=True),
}


def _full_context_builder(scene: str, actor: str):
    """原两人在原获准范围里的上下文构造器：具名兼容绑定，群聊各用各的群聊构造器，单聊房只有原第二槽。
    每次调用时按名字取，测试替身与旧入口都经由原函数名；没有登记的组合显式拒绝。"""
    builders = {
        scenes.GROUP: {residents.PRIMARY: build_aion_group_context, residents.COMPANION: build_connor_group_context},
        scenes.DIRECT: {residents.COMPANION: build_connor_1v1_context},
    }
    builder = builders[scene].get(actor)
    if builder is None:
        raise residents.IdentityError()
    return builder


@_chatroom_reply_guard
async def _reply_resident(actor, room_id, msgs, context_limit, query_text, _q, *, scene, model_key="", steward_request="",
                          steward_recall=False,
                          tts_enabled=False, tts_voice="", digest_result=None, whisper_mode=False,
                          ambient_context: str = "", voice_call: bool = False, voice_runtime_text: str = "",
                          max_seq: int | None = None, independent_mode: bool = False,
                          allow_pass: bool = False, hold_save: bool = False, buffered_out: dict | None = None):
    """一位在场居民在房间里回复一次（群聊与单聊共用，单聊含 Lumi 与新居民）：上下文、线路、工具指令、落库与后续动作共用一套流程。

    scene 是调用方要回复的房型，进来前已与成员表核对（_chatroom_reply_guard）。场景之间的差异只在
    _SCENE_RULES 与 _full_context_builder 里；浏览器结果与书房引用按本房房型取。
    """
    rules = _SCENE_RULES[scene]
    room_roster = await _room_roster(room_id)
    room_roster.require(actor)
    room_opt = group_room_options.get_room_options(room_id) if scene == scenes.GROUP else group_room_options.default_room_options()
    anon = room_opt.get("anonymous") if scene == scenes.GROUP else None
    anon_active = isinstance(anon, dict) and bool(anon.get("active"))
    if anon_active and actor not in (anon.get("aliases") or {}):
        group_anonymous.ensure_member_alias(room_id, actor)
        room_opt = group_room_options.get_room_options(room_id)
        anon = room_opt.get("anonymous")

    # 本人看不到的房内消息（加入前、缺席期间）不作查询词、触发消息或工具依据；查询词取自房里
    # 最后一条而它对本人不可见时，改用本人能看到的最后一条，没有就为空。
    visible = _visible_to(room_roster, actor, msgs)
    if max_seq is not None:
        visible = [m for m in visible if "seq" not in m or int(m.get("seq") or 0) <= int(max_seq)]
    if msgs and visible[-1:] != msgs[-1:] and query_text == msgs[-1].get("content"):
        query_text = visible[-1]["content"] if visible else ""
    msgs = visible
    # 原两人在只有原成员的房里沿用原获准范围；扩员房、新居民或匿名讨论期只开放隔离聊天发言。
    full = resident_runtime.full_access(room_roster, actor) and not anon_active
    managed = steward.designated(room_roster) and actor == steward.actor()
    # 环境语音只对原获准范围开放；缩减范围只在开放给它的场景里发言。
    if not full and (ambient_context or not rules.reduced):
        raise residents.IdentityError()
    prefix = residents.stream_prefix(actor)
    route = _reply_route(actor, model_key, room_roster, full)
    store, _scope = memory_store.owner_binding(actor) if full else (None, None)
    # 旧第二槽在 Codex 工作区回复：可带浏览器结果、改写工作区路径，回复整段去掉首尾空白。
    codex_workspace = actor == residents.COMPANION
    if not hold_save:
        await _q.put({"type": "preparing", "sender": actor})
    toc_meta: dict = {}
    recall_trace = RecallTrace("chatroom") if store == "chatroom" and not ambient_context else None
    if full:
        history, digest_out = await _call_room_context_builder(
            _full_context_builder(scene, actor),
            room_id, msgs, context_limit, query_text,
            include_image_attachments=not bool(ambient_context),
            include_kitchen=True,
            digest_result=digest_result,
            whisper_mode=whisper_mode,
            voice_runtime_text=voice_runtime_text,
            toc_meta=toc_meta,
            recall_trace=recall_trace,
            participants=room_roster.speakers,
            max_seq=max_seq,
            independent_mode=independent_mode,
            allow_pass=allow_pass,
        )
    else:
        history, digest_out = await scene_group_context(
            actor, room_id, context_limit, scene=scene, participants=room_roster.speakers, model_key=route.key,
            query_text=query_text, max_seq=max_seq, independent_mode=independent_mode,
            allow_pass=allow_pass, anonymous_session=anon if anon_active else None, room_options=room_opt,
            steward_turn=managed and steward_recall, toc_refresh_out=toc_meta,
        )
    if full and not anon_active and not independent_mode:
        try:
            from cellar import build_space_context_blocks
            from context_blocks import CTX_ABILITY, CTX_RUNTIME, insert_context_message, instruction_insert_index

            _cellar_space_type = "chatroom_direct" if scene == scenes.DIRECT else "chatroom_group"
            _cellar_ability, _cellar_runtime = await build_space_context_blocks(
                actor,
                space_type=_cellar_space_type,
                space_id=str(room_id or ""),
                query_text=query_text,
            )
            if _cellar_ability:
                insert_context_message(history, instruction_insert_index(history), CTX_ABILITY, _cellar_ability)
            if _cellar_runtime:
                insert_context_message(history, instruction_insert_index(history), CTX_RUNTIME, _cellar_runtime)
        except Exception:
            pass
    if ambient_context:
        history.append({"role": "user", "content": append_message_meta(ambient_context, time.time(), "环境语音")})
    write_note = None
    if steward_request and managed:
        import steward_tools
        try:
            write_note = await steward_tools.prepare(room_id, steward_request, history)
        except Exception:
            await _chatroom_sys_msg(room_id, "查询未完成，未归档。请检查联网、Vault 连接或笔记标题。", _q)
            return
    _process_voice_attachments(history)
    msg_id = residents.message_id(actor, time.time())
    turn_id = f"turn_{msg_id}"
    if not hold_save:
        await _q.put({"type": f"{prefix}_start", "id": msg_id, "sender": actor, "roster_version": room_roster.version})
    kitchen_state = {}
    turn_tools: list[dict] = []

    full_text = ""
    has_error = False
    error_text = None
    tts_from_model = True
    roster_sig = [room_roster.version, list(room_roster.ids), list(room_roster.speakers)]
    if anon_active:
        roster_sig.append(f"anon:{anon['session_id']}")
    usage_meta: dict = {
        "_room_log": {"room_id": room_id, "msg_id": msg_id, "actor": actor},
        "_turn_id": turn_id,
        "_roster_signature": roster_sig,
    }
    if not full:
        usage_meta["_isolated_companion"] = True
    if anon_active or independent_mode:
        # 匿名讨论与独立作答强制一次性干净会话，绝不复用或污染 CLI 热会话。
        usage_meta["_ephemeral_session"] = True
    if managed:
        # shortcut: 可撤回生活卡不留在 CLI 热线程，有资料版本签名后再恢复热会话。
        usage_meta["_ephemeral_session"] = True
    if not anon_active and not independent_mode:
        native_working_memory.begin_room(usage_meta, route.resolved,
                                         toc_meta if full and not ambient_context else {}, whisper_mode)
    if full and not independent_mode:
        await cacl.room(history, usage_meta, msgs, query_text, toc_meta, whisper_mode or bool(ambient_context))
        if not ambient_context:
            await add_shared_post(history, query_text, room_messages=msgs, meta=usage_meta)
    if recall_trace is not None:
        usage_meta["_recall_trace"] = recall_trace
    transport_mode = "buffered" if hold_save else resolve_model_transport_mode(route.resolved)
    live_tts = None
    if not hold_save and not anon_active and transport_mode == "safe_live" and tts_enabled and tts_voice:
        live_tts = TTSStreamer(
            msg_id,
            tts_voice,
            manager,
            sse_queue=_q,
            low_latency_first_chunk=True,
            paced_by_playback=voice_call,
        )

    if full:
        if not independent_mode:
            with collect_turn_tools(turn_tools):
                await _maybe_inject_room_mcp_context(
                    history, msgs, query_text, route.key, actor=actor, room_id=room_id,
                    ambient_context=ambient_context,
                )
            if codex_workspace:
                await _maybe_handle_connor_browser_context(
                    history, query_text, room_id,
                    scope_type="private" if await _get_room_type(room_id) == scenes.DIRECT else "chatroom",
                )

    async def content_stream():
        from window_toc import stream_with_fresh_toc
        from study.chat_context import chatroom_audience, stream_with_study_reference

        usage_meta.pop("provider_error", None)
        _mark_first_text = model_started()
        if full and not independent_mode:
            study_audience = chatroom_audience(await _get_room_type(room_id)) if "/study#shelf=user&book=" in query_text and not ambient_context else ()
            source = kitchen_stream(history,
                    lambda prompts: stream_with_fresh_toc(
                        prompts, toc_meta, _refresh_room_toc_before_model, lambda ready: stream_with_study_reference(
                            ready, query_text, study_audience, usage_meta,
                            lambda materials: route.stream(materials, usage_meta),
                        ),
                    ),
                    actor=actor, scope='chatroom', parent_id=room_id, query=query_text, queue=_q, state=kitchen_state)
        else:
            # 缩减范围只复核本房资料，不接厨房、书房或跨窗能力。
            materials = history
            if managed:
                from steward_life_memory import fresh_context
                materials = await fresh_context(history, actor, room_id)
            async def refresh_scene(prompts, *, toc_meta):
                await _refresh_room_toc_before_model(prompts, toc_meta)
                if toc_meta.get("bg_msg_ref") is not None:
                    # 可撤回目录不留在缩减范围的 CLI 热线程里。
                    usage_meta["_ephemeral_session"] = True

            def generate(prompts):
                return stream_with_fresh_toc(
                    prompts, toc_meta if not full else {}, refresh_scene,
                    lambda ready: route.stream(ready, usage_meta),
                )

            if managed and steward_recall and not write_note and not anon_active and scene == scenes.DIRECT:
                from steward_life_memory import stream_with_lookup
                source = stream_with_lookup(materials, actor, room_id, route.key, generate)
            else:
                source = generate(materials)
        async for chunk in source:
            if usage_meta.get("provider_error"):
                raise RuntimeError(usage_meta["provider_error"])
            if chunk.startswith(CLI_STATUS_PREFIX):
                if not hold_save:
                    await _q.put({"type": f"{prefix}_status", "text": chunk[len(CLI_STATUS_PREFIX):], "sender": actor})
                yield StreamActivity()
                continue
            _mark_first_text(chunk)
            yield chunk

    with collect_turn_tools(turn_tools):
        transport_outcome = await _consume_chatroom_realtime_stream(
            content_stream,
            _q,
            chunk_type=f"{prefix}_chunk",
            model_key=route.resolved,
            tts_streamer=live_tts,
            transport_mode=transport_mode,
            read_private_whispers=rules.whispers and not anon_active,
            sender=actor,
            msg_id=msg_id,
        )
    if transport_outcome.manual_retry_required or transport_outcome.result.stop_reason:
        err_msg = transport_outcome.result.diagnostic_error or transport_outcome.result.stop_reason
        if hold_save and buffered_out is not None:
            buffered_out.update({
                "failed": True, "error": err_msg,
                "partial_text": transport_outcome.result.committed_text, "msg_id": msg_id,
            })
            return digest_out
        await _save_chatroom_reply_failure(
            room_id,
            actor,
            _q,
            err_msg,
            partial_text=transport_outcome.result.committed_text,
            msg_id=msg_id,
        )
        return digest_out
    stream_result = transport_outcome.result
    full_text = stream_result.committed_text
    safety_notice = stream_result.notice
    has_error = stream_result.stop_reason is not None
    error_text = stream_result.diagnostic_error or stream_result.stop_reason
    tts_from_model = bool(full_text)

    if codex_workspace:
        full_text = full_text.strip()
    if allow_pass and group_room_options.is_pass_reply(full_text):
        await _q.put({"type": f"{prefix}_skipped", "id": msg_id, "sender": actor, "reason": "pass"})
        return digest_out
    if not full_text.strip():
        if hold_save and buffered_out is not None:
            buffered_out.update({"failed": True, "error": error_text or "empty_response", "msg_id": msg_id})
            return digest_out
        await _save_chatroom_reply_failure(room_id, actor, _q, error_text or "empty_response", msg_id=msg_id)
        return digest_out
    raw_model_output = full_text

    # 生成期间成员变了或发言者被停用：旧输出与热上下文作废，工具指令也不执行。
    await _require_roster_version(room_id, room_roster.version, actor)
    # 工具指令处理（从文本中剥离并执行）
    from autonomy_state import check_wake_delivery
    await check_wake_delivery()
    scene_notes: list[str] = []
    if independent_mode:
        # 独立思考模式：允许原地闭环基础工具（联网搜索/网页读取/长文档追读），不提前写库或发房间系统提示；
        # 其余动作仍按隔离规则剥离，新居民保留记下自己的事（统一公开落库后写入）。
        scene_notes = MEMORY_CMD_PATTERN.findall(full_text) if actor not in residents.LEGACY_IDS else []
        resolved_text = await _resolve_independent_basic_tools(
            full_text,
            history,
            actor,
            room_id,
            room_roster,
            route,
            full=full,
            anon_active=anon_active,
            anon=anon,
            max_seq=max_seq,
            allow_web=not bool(write_note),
            turn_tools=turn_tools,
            turn_id=turn_id,
            source_log_id=usage_meta.get("system_log_id"),
        )
        clean_text = resolved_text if resolved_text is not None else _scene_reply_text(full_text)
        triggered, kitchen_atts = {}, []
    elif full:
        clean_text, triggered = await _process_model_reply(
            full_text, room_id, actor, msg_id, _q, query_text, msgs, turn_tools,
        )
        with collect_turn_tools(turn_tools):
            clean_text, kitchen_atts = await finish_kitchen_reply(clean_text, actor=actor, state=kitchen_state)
    else:
        # 未开放的动作即使模型输出也不执行，只从正文里去掉；新居民保留记下自己的事，
        # 并发放基础信息工具（联网搜索/网页读取遵循现有开关，长文档追读按在场可见边界校验）。
        scene_notes = MEMORY_CMD_PATTERN.findall(full_text) if actor not in residents.LEGACY_IDS else []
        display_label = (
            ((anon.get("aliases") or {}).get(actor) if (anon_active and isinstance(anon, dict)) else None)
            or _name_for_identity(actor)
        )
        clean_text, triggered = await _extract_scene_basic_tools(
            full_text,
            room_id,
            actor,
            msg_id,
            _q,
            allow_web=not bool(write_note),
            display_label=display_label,
        )
        kitchen_atts = []
    clean_text = _normalize_cli_bubble_breaks(clean_text, route.key)
    if allow_pass:
        clean_text = group_room_options.strip_pass_tags(clean_text)

    _tool_recs, _ = await _finalize_chatroom_turn_tools(
        raw_model_output=raw_model_output,
        usage_meta=usage_meta,
        msg_id=msg_id,
        turn_id=turn_id,
        turn_tools=turn_tools,
        kitchen_state=kitchen_state,
        triggered=triggered,
        has_error=has_error,
    )

    if not clean_text and (
        triggered.get("memory_search")
        or triggered.get("web_search")
        or triggered.get("doc_read")
        or (triggered == {"action_rejected": True} and not kitchen_atts)
    ):
        if not hold_save:
            await _q.put({"type": f"{prefix}_done", "message": None, "sender": actor})
            _fire_chatroom_followups(triggered, room_id, actor, route.key, msg_id)
        return digest_out

    if safety_notice:
        clean_text = f"{clean_text}\n\n[{safety_notice}]".strip()
    if codex_workspace:
        clean_text = _rewrite_connor_paths(clean_text)
    saved_imgs = await _extract_and_save_images(clean_text) if (full and not independent_mode) else []
    attachments = (
        saved_imgs + _music_attachments_from_triggered(triggered)
        + _luckin_attachments_from_triggered(triggered) + _toy_attachments_from_triggered(triggered)
        + triggered.get("delegation_works", [])
        + _private_whisper_attachments(triggered) + kitchen_atts
    )
    debug_payload = _chatroom_debug_payload(
        room_id=room_id,
        model_key=route.key,
        msg_id=msg_id,
        digest_result=digest_out,
        usage_meta=usage_meta,
        tool_executions=_tool_recs,
        turn_id=turn_id,
        has_error=has_error,
        error_text=error_text,
    )
    if hold_save and buffered_out is not None:
        buffered_out.update({
            "ready": True,
            "actor": actor,
            "prefix": prefix,
            "msg_id": msg_id,
            "clean_text": clean_text,
            "attachments": attachments,
            "reasoning_content": usage_meta.get("reasoning_content", "").strip(),
            "version": room_roster.version,
            "scene_notes": scene_notes,
            "debug_payload": debug_payload,
            "recall_meta": usage_meta if store == "chatroom" else None,
        })
        return digest_out

    # 合成与消息落库并行；正式排版不等待语音供应商。
    # 悄悄话只在群聊生效：实时朗读念出原文，也就不再安排事后朗读；单聊里已从正文剥离，照常朗读正文。
    whispered = rules.whispers and not anon_active and bool(PRIVATE_WHISPER_CMD_PATTERN.search(full_text))
    tts_text = _visible_chatroom_text(PRIVATE_WHISPER_CMD_PATTERN.sub(r"\1", full_text)) if whispered else clean_text
    tts_flush_task = None
    if not anon_active and tts_enabled and tts_voice and tts_text and tts_from_model:
        if live_tts is None:
            live_tts = TTSStreamer(msg_id, tts_voice, manager, sse_queue=_q, paced_by_playback=voice_call)
        if transport_outcome.used_fallback or transport_mode != "safe_live":
            live_tts.feed(tts_text)
        tts_flush_task = spawn_generation_task(live_tts.flush())

    try:
        saved_msg = await _save_msg(
            room_id, actor, clean_text, msg_id,
            attachments=attachments,
            auto_tts=(not anon_active) and not whispered and not safety_notice and tts_from_model and not (tts_enabled and tts_voice and clean_text),
            reasoning_content=usage_meta.get("reasoning_content", "").strip(),
            expect_version=room_roster.version,
        )
    except residents.IdentityError:
        native_working_memory.clear("room", room_id)
        raise
    if not has_error and saved_msg and not anon_active:
        native_working_memory.commit(usage_meta, saved_msg.get("content"))
    if write_note and saved_msg and not has_error and not safety_notice:
        await _require_roster_version(room_id, room_roster.version, actor)
        try:
            await steward_tools.archive(write_note, clean_text)
            notice = "已保存至 " + write_note[1]
        except Exception:
            notice = "未确认保存，请先查笔记核对；同名笔记请用「追加」。"
        await _chatroom_sys_msg(room_id, notice, _q, after_msg_id=msg_id)
    if scene_notes and saved_msg and not managed:
        await _write_scene_notes(actor, room_id, room_roster.version, msg_id, msgs, scene_notes, query_text)
    await _q.put({"type": f"{prefix}_done", "message": saved_msg, "sender": actor})
    # 保持 SSE 开放到音频发完，也保留群聊语音的先后顺序。
    if tts_flush_task:
        await tts_flush_task
    await _emit_chatroom_debug(_q, debug_payload, recall_meta=usage_meta if store == "chatroom" else None)

    # 触发后续动作（异步，不阻塞后续 AI 回复）
    _fire_chatroom_followups(triggered, room_id, actor, route.key, msg_id)

    return digest_out


async def _reply_aion(room_id, msgs, context_limit, query_text, model_key, _q, *,
                      tts_enabled=False, tts_voice="", digest_result=None, whisper_mode=False,
                      ambient_context: str = "", voice_call: bool = False, voice_runtime_text: str = "",
                      max_seq: int | None = None, independent_mode: bool = False,
                      allow_pass: bool = False, hold_save: bool = False, buffered_out: dict | None = None):
    """原主槽的群聊回复入口（自主醒来与编排沿用此名）；流程见 _reply_resident。"""
    return await _reply_resident(
        residents.PRIMARY, room_id, msgs, context_limit, query_text, _q, scene=scenes.GROUP, model_key=model_key,
        tts_enabled=tts_enabled, tts_voice=tts_voice, digest_result=digest_result, whisper_mode=whisper_mode,
        ambient_context=ambient_context, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        max_seq=max_seq, independent_mode=independent_mode, allow_pass=allow_pass,
        hold_save=hold_save, buffered_out=buffered_out,
    )


async def _reply_connor(room_id, msgs, context_limit, query_text, _q, *, connor_model_key="Codex",
                        tts_enabled=False, tts_voice="", digest_result=None, whisper_mode=False,
                        ambient_context: str = "", voice_call: bool = False, voice_runtime_text: str = "",
                        max_seq: int | None = None, independent_mode: bool = False,
                        allow_pass: bool = False, hold_save: bool = False, buffered_out: dict | None = None):
    """原第二槽的群聊回复入口（自主醒来与编排沿用此名）；流程见 _reply_resident。"""
    return await _reply_resident(
        residents.COMPANION, room_id, msgs, context_limit, query_text, _q, scene=scenes.GROUP,
        model_key=connor_model_key,
        tts_enabled=tts_enabled, tts_voice=tts_voice, digest_result=digest_result, whisper_mode=whisper_mode,
        ambient_context=ambient_context, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
        max_seq=max_seq, independent_mode=independent_mode, allow_pass=allow_pass,
        hold_save=hold_save, buffered_out=buffered_out,
    )


async def _generate_connor_reply(room_id, room, msgs, _q, context_limit, *, connor_model_key="Codex",
                                 tts_enabled=False, tts_connor_voice="", whisper_mode=False,
                                 voice_call: bool = False, voice_runtime_text: str = ""):
    """原第二槽的单聊回复入口（发送、编辑重发、重新生成沿用此名）；流程见 _reply_resident。

    room 只为兼容旧调用保留：房型以成员表为准，不是单聊就拒绝。查询词取房里最后一条消息。
    """
    return await _reply_resident(
        residents.COMPANION, room_id, msgs, context_limit, msgs[-1]["content"] if msgs else "", _q,
        scene=scenes.DIRECT, model_key=connor_model_key, tts_enabled=tts_enabled, tts_voice=tts_connor_voice,
        whisper_mode=whisper_mode, voice_call=voice_call, voice_runtime_text=voice_runtime_text,
    )


# ══════════════════════════════════════════════════
#  AI 互聊
# ══════════════════════════════════════════════════

@router.post("/rooms/{room_id}/ai-chat")
@cancellable("chatroom", _save_cancelled_reply)
async def trigger_ai_chat(room_id: str, body: AiChatTrigger):
    """触发 AI 互聊（Aion 和 Connor 轮流对话）"""
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    if room["type"] != scenes.GROUP:
        raise residents.IdentityError()
    room_opt = group_room_options.get_room_options(room_id)
    anon_active = isinstance(room_opt.get("anonymous"), dict) and bool(room_opt["anonymous"].get("active"))
    scene_chat = (
        anon_active
        or (await _room_roster(room_id)).speakers != residents.LEGACY_IDS
        or room_opt.get("speak_mode", "free") != "free"
    )
    max_rounds = body.rounds or room.get("ai_chat_rounds", 1)
    model_key = _resolve_aion_model(body.model, room=room)
    connor_model_key = _resolve_connor_model(body.connor_model, room=room)
    context_limit = room.get("context_minutes", 30)
    tts_enabled = body.tts_enabled
    tts_aion_voice = body.tts_aion_voice
    tts_connor_voice = body.tts_connor_voice

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_ai_chat():
        nonlocal msgs
        try:
            if scene_chat:
                await _scene_ai_chat(
                    room_id, msgs, max_rounds, context_limit, _q, model_key=model_key,
                    connor_model_key=connor_model_key, tts_enabled=tts_enabled,
                    tts_aion_voice=tts_aion_voice, tts_connor_voice=tts_connor_voice,
                )
                return
            digest = None
            digest_user_msg_id = next((m.get("id") for m in reversed(msgs) if m.get("sender") == "user"), None)
            reply_order = load_chatroom_config().get("reply_order", "random")
            for round_num in range(max_rounds):
                current_user_msg_id = next((m.get("id") for m in reversed(msgs) if m.get("sender") == "user"), None)
                if current_user_msg_id != digest_user_msg_id:
                    digest = None
                    digest_user_msg_id = current_user_msg_id
                await _q.put({"type": "round_start", "round": round_num + 1, "total": max_rounds})

                query_text = msgs[-1]["content"] if msgs else ""

                # 决定回复顺序
                if reply_order == "connor":
                    aion_first = False
                elif reply_order == "aion":
                    aion_first = True
                else:
                    aion_first = random.choice([True, False])

                if aion_first:
                    digest = await _reply_or_skip(residents.PRIMARY, _q, digest, _reply_aion(
                        room_id, msgs, context_limit, query_text, model_key, _q,
                        tts_enabled=tts_enabled, tts_voice=tts_aion_voice, digest_result=digest,
                    ))
                    _, msgs = await _load_room_and_messages(room_id)
                    digest = await _reply_or_skip(residents.COMPANION, _q, digest, _reply_connor(
                        room_id, msgs, context_limit, query_text, _q,
                        connor_model_key=connor_model_key,
                        tts_enabled=tts_enabled, tts_voice=tts_connor_voice, digest_result=digest,
                    ))
                else:
                    digest = await _reply_or_skip(residents.COMPANION, _q, digest, _reply_connor(
                        room_id, msgs, context_limit, query_text, _q,
                        connor_model_key=connor_model_key,
                        tts_enabled=tts_enabled, tts_voice=tts_connor_voice, digest_result=digest,
                    ))
                    _, msgs = await _load_room_and_messages(room_id)
                    digest = await _reply_or_skip(residents.PRIMARY, _q, digest, _reply_aion(
                        room_id, msgs, context_limit, query_text, model_key, _q,
                        tts_enabled=tts_enabled, tts_voice=tts_aion_voice, digest_result=digest,
                    ))

                # 重新加载消息
                _, msgs = await _load_room_and_messages(room_id)

        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_ai_chat())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(_mask_sse_event(room_id, data), ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


# ══════════════════════════════════════════════════
#  记忆
# ══════════════════════════════════════════════════

@router.get("/rooms/{room_id}/memories")
async def list_room_memories(room_id: str):
    (await _room_roster(room_id)).require(residents.COMPANION)
    await _ensure_chatroom_memory_source_column()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, room_id, scope, content, keywords, importance, created_at, unresolved, "
            "source_start_ts, source_end_ts, source_msg_id, memory_kind, evidence_summary, evidence_detail_level "
            f"FROM {ROOM_TABLE} WHERE {ROOM_SCOPE} AND COALESCE(archive_state,'active')='active' "
            "ORDER BY COALESCE(source_end_ts, source_start_ts, created_at) DESC",
        )
        rows = await cur.fetchall()
        result = []
        for row in rows:
            item = dict(row)
            if not item.get("memory_kind"):
                item["memory_kind"] = "daily" if (
                    item.get("source_start_ts") and item.get("source_end_ts")
                    and not str(item.get("source_msg_id") or "").strip()
                ) else "long_term"
            item["memory_kind_label"] = {'daily':'日常','friend':'朋友记忆','long_term':'长期重要'}.get(item['memory_kind'],'长期重要')
            explicit_source = bool(str(item.get("source_msg_id") or "").strip())
            source_ids = _source_ids_for_chatroom_memory(item)
            if explicit_source:
                item["source_count"] = len(source_ids)
            elif item.get("source_start_ts") and item.get("source_end_ts"):
                cur = await db.execute(
                    "SELECT COUNT(*) FROM chatroom_messages m "
                    f"WHERE {scenes.source_filter(residents.COMPANION)} AND m.id IS NOT NULL AND m.id != '' "
                    "AND sender != 'system' AND created_at >= ? AND created_at <= ?",
                    (item["source_start_ts"], item["source_end_ts"]),
                )
                item["source_count"] = (await cur.fetchone())[0]
            else:
                item["source_count"] = 0
            item.update(_memory_time_payload(item))
            result.append(item)
        return result


@router.post("/rooms/{room_id}/digest")
async def trigger_digest(room_id: str, body: Optional[DigestTrigger] = None):
    room_roster = await _room_roster(room_id)
    if steward.designated(room_roster):
        raise HTTPException(409, "管家私聊的生活记忆会随生活日记自动整理")
    newcomers = [key for key in room_roster.speakers if key not in residents.LEGACY_IDS]
    if not newcomers:
        room_roster.require(residents.COMPANION)
    result = {}
    if residents.COMPANION in room_roster.speakers:
        connor_model_key = _resolve_connor_model(body.connor_model if body else None)
        result = await digest_chatroom(model_key=connor_model_key)
    if newcomers:
        # 房里的新居民各自整理自己的记忆；一位失败不影响其他人。
        outcomes = {}
        for key in newcomers:
            try:
                outcomes[key] = await resident_memory.digest(key, minimum=1)
            except resident_memory.DigestError as exc:
                print(f"[RESIDENT_MEMORY] 整理没有登记：{exc}")
                outcomes[key] = {"ok": False, "message": f"整理失败：{exc}"}
            except Exception as exc:
                outcomes[key] = {"ok": False, "message": f"整理失败：{type(exc).__name__}"}
        result = {**result, "residents": outcomes}
    return result


@router.get("/rooms/{room_id}/reflect-memories/preview")
async def preview_reflect_memories(room_id: str):
    import group_memory_reflect
    async with get_db() as db:
        row = await (await db.execute("SELECT id, type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="房间不存在")
        if row[1] != scenes.GROUP:
            raise HTTPException(status_code=400, detail="只有群聊支持各自整理记忆")
    try:
        return await group_memory_reflect.preview_reflection(room_id)
    except (ValueError, residents.IdentityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/rooms/{room_id}/reflect-memories")
async def run_reflect_memories(room_id: str, body: Optional[ReflectMemoriesRequest] = None):
    import group_memory_reflect
    req = body or ReflectMemoriesRequest()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="房间不存在")
        if row["type"] != scenes.GROUP:
            raise HTTPException(status_code=400, detail="只有群聊支持各自整理记忆")
        room_dict = dict(row)
    aion_model = _resolve_aion_model(req.model, room=room_dict) if req.model else ""
    connor_model = _resolve_connor_model(req.connor_model, room=room_dict) if req.connor_model else ""
    try:
        return await group_memory_reflect.reflect_room_memories(
            room_id,
            scope_mode=req.scope_mode,
            recent_count=req.recent_count,
            start_msg_id=req.start_msg_id,
            end_msg_id=req.end_msg_id,
            chapter_ids=req.chapter_ids,
            actors=req.actors,
            aion_model=aion_model,
            connor_model=connor_model,
        )
    except (ValueError, residents.IdentityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/rooms/{room_id}/memories")
async def create_memory(room_id: str, body: MemoryCreate):
    async with get_db() as db:
        await scenes.check_room(db, room_id, residents.COMPANION, expected=scenes.DIRECT)
    scope = residents.COMPANION
    await _ensure_chatroom_memory_source_column()

    mem_id = await save_chatroom_memory(
        room_id=room_id,
        scope=scope,
        content=body.content,
        keywords=body.keywords,
        importance=body.importance,
        memory_kind=body.memory_kind if body.memory_kind in ('daily','friend') else 'long_term',
        evidence_summary=body.evidence_summary,
    )
    return {"ok": True, "id": mem_id}


@router.put("/memories/{mem_id}")
async def update_memory(mem_id: str, body: MemoryUpdate):
    await _ensure_chatroom_memory_source_column()
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if not await (await db.execute(f"SELECT 1 FROM {ROOM_TABLE} WHERE id=? AND {ROOM_SCOPE}",
                                       (mem_id,))).fetchone():
            return {"ok": False, "message": "Memory not found"}
        sets, vals = [], []
        if body.content is not None:
            sets.append("content=?")
            vals.append(body.content)
        if body.keywords is not None:
            sets.append("keywords=?")
            vals.append(body.keywords)
        if body.importance is not None:
            sets.append("importance=?")
            vals.append(body.importance)
        if body.memory_kind is not None:
            kind = body.memory_kind if body.memory_kind in ('daily','friend') else 'long_term'
            sets.append("memory_kind=?")
            vals.append(kind)
            if kind == 'long_term':
                review = await long_term_promotion_review(db, 'chatroom_memories', mem_id)
                sets.extend(f"{name}=?" for name in review)
                vals.extend(review.values())
        if body.unresolved is not None:
            sets.append("unresolved=?")
            vals.append(1 if body.unresolved else 0)
        if body.evidence_summary is not None:
            sets.append("evidence_summary=?")
            vals.append(str(body.evidence_summary or "").strip())
        if sets:
            vals.append(mem_id)
            await db.execute(f"UPDATE {ROOM_TABLE} SET {', '.join(sets)} WHERE id=? AND {ROOM_SCOPE}", vals)
            if body.memory_kind == "daily":
                from memory_compression import normalize_downgraded_fact
                await normalize_downgraded_fact(db, "chatroom_memories", mem_id)
            await db.commit()

            # 如果内容修改了，重新生成 embedding
            if body.content is not None:
                emb = await get_embedding(body.content)
                if emb:
                    from memory import _pack_embedding
                    await db.execute(f"UPDATE {ROOM_TABLE} SET embedding=? WHERE id=? AND {ROOM_SCOPE} AND content=?",
                                     (_pack_embedding(emb), mem_id, body.content))
                    await db.commit()
    return {"ok": True}


@router.patch("/memories/{mem_id}/unresolved")
async def toggle_memory_unresolved(mem_id: str):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            f"SELECT unresolved FROM {ROOM_TABLE} WHERE id=? AND {ROOM_SCOPE}",
            (mem_id,),
        )
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "message": "Memory not found"}
        new_val = 0 if row["unresolved"] else 1
        await db.execute(
            f"UPDATE {ROOM_TABLE} SET unresolved=? WHERE id=? AND {ROOM_SCOPE}",
            (new_val, mem_id),
        )
        await db.commit()
    return {"ok": True, "unresolved": new_val}


@router.get("/memories/{mem_id}/source-legacy")
async def get_memory_source_legacy(mem_id: str):
    """追溯聊天室记忆对应的原始聊天记录（私聊+群聊）"""
    import aiosqlite
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(f"SELECT source_start_ts, source_end_ts FROM {ROOM_TABLE} WHERE id=? AND {ROOM_SCOPE}", (mem_id,))
        mem = await cur.fetchone()
    if not mem or not mem["source_start_ts"] or not mem["source_end_ts"]:
        return {"ok": False, "message": "该记忆没有可追溯的原文"}

    user_name, ai_name, connor_name = get_chatroom_names()
    start_ts, end_ts = mem["source_start_ts"], mem["source_end_ts"]

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT sender, content, created_at FROM chatroom_messages m "
            f"WHERE {scenes.source_filter(residents.COMPANION)} AND sender != 'system' AND created_at >= ? AND created_at <= ? "
            "ORDER BY created_at ASC",
            (start_ts, end_ts),
        )
        rows = await cur.fetchall()

    name_map = {"user": user_name, "aion": ai_name, "connor": connor_name}
    messages = []
    for r in rows:
        messages.append({
            "role": "user" if r["sender"] == "user" else "assistant",
            "name": residents.display_name(r["sender"], name_map),
            "content": r["content"],
            "created_at": r["created_at"],
        })
    return {"ok": True, "messages": messages}


@router.get("/memories/{mem_id}/source")
async def get_memory_source(mem_id: str):
    from memory_compression import resolve_source_message_ids

    await _ensure_chatroom_memory_source_column()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, content, keywords, source_start_ts, source_end_ts, source_msg_id, "
            "compression_batch_id "
            f"FROM {ROOM_TABLE} WHERE id=? AND {ROOM_SCOPE}",
            (mem_id,),
        )
        mem = await cur.fetchone()
    if not mem:
        return {"ok": False, "message": "Memory not found"}
    selected_ids = set(_source_ids_for_chatroom_memory(mem))
    if not selected_ids and str(mem["compression_batch_id"] or "").strip():
        selected_ids.update(await resolve_source_message_ids("chatroom", mem_id))
    if not selected_ids and (not mem["source_start_ts"] or not mem["source_end_ts"]):
        return {"ok": False, "message": "No source messages for this memory"}

    user_name, ai_name, connor_name = get_chatroom_names()
    name_map = {"user": user_name, "aion": ai_name, "connor": connor_name}
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        rows = await source_rows(db, "chatroom", ids=list(selected_ids) if selected_ids else None,
                                 start=mem["source_start_ts"], end=mem["source_end_ts"])
        cellar_ids = await cellar_event_source_ids(db, [r["id"] for r in rows if r["role"] == "system"])
    messages = [{
        "id": row["id"],
        "role": "system" if row["role"] == "system" else ("user" if row["role"] == "user" else "assistant"),
        "name": CELLAR_EVENT_SOURCE_NAME if row["role"] == "system" else residents.display_name(row["role"], name_map),
        "content": row["content"], "created_at": row["created_at"],
    } for row in rows if row["role"] != "system" or row["id"] in cellar_ids]

    exact_mode = bool(selected_ids)
    keywords = _chatroom_keyword_list(mem["keywords"])
    needles = _chatroom_content_needles(mem["content"])
    scored = []
    for msg in messages:
        score = 1.0 if msg["id"] in selected_ids else _chatroom_source_score(mem, msg, keywords, needles)
        scored.append((score, msg["id"]))
    recommended_ids = selected_ids
    if not exact_mode and scored:
        positive = [(score, source_id) for score, source_id in scored if score > 0]
        positive.sort(key=lambda item: item[0], reverse=True)
        recommended_ids = {source_id for _, source_id in positive[:8]}

    messages.sort(key=lambda x: x["created_at"])
    for msg in messages:
        msg["selected"] = msg["id"] in recommended_ids
        msg["recommended"] = msg["selected"]
    return {
        "ok": True,
        "messages": messages,
        "selected_count": sum(1 for msg in messages if msg["selected"]),
        "selection_mode": "saved" if exact_mode else "suggested",
    }


@router.post("/memories/{mem_id}/source-selection")
async def save_memory_source_selection(mem_id: str, body: MemorySourceSelection):
    await _ensure_chatroom_memory_source_column()
    now = time.time()
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            f"SELECT id, source_msg_id, source_start_ts, source_end_ts FROM {ROOM_TABLE} WHERE id=? AND {ROOM_SCOPE}",
            (mem_id,),
        )
        before = await cur.fetchone()
        if not before:
            return {"ok": False, "message": "Memory not found"}
        source_ids, source_start, source_end = await legacy_source_selection(db, "chatroom", body.source_message_ids)
        source_text = json.dumps(source_ids, ensure_ascii=False)
        await db.execute(
            "CREATE TABLE IF NOT EXISTS chatroom_memory_source_edit_log ("
            "id TEXT PRIMARY KEY, mem_id TEXT NOT NULL, before_json TEXT, after_json TEXT, created_at REAL NOT NULL)"
        )
        before_dict = dict(before)
        after_dict = {
            "id": mem_id,
            "source_msg_id": source_text,
            "source_start_ts": source_start,
            "source_end_ts": source_end,
        }
        await db.execute(
            "INSERT INTO chatroom_memory_source_edit_log (id, mem_id, before_json, after_json, created_at) VALUES (?,?,?,?,?)",
            (
                f"chatroom_mem_source_edit_{time.time_ns()}",
                mem_id,
                json.dumps(before_dict, ensure_ascii=False),
                json.dumps(after_dict, ensure_ascii=False),
                now,
            ),
        )
        await db.execute(
            f"UPDATE {ROOM_TABLE} SET source_msg_id=?, source_start_ts=?, source_end_ts=? WHERE id=? AND {ROOM_SCOPE}",
            (source_text, source_start, source_end, mem_id),
        )
        await db.commit()
    return {
        "ok": True,
        "id": mem_id,
        "source_msg_id": source_text,
        "source_start_ts": source_start,
        "source_end_ts": source_end,
        "selected_count": len(source_ids),
        **_memory_time_payload({"source_start_ts": source_start, "source_end_ts": source_end}),
    }


@router.delete("/memories/{mem_id}")
async def delete_memory(mem_id: str):
    async with get_db() as db:
        removed = await db.execute(f"DELETE FROM {ROOM_TABLE} WHERE id=? AND {ROOM_SCOPE}", (mem_id,))
        if not removed.rowcount:
            return {"ok": False, "message": "Memory not found"}
        await db.commit()
    return {"ok": True}
