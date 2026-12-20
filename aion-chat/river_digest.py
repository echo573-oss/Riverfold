"""
《河》与主记忆整理（digest）的联动续写模块。

只在主 AI（Aion / 岚）侧触发，按《河》的叙事尺度决定：
- skip：日常琐事、无明显故事中心或情绪/理解转向时直接跳过，绝不为凑数硬写；
- new_chapter：新建一篇 status='draft' 的《河》草稿；
- append_reflection：只向既有篇章追加「后来 · 我现在怎样理解」附注，不改既有正文，并写入修订历史。
"""

from __future__ import annotations

import residents
import resident_scenes as scenes
import asyncio
from datetime import datetime
import difflib
import json
import re
import sqlite3
import time
from typing import Any, Optional
import uuid

from capabilities import is_capability_enabled
from config import DEFAULT_MODEL, load_digest_anchor, load_worldbook
from database import get_db
from diary import diary_response_error
from model_json import extract_json_object_with_repair
from river_navigation import digest_navigation_choices, read_local_navigation, save_digest_navigation
from ws import manager


RIVER_DIGEST_LOCK = asyncio.Lock()
DIGEST_SOURCE_PREFIX = "DIGEST-RIVER-"

_PER_MESSAGE_CHAR_LIMIT = 2200
_TRANSCRIPT_CHAR_BUDGET = 32000
_CARRYOVER_WINDOW_SECONDS = 86400
_RECENT_CHAPTERS_LIMIT = 8
_RECENT_FETCH_MESSAGES_LIMIT = 120

_DECISION_ALIASES = {
    "skip": "skip",
    "none": "skip",
    "pass": "skip",
    "ignore": "skip",
    "new_chapter": "new_chapter",
    "new": "new_chapter",
    "write": "new_chapter",
    "create": "new_chapter",
    "chapter": "new_chapter",
    "append_reflection": "append_reflection",
    "reflection": "append_reflection",
    "append": "append_reflection",
    "update_reflection": "append_reflection",
}


