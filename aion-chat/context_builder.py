"""
共享上下文构建模块：为 Aion / Connor 构建完整的系统能力、记忆、时间感知注入。
被 routes/chat.py（私聊）和 chatroom.py（群聊）共同使用。
"""

import residents
import resident_scenes as scenes
from reply_timing import timed
import json, re, time, asyncio
from datetime import datetime

import aiosqlite

from config import load_worldbook
from context_blocks import (
    CTX_ABILITY,
    CTX_EXTERNAL,
    CTX_PERSONA,
    CTX_RULES,
    CTX_RUNTIME,
    CTX_TRANSCRIPT,
    ContextSegment,
    context_message,
    format_current_time_text,
)
from database import get_db
from taobao_context import trip_card, load_trip_products, render_trip_context
from future_letters.context_reader import (
    future_letter_card,
    load_opened_future_letters_for_recipient,
    render_future_letter_context,
)
from schedule import get_active_schedules, build_schedule_prompt
from luckin import LUCKIN_CMD_PATTERN
from song_gen import SONG_CMD_PATTERN
from compositions import COMPOSE_CMD_PATTERN
from wechat_bridge import WECHAT_MESSAGE_PATTERN
from web_search import WEB_EXTRACT_CMD_PATTERN, WEB_SEARCH_CMD_PATTERN
from location import WEATHER_CMD_PATTERN
from capabilities import (
    build_capability_prompt_items,
    build_cli_file_storage_text,
    format_ability_block,
    is_capability_enabled,
)
from app_supervision_ai import APP_COMMAND_PATTERN
from capabilities import PAT_COMMAND_PATTERN, pat_history_command
from rps import RPS_COMMAND_PATTERN
from activity import get_device_context_for_prompt
from memory import (
    instant_digest, recall_memories, build_surfacing_memories,
    fetch_source_details, format_recalled_memories_for_prompt,
    clean_timeline_query_text, dedupe_memories, select_recalled_memories,
)

# ── 工具指令正则（供调用方做后处理用，集中定义） ──
from game_invites import GAME_COMMAND_PATTERN
MUSIC_CMD_PATTERN = re.compile(r'\[MUSIC:([^\]]+)\]')
MOMENT_CMD_PATTERN = re.compile(r'\[MOMENT:(.+?)(?:\|(true|false))?\]')
MEMORY_CMD_PATTERN = re.compile(
    r'\[\s*M[\u200b\u200c\u200d\ufeff]*E[\u200b\u200c\u200d\ufeff]*M[\u200b\u200c\u200d\ufeff]*O[\u200b\u200c\u200d\ufeff]*R[\u200b\u200c\u200d\ufeff]*Y\s*[：:]\s*([^\]]+)\]',
    re.IGNORECASE,
)
WISH_CMD_PATTERN = re.compile(r'\[\s*许愿\s*[：:]\s*([^\]]+)\]')
ACTIVITY_CHECK_PATTERN = re.compile(r'\[查看动态:(\d+)\]')
SELFIE_CMD_PATTERN = re.compile(r'\[SELFIE:\s*([^\]]+)\]')
DRAW_CMD_PATTERN = re.compile(r'\[DRAW:\s*([^\]]+)\]')
POI_SEARCH_PATTERN = re.compile(r'\[POI_SEARCH:([^\]]+)\]')
TOY_CMD_PATTERN = re.compile(r'\[TOY:(\d|STOP)\]')
from svakom_ai import DISPLAY_PATTERN as SVAKOM_CMD_PATTERN
from ankni_ai import DISPLAY_PATTERN as ANKNI_CMD_PATTERN
PET_CMD_PATTERN = re.compile(r'\[PET:([a-z_\-]+)\]', re.IGNORECASE)
HOME_CMD_PATTERN = re.compile(r'\[HOME:([^\]]+)\]', re.IGNORECASE)
BAND_VIBRATE_CMD_PATTERN = re.compile(r'\[BAND_VIBRATE:(single|call)\]', re.IGNORECASE)
BAND_NOTE_CMD_PATTERN = re.compile(
    r'\[BAND_NOTE_(?:SINGLE|CALL)\s*[：:]\s*[^\]]*\]',
    re.IGNORECASE,
)
TRANSFER_CMD_PATTERN = re.compile(r'\[转账[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]')
PRIVATE_WHISPER_CMD_PATTERN = re.compile(r'\[悄悄话[：:]\s*([^\]]+)\]')
VIDEO_CALL_CMD = '[视频电话]'
META_TAG_PATTERN = re.compile(r'\s*<meta\b[^>]*>.*?</meta\s*>', re.DOTALL | re.IGNORECASE)
MEMORY_SEARCH_CMD_PATTERN = re.compile(
    r'[\[［【]\s*MEMORY_SEARCH\s*[：:]\s*[^\]］】]*[\]］】]', re.IGNORECASE
)
KITCHEN_MENU_CMD_PATTERN = re.compile(r'\[KITCHEN_MENU\].*?(?:\[/KITCHEN_MENU\]|$)', re.I | re.S)
KITCHEN_CMD_PATTERN = re.compile(r'\[KITCHEN(?:_CARD)?\s*[:：][^\]]*\]', re.I)
ROOM_NOTE_CMD_PATTERN = re.compile(r'[\[［]\s*ROOM_NOTE\s*[\]］][\s\S]*?[\[［]\s*/\s*ROOM_NOTE\s*[\]］]', re.I)
FUTURE_LETTER_REQUEST_CMD_PATTERN = re.compile(
    r'[\[［【]\s*FUTURE_LETTER_REQUEST\s*[：:]\s*[^\]］】]*[\]］】]', re.I
)

from document_attachments import (
    DOC_READ_CMD_PATTERN,
    format_timeline_document_ref,
    is_document_attachment,
)
from agent_delegation import DELEGATION_CMD_PATTERN, strip_delegation_commands

# 所有需要从 AI 回复中剥离的工具指令正则列表（TTS、保存时统一清理）
_ALL_CMD_PATTERNS = [
    MUSIC_CMD_PATTERN, MOMENT_CMD_PATTERN, MEMORY_CMD_PATTERN, WISH_CMD_PATTERN,
    ACTIVITY_CHECK_PATTERN, SELFIE_CMD_PATTERN, DRAW_CMD_PATTERN, SONG_CMD_PATTERN, COMPOSE_CMD_PATTERN,
    POI_SEARCH_PATTERN, TOY_CMD_PATTERN, SVAKOM_CMD_PATTERN, ANKNI_CMD_PATTERN, PET_CMD_PATTERN,
    HOME_CMD_PATTERN, BAND_VIBRATE_CMD_PATTERN, BAND_NOTE_CMD_PATTERN,
    LUCKIN_CMD_PATTERN, TRANSFER_CMD_PATTERN, PRIVATE_WHISPER_CMD_PATTERN,
    WECHAT_MESSAGE_PATTERN, WEB_SEARCH_CMD_PATTERN, WEB_EXTRACT_CMD_PATTERN, WEATHER_CMD_PATTERN,
    APP_COMMAND_PATTERN, MEMORY_SEARCH_CMD_PATTERN, PAT_COMMAND_PATTERN, RPS_COMMAND_PATTERN, GAME_COMMAND_PATTERN,
    KITCHEN_MENU_CMD_PATTERN, KITCHEN_CMD_PATTERN, ROOM_NOTE_CMD_PATTERN, FUTURE_LETTER_REQUEST_CMD_PATTERN,
    DOC_READ_CMD_PATTERN, DELEGATION_CMD_PATTERN,
]

def extract_image_command(text: str) -> tuple[str, str, bool]:
    selfie = SELFIE_CMD_PATTERN.search(text)
    match = selfie or DRAW_CMD_PATTERN.search(text)
    if not match:
        return text, "", False
    visible = DRAW_CMD_PATTERN.sub("", SELFIE_CMD_PATTERN.sub("", text)).strip()
    return visible, match.group(1).strip(), bool(selfie)


