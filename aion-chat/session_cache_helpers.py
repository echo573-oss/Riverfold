"""热会话缓存与增量去重辅助函数（无副作用纯逻辑）。"""

from __future__ import annotations

import hashlib
import re

from context_blocks import (
    CTX_TRANSCRIPT,
    DATA_KINDS,
    INSTRUCTION_KINDS,
    LATEST_MESSAGE_OPEN_TAG,
    STATE_KINDS,
    context_kind,
)

RECALLED_MEMORY_DEDUP_WINDOW_TURNS = 12
RECALLED_MEMORY_MAX_RECORDS = 32
RECALLED_MEMORIES_HEADER = "[相关记忆]"
MEMORY_SOURCE_DETAILS_MARKER = "\n\n[记忆来源原文]"

_DEVICE_UPDATED_LINE_RE = re.compile(r"^更新时间：.*$", re.MULTILINE)
_DEVICE_FOOTER = "数据来自设备观测，请结合当前时间和对话上下文自行判断用户当前状态。"
_PC_IDLE_RE = re.compile(r"(?:(\d+)\s*秒前|约(\d+)分钟前)有键鼠输入")
_NOTIF_TRAILING_AGE_RE = re.compile(r"（(?:刚刚|\d+\s*秒前|约?\d+\s*分钟前|\d+\s*小时前)）$")
_MULTI_SPACE_RE = re.compile(r"\s+")
_CANONICAL_MEMORY_LINE_RE = re.compile(
    r"^- (?:记忆(?:（[^）\n]*）)?：|来自[^：\n]+的长期想法)"
)


def _bucket_pc_idle(match: re.Match[str]) -> str:
    sec_raw, min_raw = match.group(1), match.group(2)
    if sec_raw is not None:
        minutes = 0
    else:
        minutes = int(min_raw or 0)
    if minutes < 5:
        return "近期活跃有键鼠输入"
    if minutes < 15:
        return "短时离开有键鼠输入"
    return "较久未操作有键鼠输入"


def normalize_device_context_for_dedup(clean_body: str) -> str:
    """归一化【设备当前状态】，剥除随分钟跳变的更新时间、细粒度键鼠秒数和通知末尾时间后缀。"""
    text = str(clean_body or "").strip()
    if not text:
        return ""
    lines: list[str] = []
    in_notifications = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _DEVICE_UPDATED_LINE_RE.match(line) or line == _DEVICE_FOOTER:
            continue
        if line == "近期有效信息：":
            in_notifications = True
            lines.append(line)
            continue
        if line.startswith("电脑："):
            line = _PC_IDLE_RE.sub(_bucket_pc_idle, line)
        elif in_notifications and line.startswith("- "):
            line = _NOTIF_TRAILING_AGE_RE.sub("（近期）", line)
        lines.append(line)
    return "\n".join(lines)


def memory_entry_fingerprint(entry: str) -> str:
    """对单条记忆文本生成归一化 SHA-256 指纹。"""
    normalized = _MULTI_SPACE_RE.sub(" ", str(entry or "").strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def memory_entry_preview(entry: str, max_chars: int = 220) -> str:
    """去掉前导列表符号并截断，供系统日志沿用记忆展示。"""
    text = str(entry or "").strip()
    if text.startswith("- "):
        text = text[2:].strip()
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)].rstrip() + "…"


def parse_recalled_memory_block(clean_body: str) -> tuple[str, list[str], str]:
    """将 `[相关记忆]` 块拆为 (header, 条目列表, 可选来源原文后缀)。"""
    text = str(clean_body or "").strip()
    if not text.startswith(RECALLED_MEMORIES_HEADER):
        return text, [], ""

    detail_suffix = ""
    main_part = text
    marker_idx = text.find(MEMORY_SOURCE_DETAILS_MARKER)
    if marker_idx >= 0:
        main_part = text[:marker_idx].rstrip()
        detail_suffix = text[marker_idx:]

    lines = main_part.splitlines()
    has_canonical = any(_CANONICAL_MEMORY_LINE_RE.match(line) for line in lines)
    header_lines: list[str] = []
    items: list[str] = []
    current_item: list[str] | None = None

    for line in lines:
        is_item_start = (
            bool(_CANONICAL_MEMORY_LINE_RE.match(line))
            if has_canonical
            else line.startswith("- ")
        )
        if is_item_start:
            if current_item is not None:
                items.append("\n".join(current_item).strip())
            current_item = [line]
        elif current_item is not None:
            current_item.append(line)
        else:
            header_lines.append(line)

    if current_item is not None:
        items.append("\n".join(current_item).strip())

    header = "\n".join(header_lines).strip()
    return header, [it for it in items if it], detail_suffix