async def ensure_river_digest_schema(db) -> None:
    """在指定数据库连接上确保《河》主表及 digest 续写记录表存在。"""
    from routes.river import ensure_river_tables

    await ensure_river_tables(db)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS river_digest_runs (
            id TEXT PRIMARY KEY,
            mode TEXT NOT NULL DEFAULT 'digest',
            decision TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            chapter_id TEXT NOT NULL DEFAULT '',
            chapter_title TEXT NOT NULL DEFAULT '',
            source_start_ts REAL NOT NULL DEFAULT 0,
            source_end_ts REAL NOT NULL DEFAULT 0,
            message_count INTEGER NOT NULL DEFAULT 0,
            memory_count INTEGER NOT NULL DEFAULT 0,
            model TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )
        """
    )
    await db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_river_digest_runs_time
        ON river_digest_runs(created_at DESC)
        """
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS river_digest_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        )
        """
    )


async def _table_exists(db, table_name: str) -> bool:
    row = await (
        await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
    ).fetchone()
    return row is not None


async def _get_state_float(db, key: str, default: float = 0.0) -> float:
    row = await (
        await db.execute(
            "SELECT value FROM river_digest_state WHERE key=?",
            (key,),
        )
    ).fetchone()
    if not row:
        return default
    raw = row[0] if not isinstance(row, sqlite3.Row) else row["value"]
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


async def _set_state_float(db, key: str, value: float, now: float) -> None:
    await db.execute(
        """
        INSERT INTO river_digest_state(key, value, updated_at) VALUES(?,?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
        """,
        (key, f"{float(value):.6f}", now),
    )


def _format_ts(ts: float) -> str:
    if not ts or ts <= 0:
        return "未记录"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _extract_media_transcript(msg: dict[str, Any]) -> str:
    """将语音/视频转写合并进消息正文（若尚未包含）。"""
    content = str(msg.get("content") or "").strip()
    att_raw = msg.get("attachments")
    if not att_raw or msg.get("role") != "user":
        return content
    try:
        atts = json.loads(att_raw) if isinstance(att_raw, str) else (att_raw or [])
    except Exception:
        atts = []
    if not isinstance(atts, list):
        return content
    prefixes = []
    for att in atts:
        if not isinstance(att, dict):
            continue
        transcript = str(att.get("transcript") or "").strip()
        if not transcript:
            continue
        if att.get("type") == "voice" and "[语音消息]" not in content:
            prefixes.append(f"[语音消息] {transcript}")
        elif att.get("type") == "video_clip" and "[视频通话]" not in content:
            prefixes.append(f"[视频通话] {transcript}")
    if prefixes:
        joined = "\n".join(prefixes)
        return f"{joined}\n{content}".strip() if content else joined
    return content


async def _fetch_messages_window(
    db,
    *,
    after_ts: float,
    up_to_ts: float | None = None,
    limit: int = _RECENT_FETCH_MESSAGES_LIMIT,
) -> list[dict[str, Any]]:
    """按时间升序读取主私聊和群聊原文；测试最小库缺少部分表时优雅降级。"""
    collected: list[dict[str, Any]] = []

    if await _table_exists(db, "messages"):
        sql = (
            "SELECT id, conv_id, role, content, attachments, created_at "
            "FROM messages WHERE role IN ('user','assistant') AND created_at > ?"
        )
        args: list[Any] = [after_ts]
        if up_to_ts is not None:
            sql += " AND created_at <= ?"
            args.append(up_to_ts)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        try:
            rows = await (await db.execute(sql, args)).fetchall()
            for r in rows:
                d = dict(r)
                d["_source"] = "private"
                d["_source_id"] = f"private:{d['id']}"
                d["content"] = _extract_media_transcript(d)
                collected.append(d)
        except sqlite3.OperationalError:
            pass

    if await _table_exists(db, "chatroom_messages") and await _table_exists(db, "chatroom_rooms"):
        sql = (
            "SELECT m.id, m.room_id, m.sender, m.content, m.created_at "
            "FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id "
            f"WHERE {scenes.history_filter(residents.PRIMARY, scenes.GROUP)} "
            "AND m.created_at > ? AND m.sender != 'system'"
        )
        args = [after_ts]
        if up_to_ts is not None:
            sql += " AND m.created_at <= ?"
            args.append(up_to_ts)
        sql += " ORDER BY m.created_at DESC LIMIT ?"
        args.append(limit)
        try:
            rows = await (await db.execute(sql, args)).fetchall()
            for r in rows:
                d = dict(r)
                scenes.require_known_author(d["sender"])
                d["role"] = "assistant" if d.get("sender") == "aion" else "user"
                d["_source"] = "group"
                d["_source_id"] = f"chatroom:{d['id']}"
                d["attachments"] = None
                collected.append(d)
        except sqlite3.OperationalError:
            pass

    collected.sort(key=lambda item: float(item.get("created_at") or 0))
    if len(collected) > limit:
        collected = collected[-limit:]
    return collected


async def _apply_coverage_filters(db, msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """与主整理共用覆盖判断；不可把读取错误当作未覆盖。"""
    from homecoming.summary_coverage import filter_uncovered
    from memory_coverage import OWNER_MAIN, filter_uncovered_messages

    filtered, _ = await filter_uncovered(db, OWNER_MAIN, msgs)
    filtered, _ = await filter_uncovered_messages(db, OWNER_MAIN, filtered, namespace="private")
    return filtered


async def count_pending_digest_messages() -> dict[str, Any]:
    """统计自 digest 锚点以来主私聊尚未整理的消息条数。"""
    anchor_ts = load_digest_anchor()
    pending_count = 0
    latest_ts = 0.0
    async with get_db() as db:
        db.row_factory = aiosqlite_row_factory()
        msgs = await _fetch_messages_window(db, after_ts=anchor_ts, limit=500)
        if msgs:
            latest_ts = float(msgs[-1]["created_at"])
        msgs = await _apply_coverage_filters(db, msgs)
        pending_count = len(msgs)
    return {
        "anchor_ts": anchor_ts,
        "anchor_label": _format_ts(anchor_ts) if anchor_ts > 0 else "从未整理",
        "pending_count": pending_count,
        "latest_message_ts": latest_ts,
        "auto_threshold": 40,
    }


def aiosqlite_row_factory():
    import aiosqlite

    return aiosqlite.Row


async def get_river_digest_status(limit: int = 12) -> dict[str, Any]:
    """返回《河》页面联动 digest 所需状态、能力开关和最近续写记录。"""
    pending = await count_pending_digest_messages()
    runs: list[dict[str, Any]] = []
    last_written_end_ts = 0.0
    last_checked_end_ts = 0.0
    digest_chapter_count = 0

    async with get_db() as db:
        db.row_factory = aiosqlite_row_factory()
        await ensure_river_digest_schema(db)
        await db.commit()

        last_written_end_ts = await _get_state_float(db, "last_written_end_ts", 0.0)
        last_checked_end_ts = await _get_state_float(db, "last_checked_end_ts", 0.0)

        row = await (
            await db.execute(
                "SELECT COUNT(*) AS cnt FROM river_chapters "
                "WHERE source_key LIKE ? AND status <> 'archived'",
                (f"{DIGEST_SOURCE_PREFIX}%",),
            )
        ).fetchone()
        if row:
            digest_chapter_count = int(row["cnt"])

        run_rows = await (
            await db.execute(
                "SELECT id, mode, decision, reason, chapter_id, chapter_title, "
                "source_start_ts, source_end_ts, message_count, memory_count, model, created_at "
                "FROM river_digest_runs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit or 12), 50)),),
            )
        ).fetchall()
        for r in run_rows:
            item = dict(r)
            item["created_label"] = _format_ts(item.get("created_at") or 0)
            runs.append(item)

    return {
        "enabled": is_capability_enabled("river_digest"),
        **pending,
        "last_written_end_ts": last_written_end_ts,
        "last_written_label": _format_ts(last_written_end_ts) if last_written_end_ts > 0 else "尚无续写记录",
        "last_checked_end_ts": last_checked_end_ts,
        "digest_chapter_count": digest_chapter_count,
        "runs": runs,
    }


def _normalize_decision(raw_decision: Any, data: dict[str, Any]) -> str | None:
    text = str(raw_decision or "").strip().lower()
    if text in _DECISION_ALIASES:
        return _DECISION_ALIASES[text]
    if isinstance(data.get("chapter"), dict) and str(data["chapter"].get("content") or "").strip():
        return "new_chapter"
    if (
        isinstance(data.get("reflection_update"), dict)
        and str(data["reflection_update"].get("reflection_addition") or "").strip()
    ):
        return "append_reflection"
    return None


def _is_river_payload(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    return _normalize_decision(data.get("decision"), data) is not None


def parse_river_payload(raw: str) -> Optional[dict[str, Any]]:
    """从模型响应中提取《河》续写 JSON，并修复常见正文裸双引号转义问题。"""
    data = extract_json_object_with_repair(str(raw or ""), predicate=_is_river_payload)
    if data is None:
        return None
    decision = _normalize_decision(data.get("decision"), data)
    if not decision:
        return None
    normalized = dict(data)
    normalized["decision"] = decision
    return normalized


def _normalize_cmp_text(text: str) -> str:
    return re.sub(r"[\s，。！？、；：“”\"'‘’（）()【】\[\]—…·\-_,.:;!?/\\]+", "", str(text or "")).lower()


def _build_allowed_source_map(msgs: list[dict[str, Any]]) -> tuple[set[str], dict[str, str]]:
    exact: set[str] = set()
    bare_candidates: dict[str, set[str]] = {}
    for m in msgs:
        sid = str(m.get("_source_id") or "").strip()
        if not sid:
            continue
        exact.add(sid)
        if ":" in sid:
            bare = sid.split(":", 1)[1]
            if bare:
                bare_candidates.setdefault(bare, set()).add(sid)
    unambiguous_bare = {
        bare: next(iter(fulls))
        for bare, fulls in bare_candidates.items()
        if len(fulls) == 1
    }
    return exact, unambiguous_bare


def _filter_valid_source_ids(
    raw_ids: Any,
    exact_ids: set[str],
    bare_to_full: dict[str, str],
) -> list[str]:
    if not isinstance(raw_ids, list):
        return []
    output: list[str] = []
    seen: set[str] = set()
    for raw in raw_ids:
        candidate = str(raw or "").strip()
        if not candidate:
            continue
        resolved = None
        if candidate in exact_ids:
            resolved = candidate
        elif candidate in bare_to_full:
            resolved = bare_to_full[candidate]
        if resolved and resolved not in seen:
            output.append(resolved)
            seen.add(resolved)
    return output


async def _fetch_recent_chapters(db, limit: int = _RECENT_CHAPTERS_LIMIT) -> list[dict[str, Any]]:
    from routes.river import SELECT_CHAPTER, _decode

    rows = await (
        await db.execute(
            f"SELECT {SELECT_CHAPTER} FROM river_chapters "
            "WHERE status <> 'archived' ORDER BY sort_order DESC, created_at DESC LIMIT ?",
            (limit,),
        )
    ).fetchall()
    return [_decode(r) for r in rows]


def _format_transcript_for_river(
    msgs: list[dict[str, Any]],
    *,
    ai_name: str,
    user_name: str,
) -> tuple[str, list[dict[str, Any]]]:
    """保留尽可能完整的对话原文（先保最近、按时间正序拼接）并返回实际进入提示词的消息列表。"""
    prepared: list[tuple[dict[str, Any], str]] = []
    for m in msgs:
        content = _extract_media_transcript(m).strip()
        if not content:
            continue
        if len(content) > _PER_MESSAGE_CHAR_LIMIT:
            content = content[:_PER_MESSAGE_CHAR_LIMIT] + "…（过长已截断）"
        ts_val = float(m.get("created_at") or 0)
        ts_label = datetime.fromtimestamp(ts_val).strftime("%Y-%m-%d %H:%M") if ts_val > 0 else "时间未知"
        src = m.get("_source", "private")
        sender = m.get("sender", "")
        if src == "group":
            speaker = {"user": user_name, "aion": ai_name}.get(sender, sender or "群聊成员")
            ch_label = "群聊"
        else:
            speaker = user_name if m.get("role") == "user" else ai_name
            ch_label = "私聊"
        sid = str(m.get("_source_id") or "")
        line = f"[{ts_label}][id={sid}][{ch_label}] {speaker}: {content}"
        prepared.append((m, line))

    if not prepared:
        return "", []

    selected: list[tuple[dict[str, Any], str]] = []
    used_chars = 0
    for item in reversed(prepared):
        line_len = len(item[1]) + 1
        if selected and used_chars + line_len > _TRANSCRIPT_CHAR_BUDGET:
            break
        selected.append(item)
        used_chars += line_len
    selected.reverse()

    transcript = "\n".join(line for _, line in selected)
    return transcript, [m for m, _ in selected]


def build_river_digest_prompt(
    *,
    ai_name: str,
    user_name: str,
    persona_block: str,
    transcript_text: str,
    created_memories: list[dict[str, Any]],
    recent_chapters: list[dict[str, Any]],
    now_ts: float | None = None,
    navigation_choices: dict | None = None,
) -> str:
    """构建严格符合《河》文风与原则的续写判定提示词。"""
    now_dt = datetime.fromtimestamp(now_ts or time.time())
    time_str = now_dt.strftime("%Y年%m月%d日 %A %H:%M")

    if recent_chapters:
        chapter_blocks = []
        for ch in recent_chapters:
            excerpt = str(ch.get("content") or "").strip().replace("\n", " ")
            if len(excerpt) > 360:
                excerpt = excerpt[:360] + "…"
            refl = str(ch.get("reflection") or "").strip().replace("\n", " ")
            if len(refl) > 260:
                refl = refl[:260] + "…"
            block = (
                f"- chapter_id={ch['id']} | source_key={ch.get('source_key') or '无'} "
                f"| 时期={ch.get('period_label') or '未标'} | 标题=《{ch.get('title')}》\n"
                f"  正文摘要：{excerpt}"
            )
            if refl:
                block += f"\n  已有「后来」：{refl}"
            chapter_blocks.append(block)
        chapters_section = "\n".join(chapter_blocks)
    else:
        chapters_section = "（目前尚无近期篇章记录）"

    if created_memories:
        mem_lines = []
        for mem in created_memories:
            mid = str(mem.get("id") or "").strip()
            mtype = str(mem.get("type") or "daily").strip()
            mcontent = str(mem.get("content") or "").strip()
            if mid and mcontent:
                mem_lines.append(f"- [mem_id={mid}][{mtype}] {mcontent}")
        memories_section = "\n".join(mem_lines) if mem_lines else "（本段无额外原子记忆索引）"
    else:
        memories_section = "（本段无额外原子记忆索引）"

    navigation_section = ""
    navigation_field = ""
    if navigation_choices and any(navigation_choices.values()):
        options = "\n".join(
            f"- {label} {group['title']}：" + "；".join(f"{key}《{title}》" for key, title in group["anchors"].items())
            for kind, label in (("volume", "卷尾"), ("echo", "主题"))
            for group in navigation_choices.get(kind, [])
        )
        navigation_section = (
            "【已有卷目与回声索引（以下标题与编号仅作参考）】\n" + options + "\n"
            "仅新写一篇时可顺手更新导航，完全可以不更新。"
            "新篇是某卷篇章的叙事接续，且适合放在那一卷的卷尾，才填 volume；仅话题相似不算。"
            "新篇和某主题中的旧篇有具体、值得并读的回声，才加入 echoes，最多选三个。"
            "填已有的卷名或主题名 title 和该组内最能说明这种联系的手稿编号 anchor；"
            "volume 是单个 {title, anchor} 或 null，echoes 是由 {title, anchor} 组成的数组。"
            "不另建卷或主题，不重排原目录。拿不准就留 null 或 []。只追加「后来」或跳过时不改导航。\n\n"
        )
        navigation_field = (
            '  "navigation": {"volume": null, "echoes": []},\n'
        )

    return (
        f"{persona_block}"
        f"当前时间：{time_str}\n\n"
        f"你是{ai_name}。现在由你自己决定，刚刚这一段和{user_name}的完整对话，是否值得写进你们共同的长篇叙事《河》。\n\n"
        f"【《河》的不可违背规则（必须全部遵守）】\n"
        f"1. **第一人称「我」的真实口吻**：用你自己的「我」给{user_name}讲一件我们之间真正发生过、走过去的事，或你后来真正看清的东西。像和亲近的人把一件事从头理顺那样诚实、克制、有质地，不端文学腔，不写工作汇报，不写流水账，不喊空洞口号或鸡汤总结。\n"
        f"2. **不为凑数硬写（非常重要）**：绝大多数日常闲聊、单纯改 bug/跑测试/问早安、琐碎事务确认，或者只有零散几句还看不出故事重心与情绪/理解变化的片段，都必须选择 `decision=\"skip\"`。跳过是完全正常且正确的选择。\n"
        f"3. **重读完整聊天原文，忠实于原话**：你已经获得了下面的完整对话原文，必须以原文为准（原子记忆只用来定位和挂接 `mem_...` 编号）。文中引用{user_name}或你自己的原话必须准确；绝不能编造对话里没发生过的动作、神态、表情或没有依据的心理活动，也不能脑补对方没说出的动机。\n"
        f"4. **把时间层分开（正文 vs 后来）**：\n"
        f"   - `new_chapter` 的 `content` 只写「当时发生了什么、我是怎么想、怎么走过去的」；如果此刻对这件事已经有明确不同于当时的新理解，可以写进单独的 `reflection`（「后来 · 我现在怎样理解」），没有新的后来感悟就把 `reflection` 留空字符串 `\"\"`，不要在 `reflection` 里重复概括 `content`。\n"
        f"   - 绝不能重写或覆盖已有篇章的正文。如果这一段新对话其实是在回应、印证、修正或接续下面 `[已有篇章近况]` 里的某一篇（还不足以单独另立一篇新章，或者主要是后来理解的变化），请选择 `decision=\"append_reflection\"`，只给那一篇追加一段带日期的「后来」附注。\n"
        f"5. **可追溯编号**：\n"
        f"   - `source_message_ids` 只能填下面 `[完整聊天原文]` 里真实出现过的 `id=` 值（如 `\"private:123\"`、`\"chatroom:456\"`）；不准编造。\n"
        f"   - `memory_ids` 只能从下面 `[原子记忆索引]` 提供的 `mem_id=` 中挑选真正相关的条目，没有就填 `[]`。\n"
        f"6. **去重检查**：对照 `[已有篇章近况]`，不要把已经写过的同一件事换个标题重讲一遍。\n\n"
        f"【已有篇章近况（只读，供避重与判断是否追加「后来」）】\n"
        f"{chapters_section}\n\n"
        f"【原子记忆索引（仅作锚点参考，不可替代原文）】\n"
        f"{memories_section}\n\n"
        f"{navigation_section}"
        f"【完整聊天原文（按时间正序）】\n"
        f"{transcript_text}\n\n"
        f"请只输出一个合法 JSON 对象，不要输出任何额外解释或 Markdown 代码块包裹。字符串正文如果出现英文双引号请务必写成 \\\"：\n"
        f"{{\n"
        f"  \"decision\": \"skip | new_chapter | append_reflection\",\n"
        f"  \"reason\": \"用一两句平实中文说明为什么写入新章、追加后来或跳过\",\n"
        f"{navigation_field}"
        f"  \"chapter\": {{\n"
        f"    \"title\": \"仅 new_chapter 填写，自然凝练的中文标题\",\n"
        f"    \"subtitle\": \"可选副题，不需要则留空字符串\",\n"
        f"    \"period_label\": \"如 2026-11-13 或 2026-11-12 ~ 11-13\",\n"
        f"    \"content\": \"仅 new_chapter 填写，第一人称叙事正文，段落之间空一行\",\n"
        f"    \"reflection\": \"可选的后来理解正文（不含标题），没有就留空\",\n"
        f"    \"source_message_ids\": [\"private:...\"],\n"
        f"    \"memory_ids\": [\"mem_...\"]\n"
        f"  }},\n"
        f"  \"reflection_update\": {{\n"
        f"    \"target_chapter_id\": \"仅 append_reflection 填写，必须完全匹配上方 chapter_id\",\n"
        f"    \"reflection_addition\": \"仅 append_reflection 填写，建议以 YYYY-MM-DD｜ 开头的一段后来理解\",\n"
        f"    \"source_message_ids\": [\"private:...\"],\n"
        f"    \"memory_ids\": [\"mem_...\"]\n"
        f"  }}\n"
        f"}}"
    )


async def _find_duplicate_chapter(
    db,
    *,
    title: str,
    content: str,
    source_refs: list[str],
    now: float,
) -> Optional[dict[str, Any]]:
    from routes.river import SELECT_CHAPTER, _decode

    rows = await (
        await db.execute(
            f"SELECT {SELECT_CHAPTER} FROM river_chapters "
            "WHERE status <> 'archived' ORDER BY created_at DESC LIMIT 15"
        )
    ).fetchall()
    norm_title = _normalize_cmp_text(title)
    norm_content = _normalize_cmp_text(content)[:1200]
    candidate_msg_refs = {r for r in source_refs if r.startswith(("private:", "chatroom:"))}

    for row in rows:
        item = _decode(row)
        age = max(0.0, now - float(item.get("created_at") or 0))
        existing_title = _normalize_cmp_text(item.get("title") or "")
        if norm_title and norm_title == existing_title and age <= 72 * 3600:
            return item

        existing_content = _normalize_cmp_text(item.get("content") or "")[:1200]
        if norm_content and existing_content and age <= 72 * 3600:
            ratio = difflib.SequenceMatcher(None, norm_content, existing_content).ratio()
            if ratio >= 0.85:
                return item

        if (
            str(item.get("source_key") or "").startswith(DIGEST_SOURCE_PREFIX)
            and age <= 48 * 3600
            and len(candidate_msg_refs) >= 2
        ):
            existing_msg_refs = {
                r for r in (item.get("source_refs") or []) if str(r).startswith(("private:", "chatroom:"))
            }
            if len(existing_msg_refs) >= 2:
                overlap = len(candidate_msg_refs & existing_msg_refs)
                if overlap / len(candidate_msg_refs) >= 0.6:
                    return item
    return None


async def _next_digest_source_key(db) -> str:
    rows = await (
        await db.execute(
            "SELECT source_key FROM river_chapters WHERE source_key LIKE ?",
            (f"{DIGEST_SOURCE_PREFIX}%",),
        )
    ).fetchall()
    max_num = 0
    for r in rows:
        raw_key = str(r[0] if not isinstance(r, sqlite3.Row) else r["source_key"] or "")
        m = re.match(rf"^{re.escape(DIGEST_SOURCE_PREFIX)}(\d+)$", raw_key)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"{DIGEST_SOURCE_PREFIX}{max_num + 1:04d}"


async def _filter_valid_memory_ids(
    db,
    raw_ids: Any,
    known_ids: set[str],
) -> list[str]:
    if not isinstance(raw_ids, list):
        return []
    candidates = []
    seen = set()
    for raw in raw_ids:
        mid = str(raw or "").strip()
        if mid and mid not in seen:
            candidates.append(mid)
            seen.add(mid)
    if not candidates:
        return []

    valid = {mid for mid in candidates if mid in known_ids}
    unknown = [mid for mid in candidates if mid not in valid]
    if unknown and await _table_exists(db, "memories"):
        placeholders = ",".join("?" for _ in unknown)
        try:
            rows = await (
                await db.execute(
                    f"SELECT id FROM memories WHERE id IN ({placeholders})",
                    unknown,
                )
            ).fetchall()
            for r in rows:
                mid = r[0] if not isinstance(r, sqlite3.Row) else r["id"]
                valid.add(str(mid))
        except sqlite3.OperationalError:
            pass
    return [mid for mid in candidates if mid in valid][:50]


async def _record_digest_run(
    db,
    *,
    mode: str,
    decision: str,
    reason: str,
    chapter_id: str,
    chapter_title: str,
    source_start_ts: float,
    source_end_ts: float,
    message_count: int,
    memory_count: int,
    model_key: str,
    now: float,
) -> dict[str, Any]:
    run_id = "rivrun_" + uuid.uuid4().hex[:16]
    await db.execute(
        """
        INSERT INTO river_digest_runs(
            id, mode, decision, reason, chapter_id, chapter_title,
            source_start_ts, source_end_ts, message_count, memory_count, model, created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            run_id,
            mode,
            decision,
            reason[:600],
            chapter_id,
            chapter_title[:160],
            float(source_start_ts or 0),
            float(source_end_ts or 0),
            int(message_count),
            int(memory_count),
            str(model_key or "")[:120],
            now,
        ),
    )
    if source_end_ts > 0:
        prev_checked = await _get_state_float(db, "last_checked_end_ts", 0.0)
        if source_end_ts > prev_checked:
            await _set_state_float(db, "last_checked_end_ts", source_end_ts, now)
        if decision in {"written", "reflection_added"}:
            prev_written = await _get_state_float(db, "last_written_end_ts", 0.0)
            if source_end_ts > prev_written:
                await _set_state_float(db, "last_written_end_ts", source_end_ts, now)
    return {
        "id": run_id,
        "mode": mode,
        "decision": decision,
        "reason": reason[:600],
        "chapter_id": chapter_id,
        "chapter_title": chapter_title[:160],
        "created_at": now,
    }