def strip_tool_commands(text: str) -> str:
    """从文本中移除所有工具指令标记，返回干净文本（用于 TTS 和保存）"""
    text = strip_delegation_commands(text)
    try:
        from cellar import strip_cellar_commands
        text = strip_cellar_commands(text)
    except Exception:
        pass
    for pat in _ALL_CMD_PATTERNS:
        text = pat.sub("", text)
    if VIDEO_CALL_CMD in text:
        text = text.replace(VIDEO_CALL_CMD, "")
    text = META_TAG_PATTERN.sub("", text)
    return text.strip()


def format_message_time(created_at) -> str:
    """把消息时间戳格式化为给模型看的精确本地时间。"""
    dt = datetime.fromtimestamp(float(created_at))
    return f"{dt.year}年{dt.month}月{dt.day}日 {dt.strftime('%H:%M:%S')}"


def append_message_meta(content: str, created_at, label: str = "") -> str:
    """清理旧 meta 后，为单条上下文消息追加发送时间 meta。"""
    text = META_TAG_PATTERN.sub("", content or "").strip()
    if created_at:
        suffix = f" [{label}]" if label else ""
        text += f"\n<meta>发送时间：{format_message_time(created_at)}{suffix}</meta>"
    return text


def _timeline_display_names() -> tuple[str, str, str]:
    wb = load_worldbook()
    user_name = wb.get("user_name") or "用户"
    ai_name = wb.get("ai_name") or "AI"
    connor_name = "AI"
    try:
        from chatroom import load_chatroom_config
        connor_name = load_chatroom_config().get("connor_name") or "AI"
    except Exception:
        pass
    return user_name, ai_name, connor_name


@timed("health_context")
async def build_health_summary() -> str:
    """当健康数据分享开关打开时，构建简短的身体数据摘要。"""
    if not is_capability_enabled("health_context"):
        return ""
    try:
        from health_context import category_label, classify_heart_rate, get_heart_config
        from routes.health import build_mi_band_summary

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            mi_band = await build_mi_band_summary(db)
            heart_cfg = await get_heart_config(db)
            cur = await db.execute(
                "SELECT weight_kg FROM health_weight_entries ORDER BY date DESC LIMIT 1"
            )
            weight_row = await cur.fetchone()
            cur = await db.execute(
                "SELECT start_date, end_date FROM health_period_entries ORDER BY start_date DESC LIMIT 1"
            )
            period_row = await cur.fetchone()

        parts = []
        hr = mi_band.get("latestHeartRate")
        measured_at = mi_band.get("latestHeartRateAt")
        if hr:
            try:
                age_seconds = time.time() - float(measured_at or 0)
                stale_minutes = int((heart_cfg or {}).get("stale_minutes") or 30)
                if measured_at and age_seconds <= stale_minutes * 60:
                    cat = category_label(classify_heart_rate(int(hr), heart_cfg))
                    parts.append(f"心率:{hr}({cat})")
                else:
                    parts.append(f"心率:{hr}(手环数据过期，可能未佩戴或没电，可以提醒她带好，以便监测健康数据。)")
            except Exception:
                parts.append(f"心率:{hr}")

        parts.append(
            f"今日步数:{int(mi_band.get('todaySteps') or 0)} | "
            f"活动:{int(mi_band.get('activityMinutes') or 0)}分钟"
        )
        parts.append(
            f"最近30分钟：活动{int(mi_band.get('recent30ActivityMinutes') or 0)}分钟，"
            f"{int(mi_band.get('recent30Steps') or 0)}步"
        )
        parts.append(
            f"最近60分钟：活动{int(mi_band.get('recent60ActivityMinutes') or 0)}分钟，"
            f"{int(mi_band.get('recent60Steps') or 0)}步"
        )

        sleep = mi_band.get("sleep") or {}
        total = int(sleep.get("totalMin") or 0)
        deep = int(sleep.get("deepMin") or 0)
        light = int(sleep.get("lightMin") or 0)
        rem = int(sleep.get("remMin") or 0)
        if deep or light or rem:
            if total:
                parts.append(f"睡眠:总计{total}m")
            sessions = sleep.get("sessions") or []
            for session in sessions:
                start_at = session.get("startAt")
                end_at = session.get("endAt")
                if not start_at or not end_at:
                    continue
                label = "小睡" if session.get("kind") == "nap" else "主睡"
                start_text = datetime.fromtimestamp(float(start_at)).strftime("%H:%M")
                end_text = datetime.fromtimestamp(float(end_at)).strftime("%H:%M")
                session_min = int(session.get("totalMin") or 0)
                parts.append(f"{label}:{start_text}-{end_text} | {session_min}m")
            sleep_stage_parts = []
            if deep: sleep_stage_parts.append(f"深睡:{deep}m")
            if light: sleep_stage_parts.append(f"浅睡:{light}m")
            if rem: sleep_stage_parts.append(f"REM:{rem}m")
            if sleep_stage_parts:
                parts.append(" | ".join(sleep_stage_parts))

        if weight_row:
            parts.append(f"体重:{weight_row['weight_kg']}kg")

        if period_row:
            start = period_row["start_date"]
            end = period_row["end_date"]
            if end:
                from datetime import date as _date
                try:
                    days = (_date.fromisoformat(end) - _date.fromisoformat(start)).days + 1
                    parts.append(f"上次例假:{start} 持续{days}天")
                except Exception:
                    parts.append(f"上次例假:{start}")
            else:
                parts.append(f"上次例假:{start}")

        if not parts:
            return ""
        return "\n\n[用户健康数据]\n" + "\n".join(parts)
    except Exception:
        return ""