def recalled_memory_in_cooldown(record: dict, current_turn: int, window: int | None) -> bool:
    return window is None or window <= 0 or current_turn - int(record.get("turn") or 0) < window


def dedup_recalled_memory_block(
    clean_body: str,
    *,
    seen_fps: set[str],
    backup_lines: list[str] | None,
    current_turn: int,
    enabled: bool,
    structured_entries: list[str] | None = None,
    structured_header: str | None = None,
    structured_source_block: str | None = None,
    expired_fps: set[str] | None = None,
    skipped_fps: set[str] | None = None,
) -> tuple[str | None, list[dict], list[dict], int, int, int]:
    """按整张记忆卡去重 `[相关记忆]`，在去重出空位时从达标候选补位。

    优先使用结构化字段（``structured_entries`` / ``structured_header`` / ``structured_source_block``），
    避免记忆正文里的顶格 `- ` 列表或 `[记忆来源原文]` 文本干扰边界。
    返回 ``(new_body_or_none, sent_items, new_items, deduped_count, backfilled_count, saved_chars)``，
    显式区分「本轮实际发送」与「登记或更新到会话」两份记忆列表。
    """
    if structured_entries is not None:
        header = str(structured_header or "").strip()
        items = [str(x).strip() for x in structured_entries if str(x or "").strip()]
        src_block = str(structured_source_block or "").strip()
        detail_suffix = f"\n\n{src_block}" if src_block else ""
    else:
        header, items, detail_suffix = parse_recalled_memory_block(clean_body)

    if not items:
        return clean_body, [], [], 0, 0, 0

    sent_items: list[dict] = []
    new_items: list[dict] = []
    if not enabled:
        block_seen: set[str] = set()
        local_seen = set(seen_fps)
        for item in items:
            fp = memory_entry_fingerprint(item)
            entry = {
                "fp": fp,
                "turn": int(current_turn),
                "content": memory_entry_preview(item),
                "backfilled": False,
            }
            if fp not in block_seen:
                block_seen.add(fp)
                sent_items.append(dict(entry))
            if fp not in local_seen:
                local_seen.add(fp)
                new_items.append(entry)
        return clean_body, sent_items, new_items, 0, 0, 0

    kept_items: list[str] = []
    local_seen = set(seen_fps)
    expired_fps = expired_fps or set()
    deduped_count = 0

    for item in items:
        fp = memory_entry_fingerprint(item)
        if fp in local_seen:
            if skipped_fps is not None and fp in seen_fps:
                skipped_fps.add(fp)
            deduped_count += 1
            continue
        local_seen.add(fp)
        kept_items.append(item)
        entry = {
            "fp": fp,
            "turn": int(current_turn),
            "content": memory_entry_preview(item),
            "backfilled": False,
        }
        if fp in expired_fps:
            entry["rewoken"] = True
        sent_items.append(dict(entry))
        new_items.append(entry)

    backfilled_count = 0
    if deduped_count > 0 and backup_lines:
        for candidate in backup_lines:
            if backfilled_count >= deduped_count:
                break
            line = str(candidate or "").strip()
            if not line:
                continue
            if not line.startswith("- "):
                line = f"- {line}"
            fp = memory_entry_fingerprint(line)
            if fp in local_seen:
                if skipped_fps is not None and fp in seen_fps:
                    skipped_fps.add(fp)
                continue
            local_seen.add(fp)
            kept_items.append(line)
            entry = {
                "fp": fp,
                "turn": int(current_turn),
                "content": memory_entry_preview(line),
                "backfilled": True,
            }
            if fp in expired_fps:
                entry["rewoken"] = True
            sent_items.append(dict(entry))
            new_items.append(entry)
            backfilled_count += 1

    if kept_items:
        new_body = (f"{header}\n" if header else "") + "\n".join(kept_items) + detail_suffix
    elif detail_suffix:
        new_body = detail_suffix.lstrip("\n")
    else:
        new_body = None

    saved_chars = max(0, len(clean_body) - len(new_body or ""))
    return new_body, sent_items, new_items, deduped_count, backfilled_count, saved_chars