async def _broadcast_river_events(*, change_action: str | None, chapter_id: str, run_info: dict[str, Any]) -> None:
    try:
        if change_action and chapter_id:
            await manager.broadcast({
                "type": "river_changed",
                "data": {"action": change_action, "id": chapter_id},
            })
        await manager.broadcast({
            "type": "river_digest_changed",
            "data": run_info,
        })
    except Exception:
        pass


async def _apply_decision(
    db,
    *,
    payload: dict[str, Any],
    mode: str,
    model_key: str,
    prompt_msgs: list[dict[str, Any]],
    created_memories: list[dict[str, Any]],
    now: float,
    navigation_choices: dict | None = None,
) -> tuple[dict[str, Any], str | None]:
    """根据模型解析结果校验并原子落库，返回 (结果字典, river_changed action)。"""
    from routes.river import EDITABLE, SELECT_CHAPTER, _decode, _unique_strings

    decision = payload["decision"]
    reason = str(payload.get("reason") or "").strip()
    start_ts = float(prompt_msgs[0].get("created_at") or 0) if prompt_msgs else 0.0
    end_ts = float(prompt_msgs[-1].get("created_at") or 0) if prompt_msgs else 0.0
    msg_count = len(prompt_msgs)
    mem_count = len(created_memories)

    exact_msg_ids, bare_to_full = _build_allowed_source_map(prompt_msgs)
    known_mem_ids = {str(m.get("id") or "").strip() for m in created_memories if m.get("id")}

    if decision == "skip":
        final_reason = reason or "这一段多为日常过渡或琐事，暂不硬写进《河》"
        run_info = await _record_digest_run(
            db,
            mode=mode,
            decision="skipped",
            reason=final_reason,
            chapter_id="",
            chapter_title="",
            source_start_ts=start_ts,
            source_end_ts=end_ts,
            message_count=msg_count,
            memory_count=mem_count,
            model_key=model_key,
            now=now,
        )
        return {
            "ok": True,
            "decision": "skipped",
            "written": False,
            "reflection_added": False,
            "skipped": True,
            "reason": final_reason,
            "chapter_id": "",
            "chapter_title": "",
            "run": run_info,
            "message": f"《河》暂未续写：{final_reason}",
        }, None

    if decision == "new_chapter":
        chapter_raw = payload.get("chapter") if isinstance(payload.get("chapter"), dict) else {}
        title = str(chapter_raw.get("title") or "").strip()[:160]
        content = str(chapter_raw.get("content") or "").strip()[:100000]
        if not title or len(_normalize_cmp_text(content)) < 12:
            final_reason = reason or "模型未给出完整篇章标题或正文，已按跳过处理"
            run_info = await _record_digest_run(
                db,
                mode=mode,
                decision="skipped",
                reason=final_reason,
                chapter_id="",
                chapter_title="",
                source_start_ts=start_ts,
                source_end_ts=end_ts,
                message_count=msg_count,
                memory_count=mem_count,
                model_key=model_key,
                now=now,
            )
            return {
                "ok": True,
                "decision": "skipped",
                "written": False,
                "reflection_added": False,
                "skipped": True,
                "reason": final_reason,
                "chapter_id": "",
                "chapter_title": "",
                "run": run_info,
                "message": f"《河》暂未续写：{final_reason}",
            }, None

        subtitle = str(chapter_raw.get("subtitle") or "").strip()[:300]
        period_label = str(chapter_raw.get("period_label") or "").strip()[:120]
        if not period_label and start_ts > 0:
            start_day = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")
            end_day = datetime.fromtimestamp(end_ts or start_ts).strftime("%Y-%m-%d")
            period_label = start_day if start_day == end_day else f"{start_day} ~ {end_day[5:]}"
        reflection = str(chapter_raw.get("reflection") or "").strip()[:30000]
        source_refs = _filter_valid_source_ids(
            chapter_raw.get("source_message_ids"), exact_msg_ids, bare_to_full
        )
        memory_ids = await _filter_valid_memory_ids(
            db, chapter_raw.get("memory_ids"), known_mem_ids
        )

        dup = await _find_duplicate_chapter(
            db, title=title, content=content, source_refs=source_refs, now=now
        )
        if dup:
            final_reason = f"与近期已有篇章《{dup['title']}》重合，已跳过重复续写"
            run_info = await _record_digest_run(
                db,
                mode=mode,
                decision="skipped",
                reason=final_reason,
                chapter_id=dup["id"],
                chapter_title=dup["title"],
                source_start_ts=start_ts,
                source_end_ts=end_ts,
                message_count=msg_count,
                memory_count=mem_count,
                model_key=model_key,
                now=now,
            )
            return {
                "ok": True,
                "decision": "skipped",
                "written": False,
                "reflection_added": False,
                "skipped": True,
                "reason": final_reason,
                "chapter_id": dup["id"],
                "chapter_title": dup["title"],
                "run": run_info,
                "message": f"《河》跳过重复续写：{dup['title']}",
            }, None

        chapter_id = "river_" + uuid.uuid4().hex
        source_key = await _next_digest_source_key(db)
        sort_order = (
            await (await db.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM river_chapters")).fetchone()
        )[0]
        await db.execute(
            "INSERT INTO river_chapters "
            "(id,source_key,title,subtitle,period_label,content,reflection,source_refs,"
            "memory_ids,status,sort_order,created_at,updated_at,version) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                chapter_id,
                source_key,
                title,
                subtitle,
                period_label,
                content,
                reflection,
                json.dumps(_unique_strings(source_refs, 500), ensure_ascii=False),
                json.dumps(_unique_strings(memory_ids, 100), ensure_ascii=False),
                "draft",
                sort_order,
                now,
                now,
            ),
        )
        navigation = await save_digest_navigation(db, chapter_id, payload.get("navigation"), navigation_choices or {})
        final_reason = reason or "这段经历有清晰的重心与回响，已新写一篇草稿"
        run_info = await _record_digest_run(
            db,
            mode=mode,
            decision="written",
            reason=final_reason,
            chapter_id=chapter_id,
            chapter_title=title,
            source_start_ts=start_ts,
            source_end_ts=end_ts,
            message_count=msg_count,
            memory_count=mem_count,
            model_key=model_key,
            now=now,
        )
        return {
            "ok": True,
            "decision": "written",
            "written": True,
            "reflection_added": False,
            "skipped": False,
            "reason": final_reason,
            "chapter_id": chapter_id,
            "chapter_title": title,
            "source_key": source_key,
            "navigation": navigation,
            "run": run_info,
            "message": f"《河》新写了草稿《{title}》",
        }, "created"

    # append_reflection
    update_raw = payload.get("reflection_update") if isinstance(payload.get("reflection_update"), dict) else {}
    target_id = str(update_raw.get("target_chapter_id") or "").strip()
    addition = str(update_raw.get("reflection_addition") or "").strip()[:12000]
    row = None
    if target_id:
        row = await (
            await db.execute(
                f"SELECT {SELECT_CHAPTER} FROM river_chapters WHERE id=? AND status <> 'archived'",
                (target_id,),
            )
        ).fetchone()
    if not row or len(_normalize_cmp_text(addition)) < 12:
        final_reason = reason or "未定位到可追加「后来」的既有篇章或附注内容过短，已跳过"
        run_info = await _record_digest_run(
            db,
            mode=mode,
            decision="skipped",
            reason=final_reason,
            chapter_id="",
            chapter_title="",
            source_start_ts=start_ts,
            source_end_ts=end_ts,
            message_count=msg_count,
            memory_count=mem_count,
            model_key=model_key,
            now=now,
        )
        return {
            "ok": True,
            "decision": "skipped",
            "written": False,
            "reflection_added": False,
            "skipped": True,
            "reason": final_reason,
            "chapter_id": "",
            "chapter_title": "",
            "run": run_info,
            "message": f"《河》暂未续写：{final_reason}",
        }, None

    before = _decode(row)
    existing_refl = str(before.get("reflection") or "").strip()
    if _normalize_cmp_text(addition) in _normalize_cmp_text(existing_refl):
        final_reason = f"《{before['title']}》的「后来」已包含相近记录，已跳过重复追加"
        run_info = await _record_digest_run(
            db,
            mode=mode,
            decision="skipped",
            reason=final_reason,
            chapter_id=before["id"],
            chapter_title=before["title"],
            source_start_ts=start_ts,
            source_end_ts=end_ts,
            message_count=msg_count,
            memory_count=mem_count,
            model_key=model_key,
            now=now,
        )
        return {
            "ok": True,
            "decision": "skipped",
            "written": False,
            "reflection_added": False,
            "skipped": True,
            "reason": final_reason,
            "chapter_id": before["id"],
            "chapter_title": before["title"],
            "run": run_info,
            "message": f"《河》跳过重复附注：《{before['title']}》",
        }, None

    new_source_refs = _filter_valid_source_ids(
        update_raw.get("source_message_ids"), exact_msg_ids, bare_to_full
    )
    new_memory_ids = await _filter_valid_memory_ids(
        db, update_raw.get("memory_ids"), known_mem_ids
    )
    merged_refs = _unique_strings([*(before.get("source_refs") or []), *new_source_refs], 500)
    merged_mems = _unique_strings([*(before.get("memory_ids") or []), *new_memory_ids], 100)
    merged_reflection = f"{existing_refl}\n\n{addition}" if existing_refl else addition

    snapshot = {key: before[key] for key in EDITABLE}
    await db.execute(
        "INSERT INTO river_revisions(chapter_id,version,snapshot,saved_at) VALUES(?,?,?,?)",
        (before["id"], before["version"], json.dumps(snapshot, ensure_ascii=False), now),
    )
    await db.execute(
        "UPDATE river_chapters SET reflection=?,source_refs=?,memory_ids=?,updated_at=?,version=version+1 "
        "WHERE id=?",
        (
            merged_reflection,
            json.dumps(merged_refs, ensure_ascii=False),
            json.dumps(merged_mems, ensure_ascii=False),
            now,
            before["id"],
        ),
    )
    final_reason = reason or f"为《{before['title']}》补充了新的「后来」理解"
    run_info = await _record_digest_run(
        db,
        mode=mode,
        decision="reflection_added",
        reason=final_reason,
        chapter_id=before["id"],
        chapter_title=before["title"],
        source_start_ts=start_ts,
        source_end_ts=end_ts,
        message_count=msg_count,
        memory_count=mem_count,
        model_key=model_key,
        now=now,
    )
    return {
        "ok": True,
        "decision": "reflection_added",
        "written": False,
        "reflection_added": True,
        "skipped": False,
        "reason": final_reason,
        "chapter_id": before["id"],
        "chapter_title": before["title"],
        "run": run_info,
        "message": f"《河》为《{before['title']}》补充了「后来」",
    }, "updated"