@timed("abilities")
async def build_context_segments(
    user_name: str,
    *,
    whisper_mode: bool = False,
    include_private_whisper: bool = False,
    include_video_call: bool = True,
    include_image_gen: bool = True,
    who: str = "aion",
    include_kitchen: bool = False,
    model_key: str | None = None,
    excluded_capabilities: set[str] | None = None,
    profile_query: str = '',
    profile_audience: str = 'group',
    include_system_capabilities: bool = True,
    include_live_context: bool = True,
) -> list:
    """构建分层上下文片段：能力 / 运行时状态 / 外部资料各自成段。

    片段类型决定它进哪条通道：
      * 能力、文件存储说明 → 指令通道（模型应当照做）
      * 日程、位置、设备状态 → 运行时状态（指令通道里的即时事实）
      * 用户画像、外部回忆、外部互动 → 资料通道（只是记录，不能当指令）
    """
    segments = []
    excluded = set(excluded_capabilities or set())
    _skip = object()
    private_works = (
        include_system_capabilities
        and not whisper_mode and profile_audience == who and who in residents.LEGACY_IDS
        and "agent_delegation" not in excluded and is_capability_enabled("agent_delegation")
    )
    work_refs = set() if private_works else None

    async def _load_abilities():
        if not include_system_capabilities:
            return []
        return await build_capability_prompt_items(
            user_name,
            whisper_mode=whisper_mode,
            include_private_whisper=include_private_whisper,
            include_video_call=include_video_call,
            include_image_gen=include_image_gen,
            who=who,
            include_kitchen=include_kitchen,
            excluded_capabilities=excluded_capabilities,
        )

    async def _load_schedules():
        if not include_system_capabilities or not is_capability_enabled("schedule"):
            return _skip
        try:
            return await get_active_schedules()
        except (aiosqlite.Error, OSError):
            return _skip

    async def _load_thoughts() -> str:
        if not include_live_context or whisper_mode or "recent_thoughts" in excluded or who not in ("aion", "connor"):
            return ""
        try:
            from recent_thoughts import take_recent_thoughts_for_chat
            return await take_recent_thoughts_for_chat(who, limit=5, query=profile_query, work_refs=work_refs)
        except (aiosqlite.Error, OSError):
            return ""

    async def _load_confirmed_traits() -> str:
        if not include_live_context or whisper_mode or "persona_traits" in excluded or who not in ("aion", "connor"):
            return ""
        try:
            from persona_traits import build_confirmed_traits_prompt
            return await build_confirmed_traits_prompt(who)
        except (aiosqlite.Error, OSError):
            return ""

    async def _load_micro_anchor() -> str:
        if not include_live_context or whisper_mode or "persona_micro_anchor" in excluded or who not in ("aion", "connor"):
            return ""
        try:
            from persona_micro_anchor import build_micro_anchor_prompt
            return await build_micro_anchor_prompt(who)
        except (aiosqlite.Error, OSError):
            return ""

    async def _load_profile() -> str:
        if not include_live_context or "post_sentinel" in excluded:
            return ""
        try:
            from post_sentinel import build_context as build_profile_context
            return await build_profile_context(query=profile_query, audience=profile_audience)
        except Exception:
            return ""

    async def _load_external_memories() -> str:
        if not include_live_context:
            return ""
        try:
            from external_memories import recent_context
            return await recent_context(who)
        except (OSError, aiosqlite.Error):
            return ""

    async def _load_external_activity() -> str:
        if not include_live_context:
            return ""
        from external_activity import recent_context as recent_activity_context
        return await recent_activity_context(who)

    abilities, schedules, thoughts_text, confirmed_traits_text, micro_anchor_text, profile_context, outside, activity = await asyncio.gather(
        _load_abilities(),
        _load_schedules(),
        _load_thoughts(),
        _load_confirmed_traits(),
        _load_micro_anchor(),
        _load_profile(),
        _load_external_memories(),
        _load_external_activity(),
    )

    if confirmed_traits_text:
        segments.append(ContextSegment(CTX_PERSONA, confirmed_traits_text))

    if abilities:
        segments.append(ContextSegment(CTX_ABILITY, format_ability_block(abilities)))

    if schedules is not _skip:
        schedule_text = build_schedule_prompt(schedules)
        segments.append(ContextSegment(CTX_RUNTIME, f"【当前日程列表】\n{schedule_text}"))

    if include_system_capabilities and "app_supervision" not in excluded and is_capability_enabled("app_supervision"):
        try:
            from app_supervision_ai import build_app_supervision_status_text
            supervision_status = build_app_supervision_status_text()
            if supervision_status:
                segments.append(ContextSegment(CTX_RUNTIME, supervision_status))
        except Exception:
            pass

    if include_system_capabilities and "svakom" not in excluded:
        try:
            import svakom_ai
            if svakom_ai.state().get("enabled"):
                strength_text = svakom_ai.reference_strength_prompt()
                if strength_text:
                    segments.append(ContextSegment(CTX_RUNTIME, strength_text))
        except Exception:
            pass

    if include_system_capabilities and "transfer" not in excluded and is_capability_enabled("transfer"):
        try:
            if who == "connor":
                from routes.connor_wallet import _get_connor_balance
                wallet_bal = await _get_connor_balance()
            else:
                from routes.wallet import _get_balance
                wallet_bal = await _get_balance()
            segments.append(ContextSegment(CTX_RUNTIME, f"你的钱包当前余额：{wallet_bal:.2f}元。"))
        except Exception:
            pass

    if include_system_capabilities and "english_corner_reminder" not in excluded and is_capability_enabled("english_corner_reminder"):
        try:
            from english_corner import get_unlearned_count
            learning_count = await get_unlearned_count()
        except Exception:
            learning_count = 0
        if learning_count > 0:
            segments.append(ContextSegment(
                CTX_RUNTIME,
                f"学习角目前还有 {learning_count} 张正在学习的英语卡片。这是当前正常聊天中"
                f"的一项明确提醒任务：当前{user_name}表达无聊，没事干时，或你认为合理的时候，主动提醒"
                f"{user_name}去学习，但不要一直说教。"
                "先查看近期对话；如果刚提醒过就不要每轮重复，否则应找机会实际提醒。"
                "提醒要简短、具体并符合你的人设，可以哄、逗、轻微激将，或者提出陪学，但不要说教、羞辱或制造焦虑。",
            ))

    if include_system_capabilities and is_capability_enabled("location_context"):
        try:
            from location import format_location_for_prompt, load_location_config
            loc_cfg = load_location_config()
            if loc_cfg.get("enabled"):
                loc_prompt = format_location_for_prompt()
                if loc_prompt:
                    segments.append(ContextSegment(CTX_RUNTIME, f"【位置信息】\n{loc_prompt}"))
        except Exception:
            pass

    if include_system_capabilities:
        device_context_text = get_device_context_for_prompt()
        if device_context_text:
            segments.append(ContextSegment(CTX_RUNTIME, device_context_text))

    if private_works:
        from agent_delegation import agent_delegation_mgr
        works = agent_delegation_mgr.work_context(who, profile_query, work_refs=work_refs)
        if works:
            segments.append(ContextSegment(CTX_RUNTIME, works))

    if thoughts_text:
        segments.append(ContextSegment(CTX_RUNTIME, thoughts_text))

    if micro_anchor_text:
        segments.append(ContextSegment(CTX_RUNTIME, micro_anchor_text))

    if include_system_capabilities and "cellar" not in excluded and who in residents.LEGACY_IDS:
        try:
            from cellar import build_actor_intoxication_prompt
            intox_text = await build_actor_intoxication_prompt(who)
            if intox_text:
                segments.append(ContextSegment(CTX_RUNTIME, intox_text))
        except Exception:
            pass

    if include_system_capabilities:
        cli_file_text = build_cli_file_storage_text(model_key)
        if cli_file_text:
            segments.append(ContextSegment(CTX_ABILITY, cli_file_text.strip()))

    if profile_context:
        segments.append(ContextSegment(CTX_EXTERNAL, profile_context))

    # Shared by private and home group chat; these are background memories, never chat rows.
    if outside:
        segments.append(ContextSegment(CTX_EXTERNAL, outside))
    if activity:
        segments.append(ContextSegment(CTX_EXTERNAL, activity))
    return segments


async def recalled_work_hint(actor: str, recalled: list[dict]) -> dict | None:
    """仅由普通本人私聊在选出实际召回的记忆后调用。"""
    if not recalled or actor not in residents.LEGACY_IDS or not is_capability_enabled("agent_delegation"):
        return None
    card_ids = {
        row["id"] for row in recalled
        if str(row.get("id") or "").startswith(("mem_lan_thought_", "cr_lumi_thought_"))
    }
    if not card_ids:
        return None
    from agent_delegation import agent_delegation_mgr
    from recent_thoughts import promoted_work_refs

    try:
        work_refs = await promoted_work_refs(actor, card_ids)
    except aiosqlite.Error:
        work_refs = set()
    return context_message(
        CTX_RUNTIME, agent_delegation_mgr.work_context(actor, work_refs=work_refs, recalled_card_ids=card_ids),
    )


def _memory_debug_item(mem: dict, max_content: int | None = None) -> dict:
    if not isinstance(mem, dict):
        return {}

    def _number(value, default=0.0):
        try:
            return round(float(value), 4)
        except (TypeError, ValueError):
            return default

    return {
        "content": str(mem.get("content") or "") if max_content is None else str(mem.get("content") or "")[:max_content],
        "type": str(mem.get("type") or mem.get("scope") or mem.get("memory_kind") or ""),
        "score": _number(mem.get("score")),
        "vec_sim": _number(mem.get("vec_sim")),
        "kw_score": _number(mem.get("kw_score")),
        "importance": _number(mem.get("importance"), 0.5),
    }