def merge_session_recalled_memories(
    prev_records: list[dict] | None,
    new_items: list[dict],
    *,
    max_records: int = RECALLED_MEMORY_MAX_RECORDS,
) -> list[dict]:
    """首次发送登记；滑窗唤醒的条目更新轮次并移到最新端。"""
    merged: dict[str, dict] = {}
    for records, allow_refresh in ((prev_records, False), (new_items, True)):
        for rec in records or ():
            if not isinstance(rec, dict):
                continue
            fp = str(rec.get("fp") or "").strip()
            content = str(rec.get("content") or "").strip()
            if not fp or not content:
                continue
            turn = int(rec.get("turn") or 1)
            if fp in merged:
                if not (allow_refresh and rec.get("rewoken") and turn > merged[fp]["turn"]):
                    continue
                del merged[fp]
            merged[fp] = {"fp": fp, "turn": turn, "content": content}

    ordered = list(merged.values())
    return ordered[-max_records:] if max_records > 0 else ordered


def extract_carried_memories(
    prev_records: list[dict] | None,
    *,
    current_turn: int,
    max_items: int = 24,
    dedup_window_turns: int | None = RECALLED_MEMORY_DEDUP_WINDOW_TURNS,
) -> list[dict]:
    """提取热会话前序轮次留下来的记忆，供日志展示（不含当前轮新召回）。"""
    carried: list[dict] = []
    for rec in prev_records or ():
        if not isinstance(rec, dict):
            continue
        turn = int(rec.get("turn") or 0)
        content = str(rec.get("content") or "").strip()
        if turn <= 0 or turn >= current_turn or not content:
            continue
        if recalled_memory_in_cooldown(rec, current_turn, dedup_window_turns):
            carried.append({"turn": turn, "content": content})
    if max_items > 0 and len(carried) > max_items:
        carried = carried[-max_items:]
    return carried


def current_turn_messages(messages: list) -> list:
    """取本轮用户发言所在的切片，忽略历史和旁路上下文。"""
    conv_msgs = [
        m
        for m in (messages or ())
        if isinstance(m, dict)
        and context_kind(m) not in (INSTRUCTION_KINDS | STATE_KINDS | DATA_KINDS | {CTX_TRANSCRIPT})
    ]
    if not conv_msgs:
        return []

    latest_start = None
    for idx in range(len(conv_msgs) - 1, -1, -1):
        if LATEST_MESSAGE_OPEN_TAG in str(conv_msgs[idx].get("content") or ""):
            latest_start = idx
            break

    if latest_start is not None:
        start_idx = latest_start
        for idx in range(latest_start - 1, -1, -1):
            msg = conv_msgs[idx]
            sender = str(msg.get("_timeline_sender") or "").strip().lower()
            if msg.get("role") == "user" and sender in ("user", ""):
                start_idx = idx
            else:
                break
        current_slice = conv_msgs[start_idx:]
    else:
        start_idx = len(conv_msgs)
        for idx in range(len(conv_msgs) - 1, -1, -1):
            msg = conv_msgs[idx]
            sender = str(msg.get("_timeline_sender") or "").strip().lower()
            if msg.get("role") == "user" and sender in ("user", ""):
                start_idx = idx
            else:
                break
        current_slice = conv_msgs[start_idx:]

    return current_slice


def has_media_in_current_turn(messages: list, *, collect_media_fn, include_audio: bool) -> bool:
    """判断当前一轮是否带图片（或音频），忽略历史旧附件。"""
    current_slice = current_turn_messages(messages)
    if not current_slice:
        return False
    if collect_media_fn(current_slice, "image/"):
        return True
    if include_audio and collect_media_fn(current_slice, "audio/"):
        return True
    return False