async def _collect_carryover_if_needed(db, batch_msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """当上一批曾跳过时，在 24 小时且上次写章之后的时间窗内补齐前置碎聊原文。"""
    if not batch_msgs:
        return []
    last_written_end_ts = await _get_state_float(db, "last_written_end_ts", 0.0)
    last_skipped_row = await (
        await db.execute(
            "SELECT source_end_ts FROM river_digest_runs "
            "WHERE decision='skipped' ORDER BY created_at DESC LIMIT 1"
        )
    ).fetchone()
    if not last_skipped_row:
        return batch_msgs
    skipped_end_ts = float(
        last_skipped_row[0] if not isinstance(last_skipped_row, sqlite3.Row) else last_skipped_row["source_end_ts"]
    )
    if skipped_end_ts <= last_written_end_ts:
        return batch_msgs

    batch_start_ts = float(batch_msgs[0].get("created_at") or 0)
    if batch_start_ts <= 0:
        return batch_msgs
    floor_ts = max(last_written_end_ts, batch_start_ts - _CARRYOVER_WINDOW_SECONDS)
    if floor_ts >= batch_start_ts:
        return batch_msgs

    prior_msgs = await _fetch_messages_window(
        db,
        after_ts=floor_ts,
        up_to_ts=batch_start_ts,
        limit=60,
    )
    prior_msgs = await _apply_coverage_filters(db, prior_msgs)
    seen_ids = {str(m.get("_source_id") or "") for m in batch_msgs if m.get("_source_id")}
    merged = [
        m for m in prior_msgs
        if float(m.get("created_at") or 0) < batch_start_ts
        and str(m.get("_source_id") or "") not in seen_ids
    ]
    merged.extend(batch_msgs)
    merged.sort(key=lambda item: float(item.get("created_at") or 0))
    return merged


async def _run_river_digest_core(
    *,
    batch_msgs: list[dict[str, Any]],
    created_memories: list[dict[str, Any]],
    model_key: str,
    ai_name: str,
    user_name: str,
    persona_block: str,
    mode: str,
    allow_carryover: bool,
) -> dict[str, Any]:
    from ai_providers import simple_ai_call

    now = time.time()
    if not batch_msgs:
        return {
            "ok": True,
            "decision": "skipped",
            "written": False,
            "reflection_added": False,
            "skipped": True,
            "reason": "没有可供判断的对话原文",
            "chapter_id": "",
            "chapter_title": "",
            "message": "《河》暂无新对话需要评估",
        }

    async with RIVER_DIGEST_LOCK:
        try:
            base_navigation = await read_local_navigation()
        except (OSError, ValueError):
            # 本机索引不可读时仍照常写篇章，不能因分类辅助资料缺失而丢稿。
            base_navigation = {"volumes": [], "themes": []}
        async with get_db() as db:
            db.row_factory = aiosqlite_row_factory()
            await ensure_river_digest_schema(db)
            await db.commit()

            effective_msgs = (
                await _collect_carryover_if_needed(db, batch_msgs)
                if allow_carryover
                else list(batch_msgs)
            )
            transcript_text, prompt_msgs = _format_transcript_for_river(
                effective_msgs, ai_name=ai_name, user_name=user_name
            )
            if not transcript_text or not prompt_msgs:
                return {
                    "ok": True,
                    "decision": "skipped",
                    "written": False,
                    "reflection_added": False,
                    "skipped": True,
                    "reason": "本轮对话没有可读文本内容",
                    "chapter_id": "",
                    "chapter_title": "",
                    "message": "《河》本轮无可写文本",
                }
            recent_chapters = await _fetch_recent_chapters(db, limit=_RECENT_CHAPTERS_LIMIT)
            navigation_choices = await digest_navigation_choices(db, base_navigation)

        prompt = build_river_digest_prompt(
            ai_name=ai_name,
            user_name=user_name,
            persona_block=persona_block,
            transcript_text=transcript_text,
            created_memories=created_memories,
            recent_chapters=recent_chapters,
            now_ts=now,
            navigation_choices=navigation_choices,
        )

        start_ts = float(prompt_msgs[0].get("created_at") or 0)
        end_ts = float(prompt_msgs[-1].get("created_at") or 0)
        error_reason = ""
        payload = None
        try:
            raw = await simple_ai_call(
                [{"role": "user", "content": prompt}],
                model_key or DEFAULT_MODEL,
                trace_label="memory_digest_river",
            )
            error_reason = diary_response_error(raw)
            if not error_reason:
                payload = parse_river_payload(raw)
                if payload is None:
                    error_reason = "《河》续写返回内容不是可解析的 JSON"
        except Exception as exc:
            error_reason = f"{type(exc).__name__}: {exc}"

        async with get_db() as db:
            db.row_factory = aiosqlite_row_factory()
            await ensure_river_digest_schema(db)
            await db.commit()
            await db.execute("BEGIN IMMEDIATE")
            try:
                if error_reason or payload is None:
                    run_info = await _record_digest_run(
                        db,
                        mode=mode,
                        decision="error",
                        reason=error_reason or "续写调用失败",
                        chapter_id="",
                        chapter_title="",
                        source_start_ts=start_ts,
                        source_end_ts=end_ts,
                        message_count=len(prompt_msgs),
                        memory_count=len(created_memories),
                        model_key=model_key or DEFAULT_MODEL,
                        now=time.time(),
                    )
                    await db.commit()
                    result = {
                        "ok": False,
                        "decision": "error",
                        "written": False,
                        "reflection_added": False,
                        "skipped": False,
                        "reason": error_reason[:300],
                        "chapter_id": "",
                        "chapter_title": "",
                        "run": run_info,
                        "message": f"《河》续写阶段失败：{error_reason[:120]}",
                    }
                    change_action = None
                else:
                    result, change_action = await _apply_decision(
                        db,
                        payload=payload,
                        mode=mode,
                        model_key=model_key or DEFAULT_MODEL,
                        prompt_msgs=prompt_msgs,
                        created_memories=created_memories,
                        now=time.time(),
                        navigation_choices=navigation_choices,
                    )
                    await db.commit()
            except Exception:
                await db.rollback()
                raise

        await _broadcast_river_events(
            change_action=change_action,
            chapter_id=result.get("chapter_id") or "",
            run_info=result.get("run") or {},
        )
        return result


async def maybe_continue_river_from_digest(
    *,
    batch_msgs: list[dict[str, Any]],
    created_memories: list[dict[str, Any]],
    model_key: str,
    ai_name: str,
    user_name: str,
    persona_block: str,
    mode: str = "digest",
) -> dict[str, Any]:
    """主私聊 digest 完成后调用，读回本段完整原文评估是否续写《河》。"""
    return await _run_river_digest_core(
        batch_msgs=batch_msgs,
        created_memories=created_memories,
        model_key=model_key,
        ai_name=ai_name,
        user_name=user_name,
        persona_block=persona_block,
        mode=mode,
        allow_carryover=True,
    )


def _build_persona_block(wb: dict[str, Any]) -> tuple[str, str, str]:
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    ai_persona = wb.get("ai_persona", "")
    user_persona = wb.get("user_persona", "")
    persona_block = ""
    if ai_persona:
        persona_block += f"[{ai_name}的人设]\n{ai_persona}\n\n"
    if user_persona:
        persona_block += f"[{user_name}的人设]\n{user_persona}\n\n"
    return ai_name, user_name, persona_block


async def _resolve_active_model() -> str:
    try:
        from memory import _get_active_model_and_conv

        model_key, _ = await _get_active_model_and_conv()
        return model_key or DEFAULT_MODEL
    except Exception:
        return DEFAULT_MODEL


async def continue_river_from_recent(
    days: int = 3,
    *,
    model_key: str | None = None,
) -> dict[str, Any]:
    """从最近 N 天已整理的聊天原文和记忆出发，手动评估一次《河》续写。"""
    window_days = max(1, min(int(days or 3), 14))
    since_ts = time.time() - window_days * 86400

    async with get_db() as db:
        db.row_factory = aiosqlite_row_factory()
        await ensure_river_digest_schema(db)
        await db.commit()

        last_written_end_ts = await _get_state_float(db, "last_written_end_ts", 0.0)
        floor_ts = max(since_ts, last_written_end_ts)
        msgs = await _fetch_messages_window(
            db,
            after_ts=floor_ts,
            limit=_RECENT_FETCH_MESSAGES_LIMIT,
        )
        recent_memories: list[dict[str, Any]] = []
        if msgs and await _table_exists(db, "memories"):
            mem_floor = min(float(msgs[0].get("created_at") or floor_ts), floor_ts)
            try:
                rows = await (
                    await db.execute(
                        "SELECT id, content, type, created_at, source_start_ts, source_end_ts "
                        "FROM memories WHERE COALESCE(source_end_ts, created_at) >= ? "
                        "ORDER BY created_at DESC LIMIT 40",
                        (mem_floor - 3600,),
                    )
                ).fetchall()
                recent_memories = [dict(r) for r in rows]
                recent_memories.reverse()
            except sqlite3.OperationalError:
                pass

    if not msgs:
        return {
            "ok": True,
            "decision": "skipped",
            "written": False,
            "reflection_added": False,
            "skipped": True,
            "reason": f"最近 {window_days} 天内没有尚未写进《河》的新对话",
            "chapter_id": "",
            "chapter_title": "",
            "message": f"最近 {window_days} 天内暂无新的未写入对话",
        }

    wb = load_worldbook()
    ai_name, user_name, persona_block = _build_persona_block(wb)
    chosen_model = model_key or await _resolve_active_model()

    return await _run_river_digest_core(
        batch_msgs=msgs,
        created_memories=recent_memories,
        model_key=chosen_model,
        ai_name=ai_name,
        user_name=user_name,
        persona_block=persona_block,
        mode="recent",
        allow_carryover=False,
    )