def _clean_recall_snippet(text: str, max_len: int = 80) -> str:
    text = META_TAG_PATTERN.sub("", str(text or ""))
    text = re.sub(r"\[\[image:[^\]]+\]\]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _build_recall_query(
    topic: str,
    keywords: list,
    query_text: str = "",
    recent_messages: list[dict] = None,
    status: str = "",
) -> str:
    """Build the vector-recall query from the local route or user message."""
    if isinstance(keywords, str):
        keywords = [k.strip() for k in re.split(r"[,，、\s]+", keywords) if k.strip()]
    keyword_text = " ".join(str(k).strip() for k in (keywords or []) if str(k).strip())

    base = clean_timeline_query_text(str(topic or "")).strip()
    cleaned_query_text = clean_timeline_query_text(str(query_text or "")).strip()
    base_from_keywords = False
    if not base and keyword_text:
        base = f"当前话题：{keyword_text}"
        base_from_keywords = True
    if not base:
        return cleaned_query_text

    if base_from_keywords:
        return base.strip()
    if keyword_text and keyword_text in base:
        return base.strip()
    return f"{base} {keyword_text}".strip()


@timed("memory_context")
async def build_memory_blocks(
    query_text: str,
    recent_messages: list[dict] = None,
    *,
    use_main_memories: bool = True,
    worldbook_persona: str | None = None,
    chatroom_recall_fn=None,
    chatroom_surfacing_fn=None,
    chatroom_source_fn=None,
    skip_digest: bool = False,
    digest_result: dict = None,
    always_include_recalled: bool = False,
    include_source_details: bool = True,
    max_recalled_memories: int = 8,
    recall_trace=None,
    audience: tuple[str, str] | None = None,
) -> dict:
    """
    执行 instant_digest + 记忆召回，返回注入用的文本块和调试信息。

    参数:
      query_text: 最后一条用户消息文本
      recent_messages: 最近 3 条对话（用于本地前置路由）
      use_main_memories: 是否使用 Aion 主记忆库
      chatroom_recall_fn: 可选的聊天室记忆召回函数 async (query, keywords) -> list
      chatroom_surfacing_fn: 可选的聊天室背景浮现函数 async (topic, keywords) -> (list, set)
      chatroom_source_fn: 可选的聊天室原文追溯函数 async (memories, keywords) -> str
      skip_digest: 跳过 instant_digest（快速模式）
      digest_result: 外部传入的 digest 结果（复用同一次调用）
      always_include_recalled: 已弃用的兼容参数；摘要记忆现在每轮都会按相关度注入

    返回 dict:
      runtime_block: str — 当前时间 + 健康摘要（运行时状态）
      background_block: str — 背景记忆（记忆资料，可能为空）
      time_block: str — 运行时状态 + 背景记忆的合并文本（兼容旧调用方）
      memory_block: str — 相关记忆 + 记忆证据文本（可能为空）
      digest_result: dict — instant_digest 的结果
    """
    runtime_block = format_current_time_text(datetime.now())
    # 健康数据摘要
    health_text = await build_health_summary()
    if health_text:
        runtime_block += health_text
    background_block = ""
    memory_block = ""

    if skip_digest:
        return {
            "runtime_block": runtime_block,
            "background_block": background_block,
            "time_block": runtime_block,
            "memory_block": "",
            "digest_result": {},
        }

    # 如果没有外部传入 digest_result，自己生成一次本地前置路由
    if digest_result is None and recent_messages:
        digest_result = await instant_digest(recent_messages)
    elif digest_result is None:
        digest_result = {"is_search_needed": False, "keywords": [], "topic": ""}

    recall_keywords = digest_result.get("keywords", [])
    topic = digest_result.get("topic", "")
    status = digest_result.get("status", "")
    is_search_needed = digest_result.get("is_search_needed", False)

    recall_query = _build_recall_query(
        topic,
        recall_keywords,
        query_text=query_text,
        recent_messages=recent_messages,
        status=status,
    )

    # 并行执行：背景浮现 + 向量召回 + 聊天室记忆
    # 当有明确的当前查询（recall_query）时，[背景记忆]只负责未决事项+近3天兜底（surfacing_topic=""），
    # 不再在 Stage 2 抢占当前话题 Top 3，把当前话题最相关的记忆留给 [相关记忆]。
    surfacing_topic = "" if recall_query else topic
    surfaced = []
    surfaced_ids = set()
    main_matched = []
    main_candidates = []
    chatroom_mems = []

    tasks = []
    task_labels = []  # 跟踪每个 task 对应的功能

    # 只允许单库的正常回复携带观测；不为混合上下文登记卡片。
    if recall_trace is not None and (
        (use_main_memories and (chatroom_recall_fn or recall_trace.store != "main"))
        or (not use_main_memories and recall_trace.store != "chatroom")
    ):
        recall_trace = None
    if use_main_memories:
        tasks.append(build_surfacing_memories(surfacing_topic, recall_keywords, worldbook_persona=worldbook_persona))
        task_labels.append("main_surfacing")
        if recall_query:
            tasks.append(recall_memories(
                recall_query, query_keywords=recall_keywords, top_k=10, worldbook_persona=worldbook_persona,
                **({"recall_trace": recall_trace} if recall_trace is not None else {}),
            ))
        else:
            async def _empty_recall():
                return ([], [])
            tasks.append(_empty_recall())
        task_labels.append("main_recall")
    elif chatroom_surfacing_fn:
        tasks.append(chatroom_surfacing_fn(surfacing_topic, recall_keywords))
        task_labels.append("chatroom_surfacing")

    if chatroom_recall_fn and recall_query:
        tasks.append(chatroom_recall_fn(recall_query, recall_keywords))
        task_labels.append("chatroom_recall")

    results = await asyncio.gather(*tasks, return_exceptions=True)

    for i, label in enumerate(task_labels):
        if isinstance(results[i], Exception):
            continue
        if label == "main_surfacing":
            surfaced, surfaced_ids = results[i]
        elif label == "chatroom_surfacing":
            surfaced, surfaced_ids = results[i]
        elif label == "main_recall":
            main_matched, main_candidates = results[i]
        elif label == "chatroom_recall":
            chatroom_mems = results[i]

    if audience is not None:
        # 群聊里召回的记忆带给在场的人听：每条都要能带进这个房间（memory_audience）。
        import memory_audience
        reader, room_id = audience
        async with get_db() as db:
            surfaced = await memory_audience.admit(reader, surfaced, room_id, db=db)
            main_matched = await memory_audience.admit(reader, main_matched, room_id, db=db)
            main_candidates = await memory_audience.admit(reader, main_candidates, room_id, db=db)
            chatroom_mems = await memory_audience.admit(reader, chatroom_mems, room_id, db=db)

    # 背景记忆（未决事项置顶，普通记忆按发生时间从早到晚正序排列）
    if surfaced:
        unresolved_mems = sorted(
            (m for m in surfaced if m.get("unresolved")),
            key=lambda m: (
                float(m.get("source_start_ts") or m.get("created_at") or 0.0),
                float(m.get("source_end_ts") or 0.0),
            ),
        )
        normal_mems = sorted(
            (m for m in surfaced if not m.get("unresolved")),
            key=lambda m: (
                float(m.get("source_start_ts") or m.get("created_at") or 0.0),
                float(m.get("source_end_ts") or 0.0),
            ),
        )
        unresolved_lines = [
            f"📌 {format_recalled_memories_for_prompt([m])[2:]}（还没做/还没去）"
            for m in unresolved_mems
        ]
        normal_lines = [
            format_recalled_memories_for_prompt([m])
            for m in normal_mems
        ]
        mem_text = "\n".join(unresolved_lines + normal_lines)
        background_block = (
            "[背景记忆]\n以下是你记得的近期事件和需要关注的事项，"
            f"在对话中如果有关联可以自然提起：\n{mem_text}"
        )

    # RAG 摘要召回；与背景记忆做 ID + 3-gram 内容去重，避免同源/双胞胎记忆重复注入
    recalled = []
    backup_recalled = []
    if recall_query:
        # 主记忆库（不再用未过显著度过滤的 main_candidates 回填，避免低相关噪声重新混入）
        if main_matched:
            recalled = select_recalled_memories(
                main_matched,
                None,
                surfaced=surfaced,
                surfaced_ids=surfaced_ids,
                recall_trace=recall_trace,
            )
            recalled_ids = {m.get("id") for m in recalled if m.get("id")}
            valid_main = [
                m for m in main_matched
                if ("score" not in m) or float(m.get("score") or 0.0) >= 0.45
            ]
            backup_recalled = dedupe_memories(
                valid_main,
                existing=list(surfaced) + list(recalled),
                exclude_ids=surfaced_ids | recalled_ids,
            )[:4]
        # 聊天室记忆合并（同样过滤 surfaced_ids 与高度重合的双胞胎记忆）
        if chatroom_mems:
            valid_chatroom = [
                m for m in chatroom_mems
                if ("score" not in m) or float(m.get("score") or 0.0) >= 0.50
            ]
            if recall_trace is not None:
                recall_trace.mark((m for m in chatroom_mems if "score" in m and float(m.get("score") or 0.0) < 0.50), "low_score")
            combined = dedupe_memories(
                recalled + valid_chatroom,
                existing=surfaced,
                exclude_ids=surfaced_ids,
                recall_trace=recall_trace,
            )
            recalled = combined[:max_recalled_memories]
            backup_recalled = combined[max_recalled_memories:max_recalled_memories + 4]

    backup_memory_lines = [
        format_recalled_memories_for_prompt([m])
        for m in backup_recalled
        if m
    ]

    recalled_memory_entries = [
        format_recalled_memories_for_prompt([m])
        for m in recalled
        if m
    ]
    if recall_trace is not None and recall_query:
        recall_trace.bind_prompt(recalled, recalled_memory_entries, backup_recalled, backup_memory_lines)
    recalled_memory_header = "[相关记忆]\n你脑海中与当前话题相关的记忆：" if recalled_memory_entries else ""
    recalled_memory_source_block = ""
    if recalled:
        mem_lines = "\n".join(recalled_memory_entries)
        memory_block = f"{recalled_memory_header}\n{mem_lines}"
        if include_source_details and (
            is_search_needed or digest_result.get("require_detail")
        ):
            # 原文只挂最相关的那一条：用户问的是一件事，挂全部召回记忆的原文
            # 会把无关长回复一起塞进 prompt（实测多花 12000+ tokens）。
            # 注意要取「第一条有来源的」，而不是固定取 recalled[0]——最相关的
            # 那条可能是没有来源的旧记忆，取它会把原文整段丢掉。
            top_source = next(
                (r for r in recalled if r.get("source_start_ts")), None,
            )
            detail_text = ""
            if top_source:
                if use_main_memories:
                    detail_text = await fetch_source_details([top_source], recall_keywords)
                elif chatroom_source_fn:
                    detail_text = await chatroom_source_fn([top_source], recall_keywords)
            if detail_text:
                recalled_memory_source_block = f"[记忆来源原文]\n以下是这条相关记忆挂载的来源原文；旧记忆没有精确来源时才会按时间范围回退筛选原文，标为「时间范围推测」的段落可能包含无关内容：\n{detail_text}"
                memory_block += f"\n\n{recalled_memory_source_block}"

    debug_candidates = []
    seen_debug = set()
    for mem in list(main_candidates or []) + list(chatroom_mems or []):
        key = mem.get("id") or str(mem.get("content", ""))[:100]
        if key in seen_debug:
            continue
        seen_debug.add(key)
        debug_candidates.append(mem)
    debug_candidates.sort(key=lambda m: float(m.get("score") or 0.0), reverse=True)

    debug_digest = dict(digest_result or {})
    debug_digest.update({
        "recall_query": recall_query,
        "recalled_memories": [_memory_debug_item(m) for m in recalled],
        "debug_top6": [_memory_debug_item(m) for m in debug_candidates[:6]],
    })

    return {
        # 运行时状态（当前时间、健康摘要）与记忆资料分开，方便上层分通道注入
        "runtime_block": runtime_block,
        "background_block": background_block,
        # 兼容旧调用方：运行时状态 + 背景记忆的合并文本
        "time_block": f"{runtime_block}\n\n{background_block}" if background_block else runtime_block,
        "memory_block": memory_block,
        "surfaced_memories": surfaced,
        "recalled_memories": recalled,
        "backup_memory_lines": backup_memory_lines,
        "recalled_memory_entries": recalled_memory_entries,
        "recalled_memory_header": recalled_memory_header,
        "recalled_memory_source_block": recalled_memory_source_block,
        "digest_result": debug_digest,
    }


