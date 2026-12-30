"""文字协议指令执行日志辅助模块。

集中提取与记录主私聊、聊天室 AI 回复中的方括号文字指令，严格区分：
- raw_command：模型原始输出片段
- parsed_action / arguments：后端解析出的操作与参数
- result / status / error：实际执行结果、状态与耗时
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from active_memory_search import extract_memory_search_requests
from camera import CAM_CHECK_CMD
from context_builder import BAND_VIBRATE_CMD_PATTERN, POI_SEARCH_PATTERN, WISH_CMD_PATTERN
from location import WEATHER_CMD_PATTERN
from luckin import LUCKIN_CMD_PATTERN
from routes.music import MUSIC_CMD_PATTERN
from schedule import ALARM_CMD, MONITOR_CMD, REMINDER_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD
from song_gen import SONG_CMD_PATTERN
from system_logs import build_tool_execution
from web_search import WEB_EXTRACT_CMD_PATTERN, WEB_SEARCH_CMD_PATTERN

_MEMORY_CMD_RE = re.compile(
    r"\[\s*M[\u200b\u200c\u200d\ufeff]*E[\u200b\u200c\u200d\ufeff]*M[\u200b\u200c\u200d\ufeff]*O"
    r"[\u200b\u200c\u200d\ufeff]*R[\u200b\u200c\u200d\ufeff]*Y\s*[：:]\s*([^\]]+)\]",
    re.IGNORECASE,
)
_MOMENT_CMD_RE = re.compile(r"\[MOMENT:(.+?)(?:\|(true|false))?\]")
_ACTIVITY_CHECK_RE = re.compile(r"\[查看动态:(\d+)\]")
_SELFIE_CMD_RE = re.compile(r"\[SELFIE:\s*([^\]]+)\]")
_DRAW_CMD_RE = re.compile(r"\[DRAW:\s*([^\]]+)\]")
_TRANSFER_CMD_RE = re.compile(r"\[转账[：:]\s*(?:给([^\s：:]+)\s+)?(-?\d+(?:\.\d+)?)\s*元\]")
_HOME_CMD_RE = re.compile(r"\[HOME:([^\]]+)\]", re.IGNORECASE)
_LOUNGE_CMD_RE = re.compile(r"\[LOUNGE:([^\]]+)\]", re.IGNORECASE)
_WECHAT_CMD_RE = re.compile(r"\[微信消息[：:]\s*([^\]]+)\]")
_ROOM_NOTE_CMD_RE = re.compile(r"\[ROOM_NOTE[：:]\s*([\s\S]*?)\]", re.IGNORECASE)
_APP_LOCK_CMD_RE = re.compile(r"\[(APP_LOCK|UNSUPERVISE|REMIND_APP)[：:]?\s*([^\]]*)\]", re.IGNORECASE)
_WIDGET_CMD_RE = re.compile(r"\[WIDGET[：:]\s*([^\]]+)\]", re.IGNORECASE)
_PAT_CMD_RE = re.compile(r"\[PAT[：:]?\s*([^\]]*)\]", re.IGNORECASE)
_RPS_CMD_RE = re.compile(r"\[猜拳[：:]?\s*([^\]]*)\]")
_GAME_CMD_RE = re.compile(r"\[小游戏[：:]\s*([^\]]+)\]")
_TOY_CMD_RE = re.compile(r"\[TOY[：:]\s*([^\]]+)\]", re.IGNORECASE)
_PET_CMD_RE = re.compile(r"\[PET[：:]\s*([^\]]+)\]", re.IGNORECASE)
_WHISPER_CMD_RE = re.compile(r"\[私聊[：:]\s*([\s\S]*?)\]")
_CELLAR_ACTION_CMD_RE = re.compile(r"\[\s*CELLAR\s*[：:]\s*([^\]]+)\]", re.IGNORECASE)
_CELLAR_PROFILE_CMD_RE = re.compile(r"\[\s*CELLAR_PROFILE_UPDATE\s*\]([\s\S]*?)\[\s*/\s*CELLAR_PROFILE_UPDATE\s*\]", re.IGNORECASE)
_VIDEO_CALL_RE = re.compile(re.escape("[视频电话]"))

_ASYNC_TOOLS = frozenset({
    "memory_search",
    "web_search",
    "web_extract",
    "weather",
    "poi_search",
    "cam_check",
    "activity_check",
    "selfie",
    "draw",
    "song_gen",
    "lounge_visit",
})


def _make_call_id(prefix: str = "txt") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _spec_entries() -> list[tuple[str, str, re.Pattern, Any]]:
    return [
        ("web_search", "web_search", WEB_SEARCH_CMD_PATTERN, lambda m: {"query": m.group(1).strip()}),
        ("web_extract", "web_extract", WEB_EXTRACT_CMD_PATTERN, lambda m: {"url": m.group(1).strip()}),
        ("weather", "amap_weather", WEATHER_CMD_PATTERN, lambda m: {"city": m.group(1).strip()}),
        ("poi_search", "amap_poi_search", POI_SEARCH_PATTERN, lambda m: {"category": m.group(1).strip()}),
        ("cam_check", "camera_monitor_check", re.compile(re.escape(CAM_CHECK_CMD)), lambda _m: {}),
        ("activity_check", "fetch_user_activity", _ACTIVITY_CHECK_RE, lambda m: {"limit": int(m.group(1))}),
        ("music", "search_music", MUSIC_CMD_PATTERN, lambda m: {"keyword": m.group(1).strip()}),
        ("selfie", "generate_selfie", _SELFIE_CMD_RE, lambda m: {"prompt": m.group(1).strip(), "is_selfie": True}),
        ("draw", "generate_image", _DRAW_CMD_RE, lambda m: {"prompt": m.group(1).strip(), "is_selfie": False}),
        ("song_gen", "generate_song", SONG_CMD_PATTERN, lambda m: {"prompt": m.group(1).strip()}),
        ("video_call", "incoming_video_call", _VIDEO_CALL_RE, lambda _m: {}),
        ("alarm", "create_alarm", ALARM_CMD, lambda m: {"time": m.group(1), "content": m.group(2).strip()}),
        ("reminder", "create_reminder", REMINDER_CMD, lambda m: {"time": m.group(1), "content": m.group(2).strip()}),
        ("monitor", "create_monitor", MONITOR_CMD, lambda m: {"time": m.group(1), "content": m.group(2).strip()}),
        ("schedule_del", "delete_schedule", SCHEDULE_DEL_CMD, lambda m: {"target": m.group(1).strip()}),
        ("schedule_list", "list_schedules", SCHEDULE_LIST_CMD, lambda _m: {}),
        ("home_action", "smart_home_command", _HOME_CMD_RE, lambda m: {"command": m.group(1).strip()}),
        ("luckin", "luckin_order", LUCKIN_CMD_PATTERN, lambda m: {"order_text": m.group(1).strip()}),
        ("lounge_visit", "lounge_visit", _LOUNGE_CMD_RE, lambda m: {"raw_spec": m.group(1).strip()}),
        ("wechat_outbound", "send_wechat_message", _WECHAT_CMD_RE, lambda m: {"raw_payload": m.group(1).strip()}),
        ("room_note", "write_room_note", _ROOM_NOTE_CMD_RE, lambda m: {"content": m.group(1).strip()}),
        ("moment", "publish_moment", _MOMENT_CMD_RE, lambda m: {"content": m.group(1).strip(), "expect_reply": m.group(2) == "true"}),
        ("memory_write", "write_memory", _MEMORY_CMD_RE, lambda m: {"raw_payload": m.group(1).strip()}),
        ("wish", "create_wish", WISH_CMD_PATTERN, lambda m: {"content": m.group(1).strip()}),
        ("app_supervision", "app_supervision", _APP_LOCK_CMD_RE, lambda m: {"action": m.group(1).upper(), "detail": m.group(2).strip()}),
        ("widget_control", "widget_control", _WIDGET_CMD_RE, lambda m: {"command": m.group(1).strip()}),
        ("band_vibration", "band_vibrate", BAND_VIBRATE_CMD_PATTERN, lambda m: {"groups": list(m.groups())}),
        ("pat", "send_pat", _PAT_CMD_RE, lambda m: {"detail": m.group(1).strip()}),
        ("rps", "play_rps", _RPS_CMD_RE, lambda m: {"choice": m.group(1).strip()}),
        ("game_invite", "game_invite", _GAME_CMD_RE, lambda m: {"game": m.group(1).strip()}),
        ("toy", "toy_command", _TOY_CMD_RE, lambda m: {"command": m.group(1).strip()}),
        ("pet", "pet_command", _PET_CMD_RE, lambda m: {"action": m.group(1).strip()}),
        ("transfer", "wallet_transfer", _TRANSFER_CMD_RE, lambda m: {"recipient": m.group(1) or "user", "amount": m.group(2)}),
        ("private_whisper", "private_whisper", _WHISPER_CMD_RE, lambda m: {"content": m.group(1).strip()}),
        ("cellar_action", "cellar_action", _CELLAR_ACTION_CMD_RE, lambda m: {"spec": m.group(1).strip()}),
        ("cellar_profile_update", "cellar_profile_update", _CELLAR_PROFILE_CMD_RE, lambda m: {"payload_len": len(m.group(1).strip())}),
    ]


def extract_text_protocol_commands(
    raw_text: str,
    *,
    log_id: str | None = None,
    msg_id: str | None = None,
    turn_id: str | None = None,
    memory_search_enabled: bool = True,
) -> tuple[list[dict], dict[str, str]]:
    """提取单条模型回复中的全部方括号文字指令，保留模型发出的原始顺序。"""
    if not raw_text:
        return [], {}

    now = time.time()
    hits: list[tuple[int, dict]] = []

    if memory_search_enabled:
        _, mem_reqs = extract_memory_search_requests(raw_text, enabled=True)
        for req in mem_reqs:
            raw_snippet = f"[MEMORY_SEARCH:{req.query}]"
            pos = raw_text.find(raw_snippet)
            if pos < 0:
                pos = 0
            hits.append((
                pos,
                {
                    "tool_name": "memory_search",
                    "parsed_action": "active_memory_search",
                    "raw_command": raw_snippet,
                    "arguments": {
                        "query": req.query,
                        "time_hint": getattr(req, "time_hint", None),
                        "keywords": list(getattr(req, "keywords", ()) or ()),
                    },
                    "status": "pending",
                },
            ))

    for tool_name, parsed_action, pattern, parser in _spec_entries():
        for match in pattern.finditer(raw_text):
            try:
                args = parser(match)
            except Exception:
                args = {"raw_groups": list(match.groups())}
            hits.append((
                match.start(),
                {
                    "tool_name": tool_name,
                    "parsed_action": parsed_action,
                    "raw_command": match.group(0),
                    "arguments": args,
                    "status": "pending" if tool_name in _ASYNC_TOOLS else "detected",
                },
            ))

    hits.sort(key=lambda item: item[0])
    records: list[dict] = []
    call_map: dict[str, str] = {}
    for seq, (_, item) in enumerate(hits, 1):
        call_id = _make_call_id("txt")
        tool_name = item["tool_name"]
        call_map.setdefault(tool_name, call_id)
        records.append(build_tool_execution(
            call_id=call_id,
            mechanism="text_command",
            tool_name=tool_name,
            raw_command=item["raw_command"],
            parsed_action=item["parsed_action"],
            arguments=item["arguments"],
            result="已触发后台执行，等待回执" if item["status"] == "pending" else None,
            status=item["status"],
            started_at=now,
            finished_at=now,
            sequence=seq,
            log_id=log_id,
            msg_id=msg_id,
            turn_id=turn_id,
        ))
    return records, call_map


def finalize_text_command_records(
    records: list[dict],
    *,
    kitchen_records: list[dict] | None = None,
    music_cards: list[dict] | None = None,
    luckin_results: list[dict] | None = None,
    lounge_visits: list[dict] | None = None,
    saved_memories: list[dict] | None = None,
    supervision_command: dict | None = None,
    cellar_results: list[dict] | None = None,
    has_error: bool = False,
    finished_at: float | None = None,
) -> list[dict]:
    """用后端真实后处理结果补齐同步文字指令的最终执行状态。"""
    end_ts = float(finished_at if finished_at is not None else time.time())
    merged = [dict(r) for r in (kitchen_records or []) if isinstance(r, dict)]
    luckin_idx = 0
    memory_idx = 0
    lounge_idx = 0
    cellar_action_results = [
        r for r in (cellar_results or [])
        if isinstance(r, dict) and r.get("tool_name") != "cellar_profile_update"
    ]
    cellar_profile_results = [
        r for r in (cellar_results or [])
        if isinstance(r, dict) and r.get("tool_name") == "cellar_profile_update"
    ]
    cellar_action_idx = 0
    cellar_profile_idx = 0

    for item in records:
        rec = dict(item)
        tool_name = rec.get("tool_name")
        if rec.get("status") == "detected":
            rec["finished_at"] = end_ts
            start_ts = float(rec.get("started_at") or end_ts)
            rec["duration_ms"] = round(max(0.0, (end_ts - start_ts) * 1000.0), 2)

            if tool_name == "music":
                cards = music_cards or []
                if cards:
                    rec["status"] = "success"
                    rec["result"] = [
                        {"id": c.get("id"), "name": c.get("name"), "artist": c.get("artist")}
                        for c in cards[:3]
                    ]
                else:
                    rec["status"] = "error" if has_error else "empty"
                    rec["result"] = "未找到匹配歌曲"
            elif tool_name == "luckin":
                res_list = luckin_results or []
                entry = res_list[luckin_idx] if luckin_idx < len(res_list) else None
                luckin_idx += 1
                if isinstance(entry, dict):
                    rec["status"] = "success" if entry.get("ok") else "error"
                    rec["result"] = entry
                    if not entry.get("ok"):
                        rec["error"] = str(entry.get("error") or "瑞幸下单未完成")
                else:
                    rec["status"] = "skipped"
                    rec["result"] = "未启用或未触发下单"
            elif tool_name == "memory_write":
                mems = saved_memories or []
                entry = mems[memory_idx] if memory_idx < len(mems) else None
                memory_idx += 1
                if isinstance(entry, dict):
                    rec["status"] = "success"
                    rec["result"] = {
                        "id": entry.get("id"),
                        "memory_kind": entry.get("memory_kind"),
                        "content": entry.get("content"),
                    }
                else:
                    rec["status"] = "skipped"
                    rec["result"] = "已执行写入或未落库"
            elif tool_name == "app_supervision":
                if isinstance(supervision_command, dict) and supervision_command:
                    rec["status"] = "success"
                    rec["result"] = supervision_command
                else:
                    rec["status"] = "skipped"
                    rec["result"] = "未产生监督指令"
            elif tool_name == "cellar_action":
                entry = cellar_action_results[cellar_action_idx] if cellar_action_idx < len(cellar_action_results) else None
                cellar_action_idx += 1
                if isinstance(entry, dict):
                    rec["status"] = "success" if entry.get("ok") else "error"
                    rec["result"] = entry
                    if not entry.get("ok"):
                        rec["error"] = str(entry.get("error") or "酒窖动作未执行")
                else:
                    rec["status"] = "skipped"
                    rec["result"] = "酒窖未启用或未执行"
            elif tool_name == "cellar_profile_update":
                entry = cellar_profile_results[cellar_profile_idx] if cellar_profile_idx < len(cellar_profile_results) else None
                cellar_profile_idx += 1
                if isinstance(entry, dict):
                    rec["status"] = "success" if entry.get("ok") else "error"
                    rec["result"] = entry
                    if not entry.get("ok"):
                        rec["error"] = str(entry.get("error") or "酒窖醉态设定未保存")
                else:
                    rec["status"] = "skipped"
                    rec["result"] = "酒窖未启用或未执行"
            else:
                rec["status"] = "error" if has_error else "success"
                if rec.get("result") is None:
                    rec["result"] = "后端已解析并执行"
        elif tool_name == "lounge_visit" and lounge_visits is not None:
            visits = list(lounge_visits or [])
            if lounge_idx < len(visits):
                v = visits[lounge_idx]
                lounge_idx += 1
                if isinstance(v, dict):
                    rec["status"] = "error" if v.get("ok") is False else "pending"
                    rec["result"] = v
                    if v.get("ok") is False:
                        rec["error"] = str(v.get("error") or v.get("message") or "串门发起失败")

        merged.append(rec)

    for idx, rec in enumerate(merged, 1):
        rec["sequence"] = idx
    return merged
