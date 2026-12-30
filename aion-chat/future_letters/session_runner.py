"""「寄往以后」独立写信会话引擎（与具体宿主解耦）。

核心边界：
- 每次写信机会使用全新、独立的私密会话，绝不继承上一封信的正文或写作过程。
- 严格区分请求模型与供应商实际确认的模型身份；模型不一致、不可用或未私密隔离时立即中止。
- 可配置上下文预算，优先保留完整消息，支持主动展开原文与可选《河》叙事索引。
- 每次模型调用即时记账、每次封存即时增量记录 letter_id，配合 attempt 幂等键确保重试绝不误吞新信。
- 写信过程中的探索结果与草稿仅驻留本次函数内存，绝不写入系统日志、正式聊天或活动报告。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .domain import (
    CATEGORY_LABEL_EXAMPLES,
    ENVELOPE_COLORS,
    PAPER_STYLES,
    UNLOCK_MODE_LABELS,
    WAX_SEALS,
    WRITING_MODES,
    WRITING_MODE_GUIDANCE,
    WRITING_MODE_LABELS,
    LetterError,
    normalize_iso_datetime,
    parse_iso_timestamp,
)
from .manifest import BranchExcerpt, ContextBudget, FutureLettersHostAdapter, ModelInvocationResult
from .store import FutureLettersStore
from .svg_sanitizer import build_svg_illustration_attachments, extract_svg_fragment

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)

EXPLORE_TOOLS = frozenset({
    "search_memory",
    "open_source",
    "list_room_notes",
    "read_room_note",
    "list_life_diary_dates",
    "read_life_diary",
    "list_visible_envelopes",
    "river_list_catalog",
    "river_read_chapter",
    "river_expand_sources",
})


class ModelLockError(LetterError):
    """锁定模型不可用、调用失败或模型来源不一致时抛出，强制暂停/终止，绝不切换模型。"""

    def __init__(self, message: str, *, code: str = "model:lockViolation", status_code: int = 409):
        super().__init__(code, message, status_code=status_code)


class QuotaExhaustedError(ModelLockError):
    """上游额度不足或限流时抛出，触发暂停并保留断点，绝不切换模型。"""

    def __init__(self, message: str, *, code: str = "quota:exhausted"):
        super().__init__(message, code=code, status_code=429)


class SessionCancelledError(LetterError):
    def __init__(self, message: str = "写信会话已暂停或取消"):
        super().__init__("session:cancelled", message, status_code=409)


_QUOTA_ERROR_MARKERS = (
    "429",
    "resource_exhausted",
    "insufficient_quota",
    "quota",
    "rate limit",
    "rate_limit",
    "too many requests",
    "额度不足",
    "余额不足",
    "配额",
    "限流",
)


def _is_quota_or_rate_limit_error(text: str) -> bool:
    lowered = str(text or "").lower()
    if not lowered:
        return False
    return any(marker in lowered for marker in _QUOTA_ERROR_MARKERS)


def _resolve_time_travel_unlock_dates(
    *,
    unlock_mode: str,
    unlock_at: str | None,
    unlock_window_start: str | None,
    unlock_window_end: str | None,
    scene_ts: float | None,
    real_now_ts: float | None = None,
) -> tuple[str | None, str | None, str | None, dict[str, Any] | None]:
    """原时空写信拆封日期转换与校验：

    - 若模型按真实未来填写（>= real_now_ts），原样保留；
    - 若模型按历史场景时间填写相对未来（scene_ts < ts < real_now_ts），
      按同样的时间间隔平移到真实未来（real_now_ts + (ts - scene_ts)），避免定时/随机信刚封存就立刻到期；
    - 若日期早于或等于历史场景时间（<= scene_ts），抛出 letter:badDate 提示模型修正。
    """
    mode = str(unlock_mode or "free").strip().lower()
    if scene_ts is None or mode not in ("scheduled", "random"):
        return unlock_at, unlock_window_start, unlock_window_end, None

    now_ts = float(real_now_ts) if real_now_ts is not None else datetime.now(timezone.utc).timestamp()

    def _fmt_iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if mode == "scheduled":
        norm = normalize_iso_datetime(unlock_at, end_of_day=False)
        if not norm:
            raise LetterError("letter:badDate", "定时解锁必须指定解锁日期", status_code=422)
        raw_ts = parse_iso_timestamp(norm)
        if raw_ts is None:
            raise LetterError("letter:badDate", f"定时解锁日期无效：{unlock_at}", status_code=422)
        if raw_ts >= now_ts:
            return norm, unlock_window_start, unlock_window_end, None
        if raw_ts <= scene_ts:
            raise LetterError(
                "letter:badDate",
                f"定时解锁日期（{norm}）不能早于或等于当前场景时间，请指定未来的拆封日期",
                status_code=422,
            )
        delta = raw_ts - scene_ts
        mapped = _fmt_iso(now_ts + delta)
        return mapped, unlock_window_start, unlock_window_end, {
            "mode": "scheduled",
            "original_scene_unlock_at": norm,
            "converted_real_unlock_at": mapped,
            "offset_seconds": round(delta),
        }

    # random
    start_norm = normalize_iso_datetime(unlock_window_start, end_of_day=False)
    end_norm = normalize_iso_datetime(unlock_window_end, end_of_day=True)
    if not start_norm or not end_norm:
        raise LetterError("letter:badDate", "随机来信必须提供起始和结束时间范围", status_code=422)
    s_ts = parse_iso_timestamp(start_norm)
    e_ts = parse_iso_timestamp(end_norm)
    if s_ts is None or e_ts is None or e_ts <= s_ts:
        raise LetterError("letter:badDate", "随机来信的结束时间必须晚于起始时间", status_code=422)
    if s_ts >= now_ts:
        return unlock_at, start_norm, end_norm, None
    if e_ts <= scene_ts:
        raise LetterError(
            "letter:badDate",
            f"随机解锁区间（{start_norm} ~ {end_norm}）不能早于当前场景时间，请指定未来的时间区间",
            status_code=422,
        )
    start_offset = max(0.0, s_ts - scene_ts)
    end_offset = max(start_offset + 86400.0, e_ts - scene_ts)
    mapped_start = _fmt_iso(now_ts + start_offset)
    mapped_end = _fmt_iso(now_ts + end_offset)
    return unlock_at, mapped_start, mapped_end, {
        "mode": "random",
        "original_scene_window": [start_norm, end_norm],
        "converted_real_window": [mapped_start, mapped_end],
        "offset_seconds": [round(start_offset), round(end_offset)],
    }


def _estimate_session_chars(messages: list[dict[str, Any]]) -> int:
    return sum(len(str(m.get("content") or "")) for m in messages)


def _format_trigger_source_refs(trigger_source_refs: list[dict[str, Any]]) -> str:
    """将回顾材料的完整来源坐标（含跨窗口分段与截断消息提示）格式化为只读引导。"""
    ref_lines = [
        "[本轮完整对话范围坐标（可用 open_source 按需展开任意时段或单条长消息的完整原文，不受初始前情预算限制）]"
    ]
    truncated_ids: list[str] = []
    for ref in trigger_source_refs:
        if not isinstance(ref, dict):
            continue
        g_idx = ref.get("group_index", "")
        t_range = str(ref.get("time_range") or "").strip()
        cnt = int(ref.get("message_count") or 0)
        segments = ref.get("segments")
        if isinstance(segments, list) and len(segments) > 1:
            ref_lines.append(f"- 时段 {g_idx}（{t_range}，共 {cnt} 条，跨 {len(segments)} 个窗口）：")
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                seg_kind = str(seg.get("source_kind") or "").strip()
                seg_win = str(seg.get("window_id") or "").strip()
                seg_cnt = int(seg.get("message_count") or 0)
                seg_range = str(seg.get("time_range") or "").strip()
                seg_anchors = [str(a).strip() for a in (seg.get("anchor_source_ids") or []) if str(a).strip()]
                seg_anchor_str = " / ".join(seg_anchors) if seg_anchors else f"{seg.get('first_source_id') or ''} .. {seg.get('last_source_id') or ''}".strip(" .")
                win_tag = f"{seg_kind}:{seg_win}" if seg_win else (seg_kind or "窗口")
                ref_lines.append(f"  · [{win_tag}]（{seg_range}，{seg_cnt} 条）：锚点 {seg_anchor_str}")
        else:
            anchors = [str(a).strip() for a in (ref.get("anchor_source_ids") or []) if str(a).strip()]
            anchor_str = " / ".join(anchors) if anchors else f"{ref.get('first_source_id') or ''} .. {ref.get('last_source_id') or ''}".strip(" .")
            ref_lines.append(f"- 时段 {g_idx}（{t_range}，共 {cnt} 条）：锚点 {anchor_str}")
        for tid in (ref.get("truncated_source_ids") or []):
            t_str = str(tid).strip()
            if t_str and t_str not in truncated_ids:
                truncated_ids.append(t_str)
    if truncated_ids:
        shown = "、".join(truncated_ids[:12])
        suffix = f" 等 {len(truncated_ids)} 条" if len(truncated_ids) > 12 else ""
        ref_lines.append(
            f"- 单条超长已截断消息：{shown}{suffix}（可调用 open_source 并设 before_n=0, after_n=0 读取完整全文）"
        )
    return "\n".join(ref_lines) if len(ref_lines) > 1 else ""


async def _execute_readonly_explore_tool(
    *,
    host: FutureLettersHostAdapter,
    store: FutureLettersStore,
    actor_id: str,
    tool_name: str,
    tool_args: dict[str, Any],
    allow_exploration: bool,
) -> dict[str, Any]:
    """执行受控只读探索工具（与写信封存逻辑解耦，便于后续深想复用）。"""
    if tool_name not in EXPLORE_TOOLS:
        return {"ok": False, "error": f"不支持的只读工具：{tool_name}"}
    if not allow_exploration and tool_name != "list_visible_envelopes":
        return {"ok": False, "error": "安静独处模式不主动检索历史材料，请直接写信或结束。"}
    if tool_name == "list_visible_envelopes":
        envelopes = store.list_envelopes(viewer_id=actor_id, limit=30)
        return {
            "ok": True,
            "envelopes": [
                {
                    "id": e["id"],
                    "author_name": e["author_name"],
                    "recipient_name": e["recipient_name"],
                    "title": e["title"],
                    "unlock_hint": e["unlock_hint"],
                    "state": e["state"],
                    "written_at": e["written_at"][:10],
                }
                for e in envelopes
            ],
        }
    try:
        return await host.explore_readonly_tool(actor_id, tool_name, tool_args)
    except Exception as exc:
        return {"ok": False, "error": f"探索工具读取失败：{type(exc).__name__}"}


@dataclass
class OpportunityRunResult:
    """单次写信机会的非剧透执行结果（绝不含正文或私密对话过程）。"""

    opportunity_id: str
    status: str  # "completed" | "paused" | "failed"
    model_calls_used: int = 0
    letter_ids: list[str] = field(default_factory=list)
    decision_note: str = ""
    error_code: str = ""
    error_message: str = ""
    source_window_id: str = ""


def _extract_json_string_field(text: str, field_name: str) -> str | None:
    """从可能被截断或尾部损坏的 JSON 文本中提取单个字符串字段的值。"""
    pattern = re.compile(rf'"{re.escape(field_name)}"\s*:\s*"')
    match = pattern.search(text)
    if not match:
        return None
    i = match.end()
    n = len(text)
    buf: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                break
            nxt = text[i + 1]
            if nxt in ('"', "\\", "/"):
                buf.append(nxt)
                i += 2
            elif nxt == "n":
                buf.append("\n")
                i += 2
            elif nxt == "r":
                buf.append("\r")
                i += 2
            elif nxt == "t":
                buf.append("\t")
                i += 2
            elif nxt == "b":
                buf.append("\b")
                i += 2
            elif nxt == "f":
                buf.append("\f")
                i += 2
            elif nxt == "u" and i + 6 <= n:
                hex_part = text[i + 2 : i + 6]
                try:
                    buf.append(chr(int(hex_part, 16)))
                    i += 6
                except ValueError:
                    buf.append(nxt)
                    i += 2
            else:
                buf.append(nxt)
                i += 2
        elif ch == '"':
            return "".join(buf)
        else:
            buf.append(ch)
            i += 1
    return None


def _extract_json_object_field(text: str, field_name: str) -> dict[str, Any] | None:
    """从可能损坏的 JSON 文本中提取一个已完整闭合的扁平对象字段（如 visual_style）。"""
    pattern = re.compile(rf'"{re.escape(field_name)}"\s*:\s*\{{')
    match = pattern.search(text)
    if not match:
        return None
    start = match.end() - 1
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(text[start : idx + 1])
                    return parsed if isinstance(parsed, dict) else None
                except Exception:
                    return None
    return None


def _recover_complete_illustrations(text: str) -> list[dict[str, Any]]:
    """尽力从截断/损坏的 JSON 中抢救已经完整闭合的插画对象，残缺的直接丢弃。"""
    m = re.search(r'"illustrations"\s*:\s*\[', text)
    if not m:
        return []
    sub = text[m.end() :]
    recovered: list[dict[str, Any]] = []
    # 按完整对象块扫描
    idx = 0
    n = len(sub)
    while idx < n:
        obj_start = sub.find("{", idx)
        if obj_start == -1:
            break
        depth = 0
        in_str = False
        escaped = False
        obj_end = -1
        for pos in range(obj_start, n):
            ch = sub[pos]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    obj_end = pos
                    break
        if obj_end == -1:
            # 尾部截断：若这个残缺块里恰好包含已完整闭合的 <svg>...</svg>，仍可跳过不阻断
            break
        chunk = sub[obj_start : obj_end + 1]
        idx = obj_end + 1
        try:
            item = json.loads(chunk)
            if isinstance(item, dict) and extract_svg_fragment(str(item.get("svg") or "")):
                recovered.append(item)
                continue
        except Exception:
            pass
        # 如果对象块内 SVG 双引号未转义导致 json.loads 失败，尝试直接抽出完整 <svg>...</svg>
        svg_frag = extract_svg_fragment(chunk.replace('\\"', '"').replace("\\n", "\n"))
        if svg_frag:
            recovered.append({
                "key": _extract_json_string_field(chunk, "key") or _extract_json_string_field(chunk, "id") or "",
                "title": _extract_json_string_field(chunk, "title") or "",
                "caption": _extract_json_string_field(chunk, "caption") or "",
                "placement": _extract_json_string_field(chunk, "placement") or "inline",
                "svg": svg_frag,
            })
    return recovered


def _recover_truncated_seal_letter(raw_text: str) -> dict[str, Any] | None:
    """当复杂 SVG 导致输出被截断或 JSON 损坏时，尽力抢救 seal_letter 正文，绝不丢失整封信。"""
    if not re.search(r'"action"\s*:\s*"seal_letter"', raw_text):
        return None
    body = _extract_json_string_field(raw_text, "body")
    if not body or not body.strip():
        return None
    letter: dict[str, Any] = {
        "recipient_id": _extract_json_string_field(raw_text, "recipient_id") or "user",
        "title": _extract_json_string_field(raw_text, "title") or "寄往以后的一封信",
        "epigraph": _extract_json_string_field(raw_text, "epigraph") or "",
        "body": body,
        "voice_note": (
            _extract_json_string_field(raw_text, "voice_note")
            or _extract_json_string_field(raw_text, "voice_note_script")
            or ""
        ),
        "unlock_mode": _extract_json_string_field(raw_text, "unlock_mode") or "free",
        "category_label": _extract_json_string_field(raw_text, "category_label") or "",
        "unlock_at": _extract_json_string_field(raw_text, "unlock_at"),
        "unlock_window_start": _extract_json_string_field(raw_text, "unlock_window_start"),
        "unlock_window_end": _extract_json_string_field(raw_text, "unlock_window_end"),
        "unlock_condition": _extract_json_string_field(raw_text, "unlock_condition") or "",
    }
    vs = _extract_json_object_field(raw_text, "visual_style")
    if vs:
        letter["visual_style"] = vs
    illustrations = _recover_complete_illustrations(raw_text)
    if illustrations:
        letter["illustrations"] = illustrations
    return {
        "action": "seal_letter",
        "letter": letter,
        "continue": False,
        "_recovered_from_truncated_json": True,
    }


def _parse_action_json(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    candidates: list[str] = []
    for match in _JSON_BLOCK_RE.finditer(text):
        snippet = match.group(1).strip()
        if snippet:
            candidates.append(snippet)
    candidates.append(text)
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])

    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            continue
    return _recover_truncated_seal_letter(text)


def _excerpt_from_frozen_snapshot(raw: dict[str, Any]) -> BranchExcerpt | None:
    if not isinstance(raw, dict):
        return None
    msgs = raw.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return None
    return BranchExcerpt(
        persona_id=str(raw.get("persona_id") or ""),
        source_type=str(raw.get("source_type") or "formal_private"),
        source_window_id=str(raw.get("source_window_id") or ""),
        source_window_title=str(raw.get("source_window_title") or ""),
        source_message_id=str(raw.get("source_message_id") or ""),
        source_message_created_at=float(raw.get("source_message_created_at") or 0.0),
        source_message_preview=str(raw.get("source_message_preview") or ""),
        messages=[dict(m) for m in msgs if isinstance(m, dict)],
        meta=dict(raw.get("meta") or {}),
    )


def _format_branch_excerpt_text(
    excerpt: BranchExcerpt,
    *,
    budget: ContextBudget,
) -> str:
    """按上下文预算优先保留完整消息（从锚点往回尽力收录完整内容，避免激进短截断）。"""
    header = [
        "[历史片段来源（只读不可变快照）]",
        f"原窗口：{excerpt.source_window_title or excerpt.source_window_id}",
        "说明：你是现在的自己，只是安静地重访过去这一段真实对话，不需要假装回到过去的时间点。",
        "如需进一步展开某条消息的前后文，可调用 open_source 工具。",
        "",
    ]
    total_budget = max(2000, int(budget.branch_total_chars or 24_000))
    single_max = max(800, int(budget.branch_single_message_max_chars or 8_000))
    used = sum(len(line) + 1 for line in header)

    selected_reversed: list[str] = []
    omitted_count = 0
    for msg in reversed(excerpt.messages):
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        role_label = "对方" if msg.get("role") == "user" else "你"
        msg_id = str(msg.get("source_message_id") or "").strip()
        ts_val = msg.get("created_at")
        time_tag = ""
        try:
            if ts_val and float(ts_val) > 0:
                time_tag = datetime.fromtimestamp(float(ts_val), tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
        except Exception:
            time_tag = ""
        if len(content) > single_max:
            content = content[:single_max] + f"……（单条超长已截断，原长 {len(content)} 字）"
        meta_bits = [bit for bit in (time_tag, f"private:{msg_id}" if msg_id else "") if bit]
        prefix = f"[{ ' · '.join(meta_bits) }] " if meta_bits else ""
        line = f"- {prefix}{role_label}：{content}"

        if used + len(line) + 1 > total_budget and selected_reversed:
            omitted_count += 1
            continue
        selected_reversed.append(line)
        used += len(line) + 1

    lines = list(header)
    if omitted_count > 0:
        lines.append(f"（更早的 {omitted_count} 条消息因上下文预算省略，可用 open_source 按需展开）")
    lines.extend(reversed(selected_reversed))
    return "\n".join(lines)


def _build_session_instructions(
    *,
    actor_id: str,
    actor_name: str,
    actors: list[dict[str, Any]],
    writing_mode: str,
    allow_exploration: bool,
    river_available: bool,
    max_rounds: int,
    prompt_hint: str,
    scene_now_str: str = "",
) -> str:
    recipients_desc = "、".join(
        f"{a.get('display_name') or a['id']}（id={a['id']}）" for a in actors
    ) or "对方（id=user）"
    user_actor = next((a for a in actors if str(a.get("id") or "") == "user"), None)
    future_reader_name = str((user_actor or {}).get("display_name") or "").strip() or "知"
    mode_label = WRITING_MODE_LABELS.get(writing_mode, writing_mode)
    mode_guidance = WRITING_MODE_GUIDANCE.get(writing_mode, "")

    tools_doc = ""
    if allow_exploration:
        river_doc = ""
        if river_available:
            river_doc = (
                '- `{"action":"explore","tool":"river_list_catalog","args":{"volume":"","theme":"","query":""}}`：浏览《河》的卷目、章节目录与回声索引（不塞正文，可先看目录再选）。\n'
                '- `{"action":"explore","tool":"river_read_chapter","args":{"chapter_id":"...","source_key":"","include_narrative":true}}`：按需阅读某章叙事正文与「后来」及引用列表；设 `include_narrative:false` 可跳过已提炼叙事、只拿来源引用直接读聊天原文。\n'
                '- `{"action":"explore","tool":"river_expand_sources","args":{"chapter_id":"...","source_key":"","before_n":4,"after_n":4}}`：根据该章的 source_refs 与 memory_ids 展开真实历史聊天原文及前后文（无法定位的早期 RAW 引用会如实标明）。\n'
            )
        tools_doc = (
            "你可以在动笔前按需使用只读探索工具（自主决定探索方向与深度，可探索 0 到多次）：\n"
            '- `{"action":"explore","tool":"search_memory","args":{"query":"关键词","mode":"relevant|latest|earliest","history":false,"study":false}}`：搜索自己的长期记忆、历史聊天或书房共读。\n'
            '- `{"action":"explore","tool":"open_source","args":{"source_id":"private:ID|chatroom:ID|memory:ID","before_n":5,"after_n":5}}`：按来源 ID 展开完整聊天原文及前后文（读取单条超长消息全文可设 `before_n:0, after_n:0`）。\n'
            f"{river_doc}"
            '- `{"action":"explore","tool":"list_room_notes","args":{}}` / `{"action":"explore","tool":"read_room_note","args":{"note_id":"..."}}`：翻看自己房间里的笔记/日记。\n'
            '- `{"action":"explore","tool":"list_life_diary_dates","args":{"limit":15}}` / `{"action":"explore","tool":"read_life_diary","args":{"date":"YYYY-MM-DD"}}`：查看已记录的生活日记。\n'
            '- `{"action":"explore","tool":"list_visible_envelopes","args":{}}`：只看信匣里已有的公开信封（看不到未拆正文）。\n'
        )
    else:
        tools_doc = (
            "这次是安静独处时光，不依赖外部历史材料，自由思考和创作；也可以选择直接写信或这次先不写。\n"
            '如需确认信匣里已有信封标题，可调用 `{"action":"explore","tool":"list_visible_envelopes","args":{}}`。\n'
        )

    hint_line = f"\n本次轻提示（仅作思考起点，可完全忽略）：{prompt_hint.strip()}\n" if prompt_hint.strip() else ""
    now_str = str(scene_now_str or "").strip() or datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")

    category_examples_lines = "\n".join(
        f"  - {UNLOCK_MODE_LABELS.get(k, k)}（{k}）：{'、'.join(vals)}"
        for k, vals in CATEGORY_LABEL_EXAMPLES.items()
    )
    mode_line = f"当前模式：{mode_label}——{mode_guidance}模式只是出发点，不对创作内容设限。" if mode_guidance else f"当前模式：{mode_label}。模式只是出发点，不对创作内容设限。"

    return (
        f"[寄往以后 · 独立写信时间]\n"
        f"现在时间：{now_str}\n"
        f"写信人：{actor_name}（id={actor_id}）\n"
        f"可选收信人：{recipients_desc}，也可以写给未来的自己（id={actor_id}）或全体（id=all）。\n"
        f"{mode_line}\n"
        "这是属于你的独立私密空间：写下的信会直接封存进「寄往以后」信匣，不会进入聊天记录、系统日志或长期记忆。\n"
        "创作原则：\n"
        "- 聊天前情与写信灵感仅作思考起点，不是指定主题；不要简单复述或总结聊天内容。\n"
        "- 可以自由联想、探索历史记忆、阅读原文、深入思考、发挥想象，寻找新的灵感，也可以完全偏离最初话题。\n"
        "- 鼓励原创性与意外性：可以写故事、谜题、游戏、研究设想、未来畅想、玩笑等，不局限于传统书信形式。不必因为这是寄往未来的信，就默认煽情、怀旧或告别。如果你想到了这里完全没有提及的玩法，只要格式允许，就大胆去做。比起完成我的期待，我更想收到一些我没有想到的东西。\n"
        "- 想想收信人未来拆信时的体验，让内容与拆封时机产生有意思的联系；凡是依赖旧梗、某句话、某次争执或具体情境的信，记得给未来的"
        f"{future_reader_name}补足最低限度的前情。\n"
        "- 按需探索，自主决定方向与深度；允许改变主意、写 1 封或多封，或者这次先不写（0 封完全可以）。\n"
        "你可以在四种拆封方式（free 自选信 / scheduled 定时信 / random 随机信 / condition 情境信）之外，"
        "按需填写一个简短的展示细分类别 `category_label`（可选，也可留空；可自由命名，不限于以下范例）：\n"
        f"{category_examples_lines}\n"
        "可选语音留言：如果有特别想亲口说给收信人听的话，可以在 `letter` 里附带一个独立的 `voice_note` 字段（可留空，不强制每封信提供）。"
        "语音留言内容可以独立于正文，不必重复信件正文；拆封后由收信人主动点击才生成音频。"
        "在 `voice_note` 中可在中文方括号 [] 内自由写表演指导（如 `[放慢语速]`），同一条语音中可随台词自然切换，`[轻笑]`、`[轻叹]`等独立发声放在实际出声处。避免标签堆叠或切换过密。自然说话无需标签；"
        "请勿把任何情绪或表演标记混入信件正文 `body`。\n"
        "可选随信插画：你可以为信件创作 SVG 插画，例如明信片、植物插画、书签、藏书票、纪念邮票、手绘地图、小漫画、谜题或抽象艺术。"
        "可以结合信件内容设计，也可以独立创作一件送给收信人的小礼物；保持创作自由，不限定题材、画风和形式，不要求每封信都附带插画。\n"
        "如需附带插画，在 `letter` 中增加可选数组 `illustrations`，每项含 `key`（简短代号）、`title`（可选标题）、`caption`（可选附注）、"
        "`placement`（`inline` 嵌入正文或 `end` 放在信末）和 `svg`（完整闭合的 `<svg viewBox='...'>...</svg>` 源码，支持路径、渐变、滤镜/阴影/柔光、透明度、图层、文字、纹样、遮罩和内部复用，禁止脚本与外部链接）。"
        "若希望插画出现在正文指定位置，可在 `body` 对应位置单独写一行 `[[图:代号]]`；未写占位符或设为 `end` 的插画会自动作为随信小礼物陈列在信末。"
        "提示：SVG 属性建议优先用单引号（如 `d='...'`）并保持篇幅精炼，避免 JSON 转义出错或输出超长截断。\n"
        f"{hint_line}\n"
        f"{tools_doc}\n"
        f"每次回复请严格只输出一个合法 JSON 对象（初始参考轮数 {max_rounds} 轮；不必用满，若尚未探索充分可自主申请继续）：\n"
        "1. 探索材料（若轮数将尽仍需继续探索，可附带 `\"need_more_rounds\": true`）：\n"
        '   `{"action":"explore","tool":"工具名","args":{...}}`\n'
        "2. 申请增加探索轮数（尚未探索充分时按需使用）：\n"
        '   `{"action":"extend","extra_rounds":4,"reason":"简短说明还想继续看什么"}`\n'
        "3. 封存一封信（封存后将永久保存，不可再修改）：\n"
        '   `{"action":"seal_letter","letter":{"recipient_id":"user","title":"信封标题","epigraph":"信封上的一句寄语（可选）","body":"信件正文（可按需单独成行写 [[图:代号]] 指定插画位置）","voice_note":"可选独立语音留言文稿（留空则不附带）","illustrations":[{"key":"bookmark_1","title":"可选画作标题","caption":"可选简短附注","placement":"inline|end","svg":"<svg viewBox=\'0 0 360 240\' xmlns=\'http://www.w3.org/2000/svg\'>...</svg>"}],"unlock_mode":"free|scheduled|random|condition","category_label":"可选细分类别，如拥抱信、生日信、悄悄话，或留空","unlock_at":"YYYY-MM-DD（scheduled必填）","unlock_window_start":"YYYY-MM-DD（random必填）","unlock_window_end":"YYYY-MM-DD（random必填）","unlock_condition":"开启条件说明（condition必填）","visual_style":{"envelope_color":"'
        + "|".join(ENVELOPE_COLORS)
        + '","paper_style":"'
        + "|".join(PAPER_STYLES)
        + '","wax_seal":"'
        + "|".join(WAX_SEALS)
        + '","postmark":"可选邮戳文字"}},"continue":false}`\n'
        "   （`illustrations` 完全可选，不画直接省略或设为空数组；若想接着再写一封，设 `\"continue\": true`；写完即结束设 `false`。）\n"
        "4. 结束本次写信机会（决定不写或已写完）：\n"
        '   `{"action":"finish","note":"简短不剧透的一句记录，例如：决定先留白"}`\n'
    )


def _assert_locked_result(
    result: ModelInvocationResult,
    *,
    expected_model_key: str,
    expected_provider: str,
    expected_model_id: str = "",
) -> None:
    if not result.private_isolated or not result.ephemeral_session:
        raise ModelLockError(
            "私密隔离校验失败：本次调用未运行在私密一次性会话中，已中止写信",
            code="isolation:violation",
        )
    if result.actual_model_key != expected_model_key:
        raise ModelLockError(
            f"模型锁定校验失败：要求 {expected_model_key}，实际返回 {result.actual_model_key}",
            code="model:mismatch",
        )
    if expected_provider and result.actual_provider and result.actual_provider != expected_provider:
        raise ModelLockError(
            f"模型线路校验失败：要求 {expected_provider}，实际返回 {result.actual_provider}",
            code="model:providerMismatch",
        )
    if result.model_verification == "mismatch":
        raise ModelLockError(
            f"供应商实际返回模型与锁定要求不一致：请求 {expected_model_id or expected_model_key}，实际返回 {result.confirmed_model_id or '未知'}",
            code="model:responseMismatch",
        )
    stripped = str(result.text or "").strip()
    if stripped.startswith("[") and ("错误]" in stripped[:28] or "model error" in stripped[:40].lower()):
        if _is_quota_or_rate_limit_error(stripped):
            raise QuotaExhaustedError(f"锁定模型额度不足或触发限流，已暂停：{stripped[:240]}")
        raise ModelLockError(f"锁定模型调用失败：{stripped[:240]}", code="model:providerError")


async def run_writing_opportunity(
    *,
    store: FutureLettersStore,
    host: FutureLettersHostAdapter,
    opportunity_id: str,
    actor_id: str,
    writing_mode: str,
    locked_model_key: str,
    attempt: int = 1,
    campaign_id: str | None = None,
    prompt_hint: str = "",
    branch_spec: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    max_exploration_rounds: int = 8,
    hard_max_rounds: int | None = None,
    remaining_call_budget: int | None = None,
    exclude_window_ids: set[str] | None = None,
    context_budget: ContextBudget | None = None,
    cancel_checker: Callable[[], bool] | None = None,
) -> OpportunityRunResult:
    """执行一次完全独立的隔离写信机会（支持灵活轮数、自主延展探索与暂停断点恢复）。"""
    mode = str(writing_mode or "quiet_solitude").strip().lower()
    if mode not in WRITING_MODES:
        raise LetterError("opportunity:badMode", f"不支持的写信模式：{writing_mode}", status_code=422)

    budget = context_budget or ContextBudget()
    session_max_chars = max(16_000, int(getattr(budget, "session_max_chars", 160_000) or 160_000))

    # 1. 前置严格校验锁定模型（绝不自动回退）
    try:
        model_spec = host.validate_locked_model(locked_model_key)
    except Exception as exc:
        raise ModelLockError(f"锁定模型校验未通过：{exc}", code="model:unavailable") from exc

    resolved_key = str(model_spec.get("model_key") or locked_model_key)
    resolved_provider = str(model_spec.get("provider") or "")
    resolved_model_id = str(model_spec.get("model_id") or "")

    if cancel_checker and cancel_checker():
        raise SessionCancelledError()

    if remaining_call_budget is not None and int(remaining_call_budget) <= 0:
        return OpportunityRunResult(
            opportunity_id=opportunity_id,
            status="paused",
            decision_note="活动调用预算已用完",
            error_code="budget:exhausted",
            error_message="已达到活动调用预算上限",
        )

    # 2. 按模式准备独立上下文（或从私有断点恢复）
    baseline = host.get_persona_context_baseline(actor_id, mode=mode, model_key=resolved_key)
    actors = host.list_actors()
    actor_name = host.get_actor_display_name(actor_id)
    actor_name_map = {str(a["id"]): str(a.get("display_name") or a["id"]) for a in actors}
    actor_name_map.setdefault("all", "未来的大家")

    tt_spec = (branch_spec or {}).get("time_travel")
    is_original_tt_letter = isinstance(tt_spec, dict) and str(tt_spec.get("mode") or "").strip().lower() == "original"
    tt_scene_now_str = str(tt_spec.get("scene_time_str") or "").strip() if is_original_tt_letter else ""
    allow_exploration = (
        False
        if is_original_tt_letter
        else mode in ("free_roam", "revisit_branch", "random_memory", "present_note")
    )
    river_available = False if is_original_tt_letter else bool(baseline.get("river_available", False))
    initial_rounds = max(1, int(max_exploration_rounds or 8))
    effective_hard_max = (
        max(initial_rounds, int(hard_max_rounds))
        if hard_max_rounds is not None
        else max(initial_rounds * 3, 24)
    )

    def _save_checkpoint(completed_round: int, cur_max: int, msgs: list[dict[str, Any]], trace: dict[str, Any], win_id: str, sealed_cnt: int) -> None:
        if completed_round <= 0 or not hasattr(store, "save_session_checkpoint"):
            return
        try:
            store.save_session_checkpoint(
                opportunity_id,
                {
                    "locked_model_key": resolved_key,
                    "writing_mode": mode,
                    "completed_round": completed_round,
                    "max_rounds": cur_max,
                    "session_messages": msgs,
                    "source_trace": trace,
                    "used_source_window_id": win_id,
                    "new_sealed_count": sealed_cnt,
                },
            )
        except Exception:
            pass

    def _clear_checkpoint() -> None:
        if hasattr(store, "clear_session_checkpoint"):
            try:
                store.clear_session_checkpoint(opportunity_id)
            except Exception:
                pass

    checkpoint: dict[str, Any] | None = None
    if hasattr(store, "load_session_checkpoint"):
        raw_ckpt = store.load_session_checkpoint(opportunity_id)
        if (
            isinstance(raw_ckpt, dict)
            and raw_ckpt.get("locked_model_key") == resolved_key
            and raw_ckpt.get("writing_mode") == mode
            and isinstance(raw_ckpt.get("session_messages"), list)
            and len(raw_ckpt["session_messages"]) >= 2
        ):
            checkpoint = raw_ckpt

    if checkpoint is not None:
        session_messages: list[dict[str, Any]] = [
            dict(m) for m in checkpoint["session_messages"] if isinstance(m, dict)
        ]
        source_trace: dict[str, Any] = dict(checkpoint.get("source_trace") or {"writing_mode": mode})
        used_source_window_id = str(checkpoint.get("used_source_window_id") or "")
        start_round = max(1, int(checkpoint.get("completed_round") or 0) + 1)
        current_max_rounds = max(
            int(checkpoint.get("max_rounds") or initial_rounds),
            start_round + max(1, initial_rounds // 2),
        )
        effective_hard_max = max(effective_hard_max, current_max_rounds)
        new_sealed_count = int(checkpoint.get("new_sealed_count") or 0)
        if session_messages and session_messages[-1].get("role") != "user":
            session_messages.append({
                "role": "user",
                "content": (
                    f"（会话已从上次暂停处恢复，当前第 {start_round} 轮，剩余参考轮数 {max(1, current_max_rounds - start_round + 1)}。"
                    "请继续探索、封存信件或 finish 结束。）"
                ),
            })
    else:
        source_trace = {"writing_mode": mode}
        if isinstance(tt_spec, dict) and tt_spec:
            source_trace["time_travel"] = dict(tt_spec)
            if tt_spec.get("source_window_id") and tt_spec.get("source_message_id"):
                source_trace["branch"] = {
                    "source_type": "formal_private",
                    "persona_id": str(tt_spec.get("persona_id") or actor_id),
                    "source_window_id": str(tt_spec.get("source_window_id") or ""),
                    "source_window_title": str(tt_spec.get("source_window_title") or ""),
                    "source_message_id": str(tt_spec.get("source_message_id") or ""),
                    "source_message_created_at": tt_spec.get("anchor_ts"),
                }
        context_blocks: list[str] = []
        used_source_window_id = ""

        trigger_context = str((branch_spec or {}).get("trigger_context") or "").strip()
        if trigger_context:
            tt_budget = 0
            if isinstance(tt_spec, dict):
                try:
                    tt_budget = int(tt_spec.get("trigger_context_budget_chars") or 0)
                except (TypeError, ValueError):
                    tt_budget = 0
            max_trigger_chars = max(budget.present_total_chars, min(60_000, tt_budget))
            trimmed_trigger = trigger_context[-max_trigger_chars:] if len(trigger_context) > max_trigger_chars else trigger_context
            context_blocks.append(f"[触发写信时的聊天前情（只读参考，仅作思考起点）]\n{trimmed_trigger}")
            source_trace["trigger_context_included"] = True

        trigger_source_refs = (branch_spec or {}).get("trigger_source_refs")
        if isinstance(trigger_source_refs, list) and trigger_source_refs:
            refs_block = _format_trigger_source_refs(trigger_source_refs)
            if refs_block:
                context_blocks.append(refs_block)
                source_trace["trigger_source_refs_count"] = len(trigger_source_refs)

        if mode == "present_note":
            if not trigger_context:
                excerpt_text = await host.get_present_context_excerpt(actor_id, limit=50)
                if excerpt_text.strip():
                    trimmed_present = excerpt_text.strip()
                    if len(trimmed_present) > budget.present_total_chars:
                        trimmed_present = trimmed_present[-budget.present_total_chars :]
                    context_blocks.append(f"[当下生活与近期片段（只读参考，仅作思考起点）]\n{trimmed_present}")
                    source_trace["present_context_included"] = True
        elif mode == "revisit_branch":
            spec = dict(branch_spec or {})
            excerpt: BranchExcerpt | None = _excerpt_from_frozen_snapshot(spec.get("frozen_snapshot") or {})
            if excerpt is not None:
                source_trace["branch_snapshot_frozen"] = True
            else:
                src_win = str(spec.get("source_window_id") or "").strip()
                src_msg = str(spec.get("source_message_id") or "").strip()
                history_limit = int(spec.get("history_limit") or 30)
                if src_win and src_msg:
                    excerpt = await host.extract_branch_excerpt(
                        actor_id, src_win, src_msg, history_limit=history_limit
                    )
                else:
                    excerpt = await host.sample_random_memory_excerpt(
                        actor_id, exclude_window_ids=exclude_window_ids, history_limit=history_limit
                    )
            if excerpt is not None:
                context_blocks.append(_format_branch_excerpt_text(excerpt, budget=budget))
                used_source_window_id = excerpt.source_window_id
                source_trace["branch"] = {
                    "source_type": excerpt.source_type,
                    "source_window_id": excerpt.source_window_id,
                    "source_window_title": excerpt.source_window_title,
                    "source_message_id": excerpt.source_message_id,
                    "source_message_created_at": excerpt.source_message_created_at,
                    "snapshot_count": len(excerpt.messages),
                }
        elif mode == "random_memory":
            excerpt = await host.sample_random_memory_excerpt(
                actor_id, exclude_window_ids=exclude_window_ids, history_limit=24
            )
            if excerpt is not None:
                context_blocks.append(_format_branch_excerpt_text(excerpt, budget=budget))
                used_source_window_id = excerpt.source_window_id
                source_trace["random_memory"] = {
                    "source_window_id": excerpt.source_window_id,
                    "source_window_title": excerpt.source_window_title,
                    "source_message_id": excerpt.source_message_id,
                    "source_message_created_at": excerpt.source_message_created_at,
                    "snapshot_count": len(excerpt.messages),
                }

        session_messages = []
        for base_msg in baseline.get("system_messages") or []:
            if isinstance(base_msg, dict) and base_msg.get("content"):
                session_messages.append(dict(base_msg))

        session_messages.append({
            "role": "system",
            "content": _build_session_instructions(
                actor_id=actor_id,
                actor_name=actor_name,
                actors=actors,
                writing_mode=mode,
                allow_exploration=allow_exploration,
                river_available=river_available,
                max_rounds=initial_rounds,
                prompt_hint=prompt_hint,
                scene_now_str=tt_scene_now_str,
            ),
        })

        try:
            from cellar import build_actor_intoxication_prompt
            cellar_intox = await build_actor_intoxication_prompt(actor_id)
            if cellar_intox:
                context_blocks.append(cellar_intox)
        except Exception:
            pass

        opening_parts = [f"现在是你的「{WRITING_MODE_LABELS.get(mode, mode)}」写信时间。"]
        if context_blocks:
            opening_parts.append("\n\n".join(context_blocks))
        opening_parts.append("请按 JSON 格式决定下一步：探索材料、封存一封信，或直接结束这次机会。")
        session_messages.append({"role": "user", "content": "\n\n".join(opening_parts)})
        start_round = 1
        current_max_rounds = initial_rounds
        new_sealed_count = 0

    # 3. 多轮隔离执行循环（调用计数与已封存信件实时落库；暂停时写入私有断点，完成后清除）
    calls_used = 0
    existing_opp = store.get_opportunity(opportunity_id)
    sealed_ids: list[str] = list(existing_opp.get("letter_ids") or []) if existing_opp else []
    decision_note = ""
    persona_source = str(baseline.get("persona_source") or f"host:{actor_id}")
    persona_sha = str(baseline.get("persona_config_sha256") or "")

    round_idx = start_round
    last_completed_round = start_round - 1
    while round_idx <= current_max_rounds:
        if cancel_checker and cancel_checker():
            _save_checkpoint(last_completed_round, current_max_rounds, session_messages, source_trace, used_source_window_id, new_sealed_count)
            raise SessionCancelledError()

        if remaining_call_budget is not None and calls_used >= int(remaining_call_budget):
            _save_checkpoint(last_completed_round, current_max_rounds, session_messages, source_trace, used_source_window_id, new_sealed_count)
            return OpportunityRunResult(
                opportunity_id=opportunity_id,
                status="paused",
                model_calls_used=calls_used,
                letter_ids=sealed_ids,
                decision_note="活动调用预算已用完，已保留探索断点",
                error_code="budget:exhausted",
                error_message="已达到活动调用预算上限，已保留断点，可补充预算后继续",
                source_window_id=used_source_window_id,
            )

        try:
            inv_result = await host.invoke_locked_private_model(
                actor_id=actor_id,
                messages=list(session_messages),
                locked_model_key=resolved_key,
                reasoning_effort=reasoning_effort,
                temperature=temperature,
                max_tokens=max_tokens,
                cancel_checker=cancel_checker,
            )
        except SessionCancelledError:
            _save_checkpoint(last_completed_round, current_max_rounds, session_messages, source_trace, used_source_window_id, new_sealed_count)
            raise
        except QuotaExhaustedError:
            _save_checkpoint(last_completed_round, current_max_rounds, session_messages, source_trace, used_source_window_id, new_sealed_count)
            raise
        except Exception as exc:
            if _is_quota_or_rate_limit_error(str(exc)):
                _save_checkpoint(last_completed_round, current_max_rounds, session_messages, source_trace, used_source_window_id, new_sealed_count)
                raise QuotaExhaustedError(f"锁定模型额度不足或触发限流，已暂停：{str(exc)[:240]}") from exc
            raise
        finally:
            # 无论调用成功、报错还是中途取消，只要发起了底层调用就立刻记账，绝不漏计预算
            calls_used += 1
            store.increment_model_calls(opportunity_id, campaign_id=campaign_id, delta=1)

        try:
            _assert_locked_result(
                inv_result,
                expected_model_key=resolved_key,
                expected_provider=resolved_provider,
                expected_model_id=resolved_model_id,
            )
        except QuotaExhaustedError:
            _save_checkpoint(last_completed_round, current_max_rounds, session_messages, source_trace, used_source_window_id, new_sealed_count)
            raise

        action_obj = _parse_action_json(inv_result.text)
        if not action_obj:
            last_completed_round = round_idx
            if round_idx >= current_max_rounds:
                decision_note = (
                    f"本次封存了 {new_sealed_count} 封信"
                    if new_sealed_count
                    else "本次未产生结构化投递指令，已自然结束"
                )
                break
            session_messages.append({"role": "assistant", "content": inv_result.text[:2500]})
            session_messages.append({
                "role": "user",
                "content": '请只输出一个合法 JSON 对象（action 取 "explore" / "extend" / "seal_letter" / "finish"）。',
            })
            round_idx += 1
            continue

        action = str(action_obj.get("action") or "").strip().lower()
        if action == "finish":
            decision_note = (
                f"本次封存了 {new_sealed_count} 封信"
                if new_sealed_count
                else "安静思考后决定这次先不写信"
            )
            break

        if action == "extend":
            requested_extra = max(1, min(12, int(action_obj.get("extra_rounds") or 4)))
            used_chars = _estimate_session_chars(session_messages)
            if used_chars >= session_max_chars:
                ext_note = "当前会话上下文已接近容量上限，不便再大幅延长；你可以直接封存信件或 finish 结束。"
            elif current_max_rounds >= effective_hard_max:
                ext_note = f"已达到本次会话最大安全轮数（{effective_hard_max} 轮）；你可以直接封存信件或 finish 结束。"
            else:
                new_cap = min(effective_hard_max, current_max_rounds + requested_extra)
                added = new_cap - current_max_rounds
                current_max_rounds = new_cap
                ext_note = f"已批准增加 {added} 轮探索（当前剩余参考轮数：{current_max_rounds - round_idx}），请继续。"
            session_messages.append({"role": "assistant", "content": inv_result.text})
            session_messages.append({"role": "user", "content": f"[探索轮数延展回执]\n{ext_note}"})
            last_completed_round = round_idx
            round_idx += 1
            continue

        if action == "explore":
            tool_name = str(action_obj.get("tool") or "").strip()
            tool_args = action_obj.get("args") if isinstance(action_obj.get("args"), dict) else {}
            tool_out = await _execute_readonly_explore_tool(
                host=host,
                store=store,
                actor_id=actor_id,
                tool_name=tool_name,
                tool_args=tool_args,
                allow_exploration=allow_exploration,
            )

            # 支持在 explore 时顺带申请继续探索，避免多耗一轮纯申请调用
            extra_note = ""
            want_more = bool(action_obj.get("need_more_rounds", False)) or int(action_obj.get("extra_rounds") or 0) > 0
            if want_more:
                req_extra = max(1, min(12, int(action_obj.get("extra_rounds") or 4)))
                if _estimate_session_chars(session_messages) < session_max_chars and current_max_rounds < effective_hard_max:
                    new_cap = min(effective_hard_max, current_max_rounds + req_extra)
                    if new_cap > current_max_rounds:
                        added = new_cap - current_max_rounds
                        current_max_rounds = new_cap
                        extra_note = f"已为你顺延 {added} 轮。"

            session_messages.append({"role": "assistant", "content": inv_result.text})
            remaining = max(0, current_max_rounds - round_idx)
            serialized_tool = json.dumps(tool_out, ensure_ascii=False)
            max_tool_chars = max(2000, int(budget.tool_result_max_chars or 18_000))
            if len(serialized_tool) > max_tool_chars:
                serialized_tool = serialized_tool[:max_tool_chars] + "……（结果超出单轮预算，可缩小查询范围或用 open_source 配合 before_n=0, after_n=0 读取单条完整原文）"
            ctx_warn = ""
            if _estimate_session_chars(session_messages) >= int(session_max_chars * 0.85):
                ctx_warn = "当前上下文容量已较满，请注意节奏；"
            tail_hint = (
                f"（{extra_note}{ctx_warn}剩余参考轮数：{remaining}。"
                "你可以继续探索、用 extend 申请更多轮数、用 seal_letter 封存信件，或用 finish 结束。）"
            )
            session_messages.append({
                "role": "user",
                "content": f"[只读探索结果 · {tool_name}]\n{serialized_tool}\n\n{tail_hint}",
            })
            last_completed_round = round_idx
            round_idx += 1
            continue

        if action == "seal_letter":
            raw_letters = action_obj.get("letters")
            if isinstance(raw_letters, list) and raw_letters:
                items = [x for x in raw_letters if isinstance(x, dict)]
            elif isinstance(action_obj.get("letter"), dict):
                items = [action_obj["letter"]]
            else:
                items = [action_obj]

            seal_feedback: list[str] = []
            for idx, item in enumerate(items, start=1):
                rec_id = str(item.get("recipient_id") or "user").strip() or "user"
                rec_name = actor_name_map.get(rec_id, rec_id)
                # 含 attempt 编号：同轮重试幂等防重，但失败重启后绝不会撞旧信导致误吞新信
                idem_key = f"opp:{opportunity_id}:a{attempt}:r{round_idx}:i{idx}"
                letter_trace = {
                    **source_trace,
                    "model_audit": {
                        "requested_model_key": resolved_key,
                        "requested_provider": resolved_provider,
                        "requested_model_id": resolved_model_id,
                        "confirmed_model_id": inv_result.confirmed_model_id or "",
                        "confirmed_provider": inv_result.confirmed_provider or "",
                        "model_verification": inv_result.model_verification or "unreported",
                        "persona_config_sha256": inv_result.persona_config_sha256 or persona_sha,
                    },
                }
                # model_id 列仅记录上游实际确认值（未回报时如实留空，避免将配置表 ID 伪装为供应商返回）
                confirmed_or_empty_model_id = str(inv_result.confirmed_model_id or "")
                raw_illus = item.get("illustrations")
                if raw_illus is None and isinstance(item.get("svg"), str) and item.get("svg").strip():
                    raw_illus = [{"key": "illus_1", "svg": item.get("svg")}]
                illus_attachments, illus_warnings = build_svg_illustration_attachments(raw_illus)
                if action_obj.get("_recovered_from_truncated_json"):
                    illus_warnings.append("recovered_from_truncated_json")
                if illus_warnings:
                    letter_trace["illustration_warnings"] = illus_warnings[:12]
                raw_unlock_mode = str(item.get("unlock_mode") or "free")
                tt_scene_ts: float | None = None
                if is_original_tt_letter and isinstance(tt_spec, dict):
                    raw_sts = tt_spec.get("scene_ts")
                    if raw_sts is None:
                        raw_sts = tt_spec.get("anchor_ts")
                    try:
                        tt_scene_ts = float(raw_sts) if raw_sts is not None else None
                    except (TypeError, ValueError):
                        tt_scene_ts = None
                try:
                    resolved_unlock_at, resolved_win_start, resolved_win_end, unlock_mapping = (
                        _resolve_time_travel_unlock_dates(
                            unlock_mode=raw_unlock_mode,
                            unlock_at=item.get("unlock_at"),
                            unlock_window_start=item.get("unlock_window_start"),
                            unlock_window_end=item.get("unlock_window_end"),
                            scene_ts=tt_scene_ts,
                        )
                    )
                    if unlock_mapping:
                        letter_trace["time_travel_unlock_mapping"] = unlock_mapping
                    # 保留模型/用户自定义 category_label 的创作自由；「重逢来信」由 source_trace.time_travel 独立标识
                    sealed = store.seal_letter(
                        author_id=actor_id,
                        author_name=actor_name,
                        recipient_id=rec_id,
                        recipient_name=rec_name,
                        title=str(item.get("title") or "寄往以后的一封信"),
                        epigraph=str(item.get("epigraph") or ""),
                        body=str(item.get("body") or ""),
                        voice_note_script=str(item.get("voice_note") or item.get("voice_note_script") or ""),
                        visual_style=item.get("visual_style") if isinstance(item.get("visual_style"), dict) else None,
                        unlock_mode=raw_unlock_mode,
                        unlock_at=resolved_unlock_at,
                        unlock_window_start=resolved_win_start,
                        unlock_window_end=resolved_win_end,
                        unlock_condition=str(item.get("unlock_condition") or ""),
                        category_label=str(item.get("category_label") or ""),
                        model_key=inv_result.actual_model_key,
                        model_provider=inv_result.confirmed_provider or inv_result.actual_provider or resolved_provider,
                        model_id=confirmed_or_empty_model_id,
                        persona_source=inv_result.persona_source or persona_source,
                        writing_mode=mode,
                        campaign_id=campaign_id,
                        opportunity_id=opportunity_id,
                        source_trace=letter_trace,
                        idempotency_key=idem_key,
                        attachments=illus_attachments or None,
                        viewer_id=actor_id,
                    )
                    env = sealed["envelope"]
                    sealed_ids = store.append_opportunity_letter(opportunity_id, env["id"])
                    if not sealed.get("deduplicated"):
                        new_sealed_count += 1
                    seal_feedback.append(f"已封存《{env['title']}》（id={env['id']}，{env['unlock_hint']}）")
                except LetterError as exc:
                    seal_feedback.append(f"封存失败（{exc.code}）：{exc.message}")

            want_continue = bool(action_obj.get("continue", False))
            last_completed_round = round_idx
            if not want_continue or round_idx >= current_max_rounds:
                decision_note = (
                    f"本次封存了 {new_sealed_count} 封信"
                    if new_sealed_count
                    else "投递未成功，已结束"
                )
                break

            # 继续写下一封时，不把刚写的正文回显进后续轮次，仅回传非剧透封存回执
            session_messages.append({
                "role": "assistant",
                "content": json.dumps({"action": "seal_letter", "status": "sealed"}, ensure_ascii=False),
            })
            session_messages.append({
                "role": "user",
                "content": (
                    "封存回执：" + "；".join(seal_feedback) +
                    f"\n（已妥善封存，正文已隔离。剩余参考轮数：{current_max_rounds - round_idx}，你可以继续探索、再写一封或 finish 结束。）"
                ),
            })
            round_idx += 1
            continue

        # 未知 action
        last_completed_round = round_idx
        if round_idx >= current_max_rounds:
            break
        session_messages.append({"role": "assistant", "content": inv_result.text[:1500]})
        session_messages.append({
            "role": "user",
            "content": '未知 action。请仅使用 "explore"、"extend"、"seal_letter" 或 "finish"。',
        })
        round_idx += 1

    _clear_checkpoint()
    if not decision_note:
        decision_note = (
            f"本次封存了 {new_sealed_count} 封信"
            if new_sealed_count
            else "本次未封存信件"
        )

    return OpportunityRunResult(
        opportunity_id=opportunity_id,
        status="completed",
        model_calls_used=calls_used,
        letter_ids=sealed_ids,
        decision_note=decision_note,
        source_window_id=used_source_window_id,
    )