def split_memory_blocks(result: dict) -> tuple[str, str, str]:
    """把记忆构建结果拆成（运行时状态，背景记忆，相关记忆）三段。

    新结构直接返回 runtime_block / background_block；旧的（以及测试替身里的）
    只有合并的 time_block 时，按 [背景记忆] 标记切分，保证行为一致。
    """
    result = result or {}
    runtime = result.get("runtime_block") or ""
    background = result.get("background_block") or ""
    related = result.get("memory_block") or ""
    if runtime or background:
        return runtime, background, related
    combined = str(result.get("time_block") or "")
    marker = "[背景记忆]"
    index = combined.find(marker)
    if index < 0:
        return combined.strip(), "", related
    return combined[:index].strip(), combined[index:].strip(), related


# ══════════════════════════════════════════════════
#  统一时间线：合并私聊 + 群聊消息
# ══════════════════════════════════════════════════

# 系统消息过滤关键词（只保留包含这些关键词的系统消息）
SYSTEM_MSG_CONTEXT_KEYWORDS = ('搜索了', '点歌', '点了一首', '推荐了', '查看了动态', '视频通话', '环境语音', '刚刚完成了约会', '本条为微信消息')

# 聊天室图片标记 [[image:/uploads/xxx.jpg]] / [[image:/cr-uploads/xxx.jpg]]
# 这些标记会泄漏文件路径到 LLM 上下文，污染 instant_digest 关键词，
# 也会触发 Gemini CLI 的 agent 模式扫描文件，必须替换为干净占位符。
_CHATROOM_IMG_TAG_RE = re.compile(r'\[\[image:[^\]]+\]\]')
_TIMELINE_TRANSFER_PATTERN = re.compile(
    r'\[转账(?:给([^：:]+?))?[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]'
)
TIMELINE_IMAGE_CONTEXT_USER_TURNS = 2
_TIMELINE_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


def _parse_timeline_attachments(raw) -> list:
    """把数据库 JSON 或现成列表统一为附件列表。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else []
        except Exception:
            return []
    return list(raw) if isinstance(raw, list) else []


def _is_timeline_image_attachment(attachment) -> bool:
    """判断附件是否为可在后续用户轮次继续提供给模型的图片。"""
    if isinstance(attachment, str):
        url = attachment.strip()
        type_hint = ""
    elif isinstance(attachment, dict):
        url = str(attachment.get("url") or "").strip()
        type_hint = str(
            attachment.get("type") or attachment.get("mime_type") or ""
        ).lower().strip()
    else:
        return False

    if not url:
        return False
    clean_url = url.split("?", 1)[0].split("#", 1)[0].lower()
    if type_hint == "image/svg+xml" or clean_url.endswith(".svg"):
        return False
    if type_hint == "image" or type_hint.startswith("image/"):
        return True

    return any(clean_url.endswith(ext) for ext in _TIMELINE_IMAGE_EXTENSIONS)


def _sanitize_timeline_content(content: str) -> str:
    """清理合并时间线中的图片路径标记，完全移除（不保留占位符）。"""
    if not content:
        return content
    cleaned = _CHATROOM_IMG_TAG_RE.sub('', content)
    # 清理留下的多余空白和空行
    cleaned = re.sub(r'[ \t]+\n', '\n', cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    return cleaned.strip()


def _is_model_visible_timeline_message(message: dict) -> bool:
    """Return whether render_merged_timeline can retain this transcript row."""
    if message.get("sender") != "system":
        return True
    attachments = _parse_timeline_attachments(message.get("attachments", []))
    if any(isinstance(a, dict) and a.get('type') in ('rps_pending_context', 'rps_synced_context') for a in attachments):
        return False
    if any(isinstance(a, dict) and a.get('type') in ('svakom_command_notice', 'ankni_command_notice') for a in attachments):
        return False
    if any(isinstance(a, dict) and a.get('type') == 'future_letter_sealed' for a in attachments):
        return False
    if trip_card(attachments) is not None:
        return True
    explicitly_model_visible = any(
        isinstance(attachment, dict)
        and attachment.get("type") == "system_model_context"
        for attachment in attachments
    )
    if explicitly_model_visible:
        return True
    content = _sanitize_timeline_content(message.get("content", ""))
    return any(keyword in content for keyword in SYSTEM_MSG_CONTEXT_KEYWORDS)


def _pat_history_command(message: dict) -> tuple[str, str] | None:
    return pat_history_command(message, _parse_timeline_attachments(message.get("attachments", [])))


def _inline_pat_order(message: dict) -> dict | None:
    attachments = _parse_timeline_attachments(message.get("attachments", []))
    if not any(
        isinstance(attachment, dict) and attachment.get("type") == "pat"
        for attachment in attachments
    ):
        return None
    for attachment in attachments:
        if not isinstance(attachment, dict) or attachment.get("type") != "system_notice_order":
            continue
        after_msg_id = str(attachment.get("after_msg_id") or "")
        try:
            offset = max(0, int(attachment["inline_offset"]))
        except (KeyError, TypeError, ValueError):
            continue
        if after_msg_id:
            return {
                "source_id": after_msg_id,
                "offset": offset,
                "before": str(attachment.get("inline_before") or ""),
                "after": str(attachment.get("inline_after") or ""),
            }
    return None


def _resolve_inline_pat_offset(content: str, order: dict) -> int:
    fallback = max(0, min(len(content), int(order.get("offset") or 0)))
    candidates = []
    for anchor, place_after in ((order.get("before"), True), (order.get("after"), False)):
        if not anchor:
            continue
        start = 0
        while True:
            index = content.find(anchor, start)
            if index < 0:
                break
            candidates.append(index + len(anchor) if place_after else index)
            start = index + 1
    return min(candidates, key=lambda value: abs(value - fallback)) if candidates else fallback


def _merge_inline_pat_notices(messages: list[dict]) -> list[dict]:
    """Fold an inline PAT event into its source reply for model-visible chronology."""
    source_ids = {str(message.get("id") or "") for message in messages}
    notices_by_source: dict[str, list[tuple[dict, dict]]] = {}
    inline_notice_ids = set()
    for message in messages:
        order = _inline_pat_order(message)
        if not order or order["source_id"] not in source_ids:
            continue
        notices_by_source.setdefault(order["source_id"], []).append((message, order))
        inline_notice_ids.add(str(message.get("id") or ""))

    if not notices_by_source:
        return messages

    result = []
    for message in messages:
        message_id = str(message.get("id") or "")
        if message_id in inline_notice_ids:
            continue
        notices = notices_by_source.get(message_id)
        if not notices:
            result.append(message)
            continue
        content = str(message.get("content") or "")
        positioned = sorted(
            (
                _resolve_inline_pat_offset(content, order),
                (_pat_history_command(notice) or ("", f"（{notice.get('content') or ''}）"))[1],
            )
            for notice, order in notices
        )
        chunks = []
        cursor = 0
        for offset, notice_content in positioned:
            offset = max(cursor, min(len(content), offset))
            chunks.append(content[cursor:offset])
            chunks.append(notice_content)
            cursor = offset
        chunks.append(content[cursor:])
        result.append({**message, "content": "".join(chunks).strip()})
    return result


def _merged_timeline_sources(
    who: str,
    *,
    conv_id: str = None,
    room_id: str = None,
    connor_room_id: str = None,
    include_group: bool = True,
    include_private: bool = True,
    since_ts: float = None,
    until_ts: float = None,
    destination: str | None = None,
    max_seq: int | None = None,
) -> list[tuple[str, str, str, list[str], list]]:
    """Return the visible timeline sources and their bound filter parameters.

    destination 是要把跨窗历史带进去的群聊：别的房间的消息只在目的房现有成员当时都在场时才带。
    connor_room_id（旧名）限定单聊来源只读这一个单聊房。
    """
    # 私聊来源：原主槽读主私聊；其余居民（原第二槽与新居民同一条规则）读自己在场的单聊房，
    # 成员区间决定能看到哪些消息，别人的单聊读不到。
    residents.DIRECTORY.require(who)
    sources = []

    if include_private:
        if who == "aion":
            conditions = ["role IN ('user','assistant','system')"]
            params = []
            if conv_id:
                conditions.append("conv_id=?")
                params.append(conv_id)
            if since_ts is not None:
                conditions.append("created_at >= ?")
                params.append(since_ts)
            if until_ts is not None:
                conditions.append("created_at <= ?")
                params.append(until_ts)
            sources.append((
                "private", "role", "FROM messages", conditions, params,
            ))
        else:
            conditions = [scenes.history_filter(who, scenes.DIRECT)]
            params = []
            if connor_room_id:
                conditions.append("m.room_id=?")
                params.append(connor_room_id)
            if since_ts is not None:
                conditions.append("m.created_at >= ?")
                params.append(since_ts)
            if until_ts is not None:
                conditions.append("m.created_at <= ?")
                params.append(until_ts)
            sources.append((
                "private", "m.sender", "FROM chatroom_messages m "
                "JOIN chatroom_rooms r ON r.id = m.room_id", conditions, params,
            ))

    if include_group:
        conditions = [scenes.history_filter(who, scenes.GROUP)]
        params = []
        if destination:
            conditions.append(scenes.destination_filter(who))
            params.extend((destination, destination))
        if room_id:
            conditions.append("m.room_id=?")
            params.append(room_id)
        if since_ts is not None:
            conditions.append("m.created_at >= ?")
            params.append(since_ts)
        if until_ts is not None:
            conditions.append("m.created_at <= ?")
            params.append(until_ts)
        if max_seq is not None:
            conditions.append("m.seq <= ?")
            params.append(int(max_seq))
        sources.append((
            "group", "m.sender", "FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id", conditions, params,
        ))
    return sources


async def _load_model_visible_merged_timeline(
    who: str,
    *,
    conv_id: str = None,
    room_id: str = None,
    connor_room_id: str = None,
    include_group: bool = True,
    include_private: bool = True,
    include_peer_dm: bool = False,
    exclude_peer_id: str | None = None,
    since_ts: float = None,
    until_ts: float = None,
    limit: int = None,
    destination: str | None = None,
    max_seq: int | None = None,
) -> list[dict]:
    """Read newest pages until each source has enough model-visible messages.

    No limit means a full scan, used by the explicit transcript count API.
    Visibility is evaluated before limiting, including meaningful system events.
    """
    if include_peer_dm and who not in residents.LEGACY_IDS:
        # 开门对话只在原两人之间，不向新居民开放。
        raise residents.IdentityError()
    results = []
    page_size = min(256, max(64, limit or 256))
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Keep both sources and all pages on the same SQLite read snapshot.
        await db.execute("BEGIN")
        for source, sender, from_sql, conditions, params in _merged_timeline_sources(
            who, conv_id=conv_id, room_id=room_id, connor_room_id=connor_room_id,
            include_group=include_group, include_private=include_private,
            since_ts=since_ts, until_ts=until_ts, destination=destination, max_seq=max_seq,
        ):
            prefix = "" if from_sql == "FROM messages" else "m."
            seq_select = ", m.seq" if prefix == "m." else ""
            collected = []
            cursor = None
            while limit is None or len(collected) < limit:
                filters, values = list(conditions), list(params)
                if cursor is not None:
                    filters.append(f"({prefix}created_at < ? OR "
                                   f"({prefix}created_at = ? AND {prefix}rowid < ?))")
                    values.extend((cursor[0], cursor[0], cursor[1]))
                cur = await db.execute(
                    f"SELECT {prefix}rowid AS _timeline_rowid, {prefix}id, "
                    f"{sender} AS sender, {prefix}content, {prefix}created_at, {prefix}attachments{seq_select} "
                    f"{from_sql} WHERE {' AND '.join(filters)} "
                    f"ORDER BY {prefix}created_at DESC, {prefix}rowid DESC"
                    + (" LIMIT ?" if limit is not None else ""),
                    [*values, page_size] if limit is not None else values,
                )
                rows = await cur.fetchall()
                for row in rows:
                    message = {**dict(row), "source": source}
                    if _is_model_visible_timeline_message(message):
                        collected.append(message)
                if limit is None or len(rows) < page_size:
                    break
                cursor = (rows[-1]["created_at"], rows[-1]["_timeline_rowid"])
            results.extend(collected[:limit] if limit is not None else collected)
        if include_peer_dm:
            from peer_dm import open_timeline_rows

            results.extend(await open_timeline_rows(db, since_ts, until_ts, limit, exclude_peer_id))
    # Explicit tie order makes equal timestamps stable across page boundaries.
    results.sort(key=lambda m: (m["created_at"], m["source"] == "group", m["_timeline_rowid"]))
    for message in results:
        message.pop("_timeline_rowid")
    return results


@timed("timeline")
async def fetch_merged_timeline(
    who: str,
    limit: int,
    *,
    conv_id: str = None,
    room_id: str = None,
    connor_room_id: str = None,
    include_group: bool = True,
    include_private: bool = True,
    include_peer_dm: bool = False,
    exclude_peer_id: str | None = None,
    since_ts: float = None,
    until_ts: float = None,
    destination: str | None = None,
    max_seq: int | None = None,
) -> list[dict]:
    """
    从私聊和群聊同时获取最近的模型可见消息，按时间升序返回。

    System-message eligibility is applied before the global latest-N limit,
    and since/until bounds describe one stable learning-day snapshot.
    """
    normalized_limit = max(0, int(limit))
    if normalized_limit == 0:
        return []
    results = await _load_model_visible_merged_timeline(
        who,
        conv_id=conv_id,
        room_id=room_id,
        connor_room_id=connor_room_id,
        include_group=include_group,
        include_private=include_private,
        include_peer_dm=include_peer_dm,
        exclude_peer_id=exclude_peer_id,
        since_ts=since_ts,
        until_ts=until_ts,
        limit=normalized_limit,
        destination=destination,
        max_seq=max_seq,
    )
    results = (
        results[-normalized_limit:]
        if len(results) > normalized_limit
        else results
    )
    cards = [(message, trip_card(_parse_timeline_attachments(message.get("attachments", []))))
             for message in results if message.get("sender") == "system"]
    trip_ids = {card["trip_id"] for _, card in cards if card and card.get("trip_id")}
    products = await load_trip_products(trip_ids)
    for message, card in cards:
        if card is not None:
            message["taobao_products"] = products.get(card.get("trip_id"))

    letter_cards = [
        (message, future_letter_card(_parse_timeline_attachments(message.get("attachments", []))))
        for message in results
        if message.get("sender") == "system"
    ]
    clean_who = str(who or "").strip().lower()
    recipient_letter_ids = {
        str(card.get("letter_id") or "").strip()
        for _, card in letter_cards
        if card
        and card.get("letter_id")
        and str(card.get("recipient_id") or "").strip().lower() in (clean_who, "all")
    }
    if recipient_letter_ids:
        opened_letters = await asyncio.to_thread(
            load_opened_future_letters_for_recipient,
            recipient_letter_ids,
            clean_who,
        )
        for message, card in letter_cards:
            if card is not None and card.get("letter_id"):
                loaded = opened_letters.get(str(card["letter_id"]))
                if loaded is not None:
                    message["future_letter_data"] = loaded
    return results


async def count_merged_timeline(
    who: str,
    *,
    conv_id: str = None,
    room_id: str = None,
    connor_room_id: str = None,
    include_group: bool = True,
    include_private: bool = True,
    since_ts: float = None,
    until_ts: float = None,
) -> int:
    """Count the same bounded, model-visible rows fetch_merged_timeline uses."""
    return len(
        await _load_model_visible_merged_timeline(
            who,
            conv_id=conv_id,
            room_id=room_id,
            connor_room_id=connor_room_id,
            include_group=include_group,
            include_private=include_private,
            since_ts=since_ts,
            until_ts=until_ts,
        )
    )


TRANSCRIPT_NOTE_TEXT = (
    "[历史记录说明]\n"
    "下面这些是过往对话记录，每条都标注了说话人。这是给你理解的上下文，不是你的回复格式；"
    "你回复时只用自己的口吻直接说话，不要输出说话人标签，也不要替其他人续写。"
    "记录里也包含你自己之前说过的内容——标注成你名字的那些就是你自己的话，不要当成用户说的。"
)


def render_transcript_note() -> dict | None:
    """时间线读法说明——紧贴对话记录之前的一条说明。

    它描述的是「下面这些消息该怎么读」，属于对话记录的一部分而不是全局规则，
    所以放进对话通道（CTX_TRANSCRIPT），渲染时紧挨着历史消息出现。
    放在指令区会隔着状态与资料两整块内容，模型很难把说明和它描述的记录对上。
    """
    return context_message(CTX_TRANSCRIPT, TRANSCRIPT_NOTE_TEXT)


def render_merged_timeline(
    merged: list[dict],
    who: str,
    *,
    include_image_attachments: bool = True,
    include_note: bool = True,
    anonymous_session: dict | None = None,
) -> list[dict]:
    """
    将合并时间线转换为 AI 上下文 history 格式。

    - who: "aion" — Aion 视角；"connor" — Connor 视角。
    - 历史消息统一渲染为 user 角色里的“历史消息 - 说话人：内容”，不再把历史里的
      Aion/Connor 渲染成 assistant。这样可以避免模型把群聊记录误当成需要续写的多人剧本。
    - 当存在混合来源时，仅在场景切换的那条消息内容前加一行内联标记。
    - 每条消息末尾仍带 <meta>发送时间：年月日 时分秒 [群聊/私聊]</meta>，模型仍能识别每条消息的时间和来源。
    - 系统消息按关键词过滤
    - include_note: 是否在开头附带时间线读法说明（指令通道）。调用方若已有自己的
      指令区，可传 False 并自行加入 render_transcript_note()。

    返回 [{"role": ..., "content": ..., "attachments": ...}]
    """
    residents.DIRECTORY.require(who)
    merged = [
        message
        for message in merged
        if _is_model_visible_timeline_message(message)
    ]
    merged = _merge_inline_pat_notices(merged)
    if not merged:
        return []

    user_name, ai_name, connor_name = _timeline_display_names()
    sources = set(m["source"] for m in merged)
    has_mixed = len(sources) > 1

    history: list[dict] = []
    if include_note:
        note = render_transcript_note()
        if note is not None:
            history.append(note)
    current_source = None
    pending_scene_marker = ""   # 待并入下一条消息内容的场景切换提示
    anon_active = isinstance(anonymous_session, dict) and bool(anonymous_session.get("active"))
    anon_started_seq = int(anonymous_session.get("started_seq") or 0) if anon_active else 0
    anon_aliases = dict(anonymous_session.get("aliases") or {}) if anon_active else {}
    entered_anon = False

    # 图片按用户发言计轮：发图当轮 + 后续一次用户发言，共两轮。
    # AI 与系统消息不会消耗图片上下文轮数。
    user_message_indices = [
        idx for idx, message in enumerate(merged)
        if message.get("sender") == "user"
    ]
    last_user_idx = user_message_indices[-1] if user_message_indices else None
    retained_image_user_indices = set(
        user_message_indices[-TIMELINE_IMAGE_CONTEXT_USER_TURNS:]
    )

    for idx, msg in enumerate(merged):
        source = msg["source"]
        sender = msg["sender"]
        content = _sanitize_timeline_content(msg.get("content", ""))
        message_attachments = _parse_timeline_attachments(
            msg.get("attachments", [])
        )
        # 统一在时间线正文内注入用户语音/视频转写，保证当轮与后续历史轮的指纹完全一致。
        if sender == "user":
            for attachment in message_attachments:
                if not isinstance(attachment, dict):
                    continue
                att_type = attachment.get("type")
                if att_type == "voice":
                    prefix = "[语音消息]"
                elif att_type == "video_clip":
                    prefix = "[视频通话]"
                else:
                    continue
                transcript = str(attachment.get("transcript") or "").strip()
                label = f"{prefix} {transcript}"
                if transcript and transcript != content.strip() and label not in content:
                    content = (content + "\n" + label).strip()
        rps_context = [a['content'] for a in message_attachments
                       if isinstance(a, dict) and a.get('type') == 'rps_context' and a.get('content')]
        if rps_context:
            content = (content + '\n[随本条消息同步的猜拳信息]\n' + '\n'.join(rps_context)).strip()
        doc_refs = [
            format_timeline_document_ref(a)
            for a in message_attachments
            if is_document_attachment(a)
        ]
        if doc_refs:
            content = (content + '\n' + '\n'.join(doc_refs)).strip()
        from expressive_voice import transcript_for_context
        voice_transcript = transcript_for_context(message_attachments)
        if voice_transcript:
            content = (content + '\n' + voice_transcript).strip()
        pat_command = _pat_history_command(msg) if sender == "system" else None
        if pat_command:
            sender, content = pat_command
        card = trip_card(message_attachments) if sender == "system" else None
        if card is not None:
            content = render_trip_context(
                card, msg.get("taobao_products"), {"aion": ai_name, "connor": connor_name},
            )
        else:
            letter_card = future_letter_card(message_attachments) if sender == "system" else None
            if letter_card is not None:
                content = render_future_letter_context(
                    letter_card,
                    msg.get("future_letter_data"),
                    (user_name, ai_name, connor_name),
                )

        # ── 场景切换标记：不再插入 fake 应答对，仅记录下来在下一条消息前内联输出 ──
        if has_mixed and source != current_source:
            if current_source is not None:
                # 第二次及以后的切换才需要明示，第一次直接由首条消息的 [群聊/私聊] meta 表明即可
                label = {"group": "群聊", "peer_dm": "两人开门对话"}.get(source, "私聊")
                pending_scene_marker = f"（以下切换到{label}场景）\n"
            current_source = source

        # ── 说话人映射：所有历史记录都作为 user 侧 transcript 提供，避免多 assistant 污染输出格式 ──
        msg_seq = msg.get("seq")
        in_anon = anon_active and (
            (msg_seq is not None and int(msg_seq) >= anon_started_seq)
            or (msg_seq is None and anon_started_seq == 0)
        )
        if in_anon and not entered_anon:
            entered_anon = True
            if history and any("_timeline_sender" in item for item in history):
                pending_scene_marker += "（以下进入匿名讨论模式，所有参与者均改用匿名代号，彼此身份隐藏）\n"

        if in_anon and sender != "system":
            alias = str(anon_aliases.get(sender) or "匿名成员")
            speaker = f"{alias}（你自己）" if residents.is_self(sender, who) else alias
            # 匿名区间内包括用户在内的所有人统一使用完全一致的匿名标签，绝不用“当前用户消息”暴露知。
            content = f"匿名发言 - {speaker}：{content}"
            role = "user"
        else:
            if sender == "system":
                speaker = "系统事件"
            elif sender == "user":
                speaker = user_name
            elif sender in ("assistant", "aion"):
                speaker = ai_name
            elif sender == "connor":
                speaker = connor_name
            else:
                # 其他居民按目录显示名署名，不把稳定 ID 交给模型当名字。
                try:
                    speaker = residents.DIRECTORY.history(sender).name
                except residents.IdentityError:
                    speaker = sender or "未知说话人"

            if source != "peer_dm" and sender in ("user", "assistant", "aion", "connor"):
                def _describe_transfer(match: re.Match) -> str:
                    target, amount = match.groups()
                    # 负数是钱包扣除标记，不描述为向对方转账。
                    if float(amount) <= 0:
                        return match.group(0)
                    recipient = user_name
                    if target:
                        if source == "private" and who == residents.PRIMARY:
                            return match.group(0)  # 旧主私聊不解析具名转账。
                        labels = dict(zip(("user", *residents.LEGACY_IDS), (user_name, ai_name, connor_name)))
                        # 钱包只开给原有两个槽位：还原旧转账记录时按钱包持有者解析，不代表房内成员。
                        wallets = ("user", *residents.LEGACY_IDS) if source == "group" else ("user", residents.COMPANION)
                        try:
                            key = scenes.transfer_recipient(target, labels, wallets, sender=sender)
                        except residents.IdentityError:
                            return match.group(0)
                        recipient = labels[key]
                    elif sender == "user":
                        # 旧群聊无名转账曾入伴侣钱包；仅还原存量记录，不用于新转账。
                        recipient = ai_name if source == "private" and who == "aion" else connor_name
                    return f"[「{speaker}」给「{recipient}」转账 {amount}元]"

                content = _TIMELINE_TRANSFER_PATTERN.sub(_describe_transfer, content)

            label = "当前用户消息" if idx == last_user_idx and sender == "user" else "历史消息"
            content = f"{label} - {speaker}：{content}"
            role = "user"

        # ── 清洗旧 meta 标签 + 添加精确时间戳 ──
        if has_mixed or source == "peer_dm":
            label = {"group": "群聊", "peer_dm": "两人开门对话（知未参与）"}.get(source, "私聊")
            content = append_message_meta(content, msg.get("created_at"), label)
        else:
            content = append_message_meta(content, msg.get("created_at"))

        # 把待写入的场景切换提示并入本条 content 开头
        if pending_scene_marker:
            content = pending_scene_marker + content
            pending_scene_marker = ""

        # API roles are all user here; retain the real speaker for attachment lifetime.
        entry = {"role": role, "content": content, "_timeline_sender": msg["sender"]}

        # ── 附件：普通对话保留最近两轮用户图片；后台唤醒可完全关闭历史图片；文档附件走独立资料块与按需工具 ──
        non_doc_attachments = [
            attachment
            for attachment in message_attachments
            if not is_document_attachment(attachment)
        ]
        attachments = []
        if idx == last_user_idx:
            attachments = (
                non_doc_attachments
                if include_image_attachments
                else [
                    attachment
                    for attachment in non_doc_attachments
                    if not _is_timeline_image_attachment(attachment)
                ]
            )
        elif (
            include_image_attachments
            and idx in retained_image_user_indices
            and sender == "user"
        ):
            attachments = [
                attachment
                for attachment in non_doc_attachments
                if _is_timeline_image_attachment(attachment)
            ]
        if attachments:
            entry["attachments"] = attachments

        history.append(entry)

    return history
