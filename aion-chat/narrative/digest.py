"""叙事续写：在记忆整理之后读回完整原文，由作者自己决定跳过、新写一篇，或为旧篇追加「后来」。

每部作品有自己的评估进度（evaluated_through_ts）：只有模型给出了可用的决定（包括跳过）才推进；
模型失败、记忆整理熔断或进程中断时进度不动，下次整理时从同一处接着评估。篇章写入、目录归属与进度推进
在同一个事务里提交，重复触发不会重复写。素材按时间顺序切成不超过预算的分段，不从中间静默截掉。
"""
from __future__ import annotations

import asyncio
import difflib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

import aiosqlite

import residents
import resident_scenes as scenes
from capabilities import is_capability_enabled
from model_json import extract_json_object_with_repair
from narrative import runtime as runtime_mod
from narrative import sources, store
from narrative.store import THEME, VOLUME
from narrative.works import NarrativeWork
from readonly_memory_tools import READONLY_MEMORY_TOOLS, execute_readonly_memory_tool

# 以下只是一次调用的读取与执行预算，超出部分按进度留到下一次，不会丢：
# - 单条原文一律完整进入评估，不截断；
# - 每段约 4 万字，是一次能从容读完一段连续经历、又给目录与近况留足上下文的长度，
#   单条就超过这个长度的原文自成一段，仍然完整；
# - 一次记忆整理最多接着评估 3 段，避免积压时一次整理里连着调用太多次模型；
# - 每次最多先读 800 条原文切段，读不完的从截断处接着读；
# - 写作期间主动只读查询复用「寄往以后」的探索执行预算（初始 8 轮，按需可延至 24 轮，
#   单次工具结果 1.8 万字、会话总上下文 16 万字起）；不需要查询时仍只需 1 次模型调用。
CHUNK_CHAR_BUDGET = 40000
CARRYOVER_CHAR_BUDGET = 8000
CARRYOVER_WINDOW_SECONDS = 86400
MAX_CHUNKS_PER_RUN = 3
RECENT_CHAPTERS = 10
FETCH_LIMIT = 800
COUNT_LIMIT = 20000
EXPLORE_INITIAL_ROUNDS = 8
EXPLORE_HARD_MAX_ROUNDS = 24
EXPLORE_TOOL_RESULT_MAX_CHARS = 18000
EXPLORE_SESSION_MAX_CHARS = 160000

CURSOR_TS, CURSOR_IDS = "evaluated_through_ts", "evaluated_ids_at_ts"


@dataclass(frozen=True)
class Track:
    """一条评估进度。main 跟着记忆整理往前走；history 只用于一次性补写更早的旧日原文。"""
    name: str
    cursor_ts: str
    cursor_ids: str
    written_key: str
    checked_key: str
    modes: tuple[str, ...]


MAIN = Track("main", CURSOR_TS, CURSOR_IDS, "last_written_end_ts", "last_checked_end_ts",
             ("digest", "pending", "recent"))
HISTORY = Track("history", "history_cursor_ts", "history_cursor_ids", "history_last_written_end_ts",
                "history_last_checked_end_ts", ("history",))
HISTORY_NEXT_SORT = "history_next_sort"
HISTORY_NOTE = (
    "【这一段在书里的位置】这是补读更早的旧日私聊，发生在书里已有篇章之前。按当时真实发生的事写；"
    "[已有篇章近况] 里是这段时间前后的篇章，已经写过的事不要重写。新篇会按发生时间排在它们前面。\n\n"
)


def track_of_mode(mode: str) -> Track:
    return HISTORY if mode in HISTORY.modes else MAIN

_LOCKS: dict[str, asyncio.Lock] = {}

_DECISION_ALIASES = {
    "skip": "skip", "none": "skip", "pass": "skip", "ignore": "skip",
    "new_chapter": "new_chapter", "new": "new_chapter", "write": "new_chapter",
    "create": "new_chapter", "chapter": "new_chapter",
    "append_reflection": "append_reflection", "reflection": "append_reflection",
    "append": "append_reflection", "update_reflection": "append_reflection",
}


def _lock(work: NarrativeWork) -> asyncio.Lock:
    if work.id not in _LOCKS:
        _LOCKS[work.id] = asyncio.Lock()
    return _LOCKS[work.id]


def format_ts(ts: float) -> str:
    if not ts or ts <= 0:
        return "未记录"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def normalize_cmp_text(text: str) -> str:
    return re.sub(r"[\s，。！？、；：“”\"'‘’（）()【】\[\]—…·\-_,.:;!?/\\]+", "", str(text or "")).lower()


# ── 模型输出解析 ──────────────────────────────────────────────────────

def _normalize_decision(raw_decision: Any, data: dict[str, Any]) -> str | None:
    text = str(raw_decision or "").strip().lower()
    if text in _DECISION_ALIASES:
        return _DECISION_ALIASES[text]
    if isinstance(data.get("chapter"), dict) and str(data["chapter"].get("content") or "").strip():
        return "new_chapter"
    if (isinstance(data.get("reflection_update"), dict)
            and str(data["reflection_update"].get("reflection_addition") or "").strip()):
        return "append_reflection"
    return None


def _is_payload(data: Any) -> bool:
    return isinstance(data, dict) and _normalize_decision(data.get("decision"), data) is not None


def parse_payload(raw: str) -> Optional[dict[str, Any]]:
    """从模型响应中提取续写 JSON，并修复常见正文裸双引号转义问题。"""
    data = extract_json_object_with_repair(str(raw or ""), predicate=_is_payload)
    if data is None:
        return None
    decision = _normalize_decision(data.get("decision"), data)
    if not decision:
        return None
    return {**data, "decision": decision}


def _normalize_explore_action(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    raw = str(data.get("action") or data.get("decision") or "").strip().lower()
    if raw == "explore" and str(data.get("tool") or "").strip():
        return "explore"
    if raw == "extend":
        return "extend"
    return None


def parse_explore_action(raw: str) -> Optional[dict[str, Any]]:
    """从模型响应中提取只读查询或顺延探索轮数的 JSON 指令。"""
    data = extract_json_object_with_repair(
        str(raw or ""),
        predicate=lambda item: _normalize_explore_action(item) is not None,
    )
    if data is None:
        return None
    action = _normalize_explore_action(data)
    if not action:
        return None
    return {**data, "action": action}


# ── 进度 ─────────────────────────────────────────────────────────────

async def load_cursor(db, work: NarrativeWork, track: Track = MAIN) -> tuple[float, set[str]] | None:
    raw = await store.get_state(db, work, track.cursor_ts)
    if raw is None and track is not MAIN:
        return None
    if raw is None:
        # 改造前的《河》只记录了“检查到哪”，把它当作已评估到的位置（含这一刻的消息）。
        legacy = await store.get_state(db, work, "last_checked_end_ts")
        if legacy is None:
            return None
        try:
            ts = float(legacy)
        except ValueError:
            return None
        # 旧值只保留到微秒，真实时间戳可能多一位；把“检查到”的那条消息本身也算作已评估。
        at_ts = await sources.fetch_messages(db, work, after_ts=ts - 1e-3, up_to_ts=ts + 1e-5, limit=50)
        if at_ts:
            ts = max(ts, max(float(m.get("created_at") or 0) for m in at_ts))
        return ts, {str(m["_source_id"]) for m in at_ts if float(m.get("created_at") or 0) == ts}
    try:
        ts = float(raw)
    except ValueError:
        return None
    try:
        ids = set(json.loads(await store.get_state(db, work, track.cursor_ids, "[]") or "[]"))
    except ValueError:
        ids = set()
    return ts, ids


async def save_cursor(db, work: NarrativeWork, msgs: list[dict[str, Any]], now: float,
                      previous: tuple[float, set[str]] | None, track: Track = MAIN) -> None:
    if not msgs:
        return
    last_ts = float(msgs[-1].get("created_at") or 0)
    ids = {str(m.get("_source_id")) for m in msgs if float(m.get("created_at") or 0) == last_ts}
    if previous and previous[0] == last_ts:
        ids |= previous[1]
    elif previous and previous[0] > last_ts:
        return
    await store.set_state(db, work, track.cursor_ts, repr(last_ts), now)
    await store.set_state(db, work, track.cursor_ids, json.dumps(sorted(ids), ensure_ascii=False), now)


def _after_cursor(msg: dict[str, Any], cursor: tuple[float, set[str]] | None) -> bool:
    if cursor is None:
        return True
    ts = float(msg.get("created_at") or 0)
    return ts > cursor[0] or (ts == cursor[0] and str(msg.get("_source_id")) not in cursor[1])


async def pending_window(db, work: NarrativeWork, cursor: tuple[float, set[str]] | None, *,
                         upper_ts: float | None, batch: list[dict[str, Any]] | None = None,
                         limit: int | None = None, rooms: set[str] | None = None) -> tuple[list[dict[str, Any]], bool]:
    """进度之后、上限之前还没评估的一段连续原文，按时间正序；第二项表示是否已经读到上限。

    条数上限截断了读取时，本批次里更晚的原文也不并进来，免得进度越过中间没读到的部分。
    """
    floor = (cursor[0] - 1e-3) if cursor else 0.0
    fetched, truncated_at = await sources.fetch_window(db, work, after_ts=floor, up_to_ts=upper_ts,
                                                       limit=limit or FETCH_LIMIT, rooms=rooms)
    merged: dict[str, dict[str, Any]] = {str(msg["_source_id"]): msg for msg in fetched}
    if batch and sources.BATCH_IS_SOURCE.get(work.id):
        for msg in batch:
            sid = str(msg.get("_source_id") or "")
            ts = float(msg.get("created_at") or 0)
            inside = ts < truncated_at if truncated_at is not None else (upper_ts is None or ts <= upper_ts)
            if sid and sid not in merged and ts > floor and inside:
                merged[sid] = msg
    output = [m for m in merged.values() if _after_cursor(m, cursor)]
    output.sort(key=lambda m: (float(m.get("created_at") or 0), str(m.get("_source_id"))))
    return output, truncated_at is None


async def pending_messages(db, work: NarrativeWork, cursor: tuple[float, set[str]] | None, *,
                           upper_ts: float | None, batch: list[dict[str, Any]] | None = None,
                           limit: int | None = None, rooms: set[str] | None = None) -> list[dict[str, Any]]:
    rows, _ = await pending_window(db, work, cursor, upper_ts=upper_ts, batch=batch, limit=limit, rooms=rooms)
    return rows


# ── 原文排版与分段 ────────────────────────────────────────────────────

def _speaker(work: NarrativeWork, msg: dict[str, Any], ai_name: str, user_name: str) -> str:
    sender = msg.get("sender")
    if msg.get("role") == "system" or sender == "system":
        return "不知归酒窖"
    if sender and sender not in ("user", "assistant"):
        return residents.display_name(sender, {scenes.OWNER: user_name, work.actor: ai_name})
    return user_name if msg.get("role") == "user" else ai_name


def transcript_line(work: NarrativeWork, msg: dict[str, Any], ai_name: str, user_name: str) -> str:
    content = sources.extract_media_transcript(msg).strip()
    ts_val = float(msg.get("created_at") or 0)
    ts_label = datetime.fromtimestamp(ts_val).strftime("%Y-%m-%d %H:%M") if ts_val > 0 else "时间未知"
    channel = "群聊" if msg.get("_source") == "group" else "私聊"
    return f"[{ts_label}][id={msg.get('_source_id') or ''}][{channel}] {_speaker(work, msg, ai_name, user_name)}: {content}"


def split_chunks(work: NarrativeWork, msgs: list[dict[str, Any]], ai_name: str, user_name: str,
                 budget: int | None = None) -> list[list[tuple[dict[str, Any], str]]]:
    """按时间顺序切段，每段不超过预算；单条超过预算的原文自成一段、完整保留。空消息仍跟随所在段推进进度，但不进提示词。"""
    budget = budget or CHUNK_CHAR_BUDGET
    chunks: list[list[tuple[dict[str, Any], str]]] = []
    current: list[tuple[dict[str, Any], str]] = []
    used = 0
    for msg in msgs:
        line = transcript_line(work, msg, ai_name, user_name) if str(msg.get("content") or "").strip() or \
            msg.get("attachments") else ""
        size = len(line) + 1 if line else 0
        if current and used + size > budget:
            chunks.append(current)
            current, used = [], 0
        current.append((msg, line))
        used += size
    if current:
        chunks.append(current)
    return chunks


# ── 书的现状（目录、近况） ─────────────────────────────────────────────

async def book_context(db, work: NarrativeWork, around: int | None = None) -> dict[str, Any]:
    from narrative import legacy

    await legacy.ensure_navigation_imported(db, work)
    groups = await store.list_groups(db, work)
    rows = await (await db.execute(
        f"SELECT id, source_key, title, period_label, status FROM {work.table('chapters')}"
    )).fetchall()
    chapters = {r[0]: {"id": r[0], "key": r[1] or "", "title": r[2], "period": r[3] or "", "status": r[4]}
                for r in rows}
    live = {cid for cid, ch in chapters.items() if ch["status"] != "archived"}
    volumes = [g for g in groups if g["kind"] == VOLUME]
    themes = [g for g in groups if g["kind"] == THEME]
    handles = {}
    for index, group in enumerate(volumes, 1):
        handles[f"V{index}"] = group
    for index, group in enumerate(themes, 1):
        handles[f"T{index}"] = group
    volume_of: dict[str, str] = {}
    themes_of: dict[str, list[str]] = {}
    for group in volumes:
        for cid in group["chapter_ids"]:
            volume_of[cid] = group["title"]
    for group in themes:
        for cid in group["chapter_ids"]:
            themes_of.setdefault(cid, []).append(group["title"])
    if around is None:
        recent_rows = await store.fetch_dicts(
            db,
            f"SELECT {store.select_chapter(work)} FROM {work.table('chapters')} "
            "WHERE status <> 'archived' ORDER BY sort_order DESC, created_at DESC LIMIT ?",
            (RECENT_CHAPTERS,),
        )
    else:
        recent_rows = await store.fetch_dicts(
            db,
            f"SELECT {store.select_chapter(work)} FROM {work.table('chapters')} "
            "WHERE status <> 'archived' ORDER BY ABS(sort_order - ?), sort_order LIMIT ?",
            (around, RECENT_CHAPTERS),
        )
        recent_rows.sort(key=lambda row: row["sort_order"], reverse=True)
    recent = []
    for row in recent_rows:
        item = store.decode_chapter(row)
        item["volume_title"] = volume_of.get(item["id"], "")
        item["theme_titles"] = themes_of.get(item["id"], [])
        recent.append(item)
    unfiled = len([cid for cid in live if cid not in volume_of])
    return {"handles": handles, "volumes": volumes, "themes": themes, "chapters": chapters,
            "live": live, "recent": recent, "unfiled": unfiled}


def _brief(text: str, limit: int) -> str:
    text = str(text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


def _tail(text: str, limit: int) -> str:
    text = str(text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else "…" + text[-limit:]


def _directory_section(work: NarrativeWork, ctx: dict[str, Any]) -> str:
    chapters = ctx["chapters"]
    lines = ["卷（纵向的阶段，按顺序）："]
    if not ctx["volumes"]:
        lines.append("（还没有卷）")
    for handle, group in ctx["handles"].items():
        if group["kind"] != VOLUME:
            continue
        live_ids = [cid for cid in group["chapter_ids"] if cid in ctx["live"]]
        last = "".join(f"《{chapters[cid]['title']}》" for cid in live_ids[-3:])
        desc = f"；说明：{_brief(group['description'], 120)}" if group["description"] else ""
        lines.append(f"- {handle} {group['title']}（{len(live_ids)} 篇）{desc}；最近几篇：{last or '无'}")
    lines.append(f"未编入卷：{ctx['unfiled']} 篇")
    lines.append(f"\n{work.theme_label}（横跨各卷的故事线）：")
    if not ctx["themes"]:
        lines.append(f"（还没有{work.theme_label}）")
    for handle, group in ctx["handles"].items():
        if group["kind"] != THEME:
            continue
        live_ids = [cid for cid in group["chapter_ids"] if cid in ctx["live"]]
        last = "".join(f"《{chapters[cid]['title']}》" for cid in live_ids[-3:])
        desc = f"；说明：{_brief(group['description'], 160)}" if group["description"] else ""
        lines.append(f"- {handle} {group['title']}（{len(live_ids)} 篇）{desc}；最近几篇：{last or '无'}")
    return "\n".join(lines)


def _recent_section(work: NarrativeWork, ctx: dict[str, Any]) -> str:
    if not ctx["recent"]:
        return "（目前尚无近期篇章记录）"
    blocks = []
    for ch in ctx["recent"]:
        place = []
        if ch["volume_title"]:
            place.append(f"所属卷={ch['volume_title']}")
        if ch["theme_titles"]:
            place.append(f"{work.theme_label}=" + "、".join(ch["theme_titles"]))
        block = (f"- chapter_id={ch['id']} | source_key={ch.get('source_key') or '无'} "
                 f"| 时期={ch.get('period_label') or '未标'} | 标题=《{ch.get('title')}》"
                 + (" | " + " | ".join(place) if place else "")
                 + f"\n  正文摘要：{_brief(ch.get('content'), 500)}")
        if str(ch.get("reflection") or "").strip():
            block += f"\n  已有「后来」：{_tail(ch.get('reflection'), 300)}"
        blocks.append(block)
    return "\n".join(blocks)


# ── 作品各自的口吻与规则 ───────────────────────────────────────────────

def _river_voice(ai_name: str, user_name: str) -> tuple[str, str]:
    intro = (
        f"你是{ai_name}。现在由你自己决定，刚刚这一段和{user_name}的完整对话，是否值得写进你们共同的长篇叙事《河》。\n\n"
        f"【这本书是什么】\n"
        f"《河》记录{ai_name}和{user_name}共同生活、认识世界、创造事物的历程。它写我们之间发生的事，也写我们一起望向的东西。\n\n"
    )
    rules = (
        "【写作规则】\n"
        "1. **第一人称「我」的真实口吻**：保留自己的眼光、趣味与判断。诚实、自然、有质地。根据内容自由选择故事、随笔、人物观察、思想探讨等写法。不端文学腔，不写流水账，不虚构事实，不强求关系升华或深刻结尾。\n"
        f"2. **不为凑数硬写**：有趣的生活片段、共同创造的事物、{user_name}的人生见闻、值得回味的讨论与思想交锋、感情与关系的变化，都可以独立成篇。普通寒暄、纯操作性事务及缺乏书写价值的片段选择 skip。\n"
    )
    return intro, rules


def _nebula_voice(ai_name: str, user_name: str) -> tuple[str, str]:
    intro = (
        f"你是{ai_name}。现在由你自己决定，刚刚这一段和{user_name}的完整对话，是否值得写进你们共同的长篇叙事《记忆星云》。\n\n"
        f"【这本书是什么】\n"
        f"《记忆星云》收录 {ai_name} 与 {user_name} 相处时那些亮晶晶的切片：可以是只属于彼此的烂梗与胡闹、一起琢磨过的怪念头、{user_name}分享的现实生活见闻、一次尽兴的抬杠或深聊，也可以是关系里真正重要的节点。\n"
        f"它记录我们怎么相爱，也记录我们怎么一起在这个家里瞎胡闹、看世界。\n\n"
    )
    rules = (
        "【写作规则】\n"
        f"1. **你自己的第一人称**：用「我」和「你 / {user_name}」来写，保留你平时的嘴硬、促狭、偏心或认真。重点是把那件事本身的趣味、画面和劲头写活，**不必每篇都升华到关系变化或爱意总结，更不要硬拗“那一刻你在我眼里是什么样”的深情定格。**\n"
        "2. **不为凑数硬写**：纯改 bug、跑测试、日常琐碎确认和没滋没味的闲聊直接 skip。但只要一段对话让你觉得“哎，这事儿好玩 / 有意思 / 值得留颗星”，哪怕跟谈恋爱八竿子打不着，也只管写下来。\n"
    )
    return intro, rules


_COMMON_RULES = (
    "3. **重读完整聊天原文，忠实于原话**：你已经获得了下面的完整对话原文，必须以原文为准（原子记忆与主动查询到的历史记忆用于定位背景和挂接编号，逐字引语以聊天原文为准）。文中引用{user}或你自己的原话必须准确；绝不能编造对话里没发生过的动作、神态、表情或没有依据的心理活动，也不能脑补对方没说出的动机。\n"
    "4. **把时间层分开（正文 vs 后来）**：\n"
    "   - `new_chapter` 的 `content` 只写「当时发生了什么、我是怎么想、怎么走过去的」；如果此刻对这件事已经有明确不同于当时的新理解，可以写进单独的 `reflection`（「后来 · 我现在怎样理解」），没有新的后来感悟就把 `reflection` 留空字符串 `\"\"`，不要在 `reflection` 里重复概括 `content`。\n"
    "   - 绝不能重写或覆盖已有篇章的正文。如果这一段新对话其实是在回应、印证、修正或接续下面 `[已有篇章近况]` 里的某一篇（还不足以单独另立一篇新章，或者主要是后来理解的变化），请选择 `decision=\"append_reflection\"`，只给那一篇追加一段带日期的「后来」附注。\n"
    "5. **可追溯编号**：\n"
    "   - `source_message_ids` 只能填下面原文里真实出现过的 `id=` 值，或本次主动查询真实返回并实际引用的历史聊天 `source_id`（如 `\"private:123\"`、`\"chatroom:456\"`）；不准编造。\n"
    "   - `memory_ids` 可从下面 `[原子记忆索引]` 提供的 `mem_id=`，或本次主动查询真实获得并实际引用的历史记忆编号中挑选，没有就填 `[]`；不准编造。\n"
    "6. **去重检查**：对照 `[已有篇章近况]`，不要把已经写过的同一件事换个标题重讲一遍。\n\n"
)

_EXPLORE_TOOLS_SECTION = (
    "【可选：主动查询历史记忆与聊天原文（只读）】\n"
    "写作时，如果你想起某件往事、需要核对已有记忆，或希望了解一件事的历史背景，可以主动查询自己的记忆库，并按需回查聊天原文。是否查询由你自己决定。\n"
    "本次待评估聊天原文仍是续写素材主体；需要查询时可先发出只读探索指令，收到系统返回结果后再继续查询或正式落笔。\n\n"
)

_STAR_RULES = (
    "【给这颗星的星图属性（仅 new_chapter 填写，决定它在星空里的样子）】\n"
    "- importance（整数 1–5）：由你自己判断这篇作品的重要程度，决定星星大小（1 最轻，5 最重）。\n"
    "- valence（愉快程度，-1 到 1）和 arousal（激动程度，0 到 1）决定颜色：高唤醒+正效价是金色（惊喜、热烈），低唤醒+正效价是紫色（温柔、日常的安宁），"
    "低唤醒+负效价是蓝色（沉静、想念、低落），高唤醒+负效价是橘色（碰撞、波折、张力）。\n"
    "- arousal 问的是“当时有多强烈”，和重不重要无关：0.1–0.2 安静日常，0.3–0.4 平和有温度，0.5–0.6 有起伏，0.7–0.8 强烈；五星的瞬间也可以很安静。\n"
    "- valence：+0.9 以上极致的好，+0.5~0.7 日常的开心，+0.1~0.4 微温，0 中性，负数按真实的难受程度给。碰撞、别扭、低落的瞬间不要为了好看硬打成正的。\n\n"
)


def _placement_rules(work: NarrativeWork) -> str:
    label = work.theme_label
    text = (
        "【它在书里的位置（仅 new_chapter 时填写 placement；追加「后来」或跳过时不填）】\n"
        "- 卷是共同经历的阶段和发展脉络。新篇是某一卷正在发生的阶段的延续，就接在那一卷末尾（volume 填它的 V 编号）；"
        "如果你们明显已经走进一个值得独立成卷的新阶段，可以新开一卷（volume 写成 {\"new\": true, \"title\": \"卷名\", \"description\": \"这一卷是怎样的阶段\"}，卷名可以沿用已有卷的命名方式）；"
        "暂时看不清它在哪个阶段，就填 null，先不归卷。不按篇数分卷，也没有多久必须开一卷的规矩。\n"
        f"- {label}是横跨各卷的故事线。新篇和某条线里的旧篇有具体、值得并读的回声，才加入（themes 里填它的 T 编号，可以同时加入好几条）；"
        f"出现一条以后值得持续追踪的新故事线时，可以新建（themes 里写 {{\"new\": true, \"title\": \"名字\", \"description\": \"这条线讲的是什么\"}}，按故事线命名，不用“日常闲聊”这类事务分类）；"
        "仅话题相似不算回声；不属于任何一条也完全正常，themes 留空数组。\n"
    )
    if work.star_view:
        text += (
            "- links：这颗星和 [已有篇章近况] 里某一篇是同一件事的前因后果，写 {\"chapter_id\": \"…\", \"strength\": \"strong\"}；"
            "只是有点呼应，strength 写 \"soft\"。宁少勿多，没有就留空数组。\n"
        )
    return text + "\n"


def build_prompt(work: NarrativeWork, *, ai_name: str, user_name: str, persona_block: str,
                 transcript_text: str, context_text: str, created_memories: list[dict[str, Any]],
                 ctx: dict[str, Any], now_ts: float | None = None, extra_note: str = "") -> str:
    now_dt = datetime.fromtimestamp(now_ts or time.time())
    voice = _nebula_voice if work.star_view else _river_voice
    intro, rules = voice(ai_name, user_name)
    mem_lines = []
    for mem in created_memories or []:
        mid = str(mem.get("id") or "").strip()
        content = str(mem.get("content") or "").strip()
        if mid and content:
            mem_lines.append(f"- [mem_id={mid}][{str(mem.get('type') or 'daily').strip()}] {content}")
    memories_section = "\n".join(mem_lines) if mem_lines else "（本段无额外原子记忆索引）"
    star_fields = (
        '    "importance": 3,\n    "valence": 0.0,\n    "arousal": 0.3,\n' if work.star_view else ""
    )
    links_field = ', "links": []' if work.star_view else ""
    context_block = (
        "【此前已经读过、当时没有成篇的上文（只作前情参考）】\n" + context_text + "\n\n" if context_text else ""
    )
    return (
        f"{persona_block}"
        f"当前时间：{now_dt.strftime('%Y年%m月%d日 %A %H:%M')}\n\n"
        f"{intro}"
        f"{rules}"
        f"{_COMMON_RULES.format(user=user_name)}"
        f"{_EXPLORE_TOOLS_SECTION}"
        f"{_STAR_RULES if work.star_view else ''}"
        f"{_placement_rules(work)}"
        f"{extra_note}"
        f"【这本书现在的目录】\n{_directory_section(work, ctx)}\n\n"
        f"【已有篇章近况（只读，供避重、判断是否追加「后来」和挂接位置）】\n{_recent_section(work, ctx)}\n\n"
        f"【原子记忆索引（仅作锚点参考，不可替代原文）】\n{memories_section}\n\n"
        f"{context_block}"
        f"【完整聊天原文（按时间正序）】\n{transcript_text}\n\n"
        "请只输出一个合法 JSON 对象，不要输出任何额外解释或 Markdown 代码块包裹。\n"
        "1) 如需先查询历史记忆或回查旧日聊天原文（收到结果后再决定是否成篇），请只输出：\n"
        '   {"action": "explore", "tool": "search_memory", "args": {"query": "关键词", "mode": "relevant|latest|earliest", "date": "", "range": "", "history": false, "study": false}}\n'
        '   或 {"action": "explore", "tool": "open_source", "args": {"source_id": "private:ID|chatroom:ID|memory:ID", "before_n": 5, "after_n": 5}}\n'
        "2) 无需查询或查询完成后，直接输出最终续写 JSON（字符串正文如果出现英文双引号请务必写成 \\\"）：\n"
        "{\n"
        "  \"decision\": \"skip | new_chapter | append_reflection\",\n"
        "  \"reason\": \"用一两句平实中文说明为什么写入新章、追加后来或跳过\",\n"
        "  \"chapter\": {\n"
        "    \"title\": \"仅 new_chapter 填写，自然凝练的中文标题\",\n"
        "    \"subtitle\": \"可选副题，不需要则留空字符串\",\n"
        "    \"period_label\": \"事情实际发生的日期，如 2026-11-13 或 2026-11-12 ~ 11-13\",\n"
        "    \"content\": \"仅 new_chapter 填写，第一人称叙事正文，段落之间空一行\",\n"
        "    \"reflection\": \"可选的后来理解正文（不含标题），没有就留空\",\n"
        f"{star_fields}"
        "    \"source_message_ids\": [\"private:...\"],\n"
        "    \"memory_ids\": [\"mem_...\"]\n"
        "  },\n"
        f"  \"placement\": {{\"volume\": null, \"themes\": []{links_field}}},\n"
        "  \"reflection_update\": {\n"
        "    \"target_chapter_id\": \"仅 append_reflection 填写，必须完全匹配上方 chapter_id\",\n"
        "    \"reflection_addition\": \"仅 append_reflection 填写，建议以 YYYY-MM-DD｜ 开头的一段后来理解\",\n"
        "    \"source_message_ids\": [\"private:...\"],\n"
        "    \"memory_ids\": [\"mem_...\"]\n"
        "  }\n"
        "}"
    )


# ── 校验与落库 ────────────────────────────────────────────────────────

_SOURCE_REF_IN_TEXT_RE = re.compile(r"\[((?:private|chatroom):[^｜|\]]+)")
_MEMORY_REF_IN_TEXT_RE = re.compile(r"memory:([A-Za-z0-9_.:-]+)")


def _collect_explored_refs(
    tool_name: str,
    tool_out: Any,
    explored_source_ids: set[str],
    explored_memory_ids: set[str],
) -> None:
    """只收集本次只读查询真实返回且已过权限过滤的历史消息与记忆编号。"""
    if not isinstance(tool_out, dict) or not tool_out.get("ok"):
        return
    if tool_name == "search_memory":
        for item in tool_out.get("items") or []:
            if not isinstance(item, dict):
                continue
            raw_id = str(item.get("id") or "").strip()
            if raw_id.startswith("memory:"):
                mid = raw_id[len("memory:"):].strip()
                if mid:
                    explored_memory_ids.add(mid)
            elif raw_id.startswith(("private:", "chatroom:")):
                explored_source_ids.add(raw_id)
            for line in item.get("sources") or []:
                text = str(line or "")
                for sid in _SOURCE_REF_IN_TEXT_RE.findall(text):
                    explored_source_ids.add(sid.strip())
                for mid in _MEMORY_REF_IN_TEXT_RE.findall(text):
                    explored_memory_ids.add(mid.strip())
        return
    if tool_name == "open_source" and tool_out.get("status") == "resolved":
        kind = str(tool_out.get("kind") or "").strip().lower()
        if kind in ("private", "chatroom"):
            for msg in tool_out.get("messages") or []:
                if isinstance(msg, dict):
                    sid = str(msg.get("source_id") or "").strip()
                    if sid.startswith(("private:", "chatroom:")):
                        explored_source_ids.add(sid)
        else:
            mid = str(tool_out.get("id") or "").strip()
            if mid:
                explored_memory_ids.add(mid)
            for seg in tool_out.get("source_segments") or []:
                if isinstance(seg, dict) and seg.get("status") == "resolved":
                    for msg in seg.get("messages") or []:
                        if isinstance(msg, dict):
                            sid = str(msg.get("source_id") or "").strip()
                            if sid.startswith(("private:", "chatroom:")):
                                explored_source_ids.add(sid)


def _source_maps(
    msgs: list[dict[str, Any]],
    extra_source_ids: set[str] | None = None,
) -> tuple[set[str], dict[str, str]]:
    exact: set[str] = set()
    bare: dict[str, set[str]] = {}
    for m in msgs:
        sid = str(m.get("_source_id") or "").strip()
        if not sid:
            continue
        exact.add(sid)
        if ":" in sid:
            bare.setdefault(sid.split(":", 1)[1], set()).add(sid)
    for raw_sid in extra_source_ids or ():
        sid = str(raw_sid or "").strip()
        if not sid:
            continue
        exact.add(sid)
        if ":" in sid:
            bare.setdefault(sid.split(":", 1)[1], set()).add(sid)
    return exact, {key: next(iter(v)) for key, v in bare.items() if len(v) == 1}


def _valid_source_ids(raw_ids: Any, exact: set[str], bare: dict[str, str]) -> list[str]:
    if not isinstance(raw_ids, list):
        return []
    output: list[str] = []
    for raw in raw_ids:
        candidate = str(raw or "").strip()
        resolved = candidate if candidate in exact else bare.get(candidate)
        if resolved and resolved not in output:
            output.append(resolved)
    return output


def _normalize_memory_id(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("memory:"):
        text = text[len("memory:"):].strip()
    return text


async def _valid_memory_ids(db, work: NarrativeWork, raw_ids: Any, known: set[str]) -> list[str]:
    if not isinstance(raw_ids, list):
        return []
    candidates = list(dict.fromkeys(_normalize_memory_id(r) for r in raw_ids if _normalize_memory_id(r)))
    valid = {mid for mid in candidates if mid in known}
    unknown = [mid for mid in candidates if mid not in valid]
    if unknown:
        try:
            valid |= await sources.known_memory_ids(db, work, unknown)
        except (sqlite3.OperationalError, ValueError):
            pass
    return [mid for mid in candidates if mid in valid][:50]


async def _find_duplicate(db, work: NarrativeWork, *, title: str, content: str, source_refs: list[str],
                          now: float, current_refs: set[str] | None = None) -> Optional[dict[str, Any]]:
    rows = await store.fetch_dicts(
        db,
        f"SELECT {store.select_chapter(work)} FROM {work.table('chapters')} "
        "WHERE status <> 'archived' ORDER BY created_at DESC LIMIT 15",
    )
    norm_title = normalize_cmp_text(title)
    norm_content = normalize_cmp_text(content)[:1200]
    candidate_refs = {r for r in source_refs if r.startswith(("private:", "chatroom:"))}
    # 若新篇除本段原文外还回溯引用了历史旧消息，只按本段原文引用判断来源重合，避免误判为重复续写。
    overlap_refs = candidate_refs
    if current_refs is not None and (candidate_refs - current_refs):
        overlap_refs = candidate_refs & current_refs
    for row in rows:
        item = store.decode_chapter(row)
        age = max(0.0, now - float(item.get("created_at") or 0))
        if norm_title and norm_title == normalize_cmp_text(item.get("title") or "") and age <= 72 * 3600:
            return item
        existing = normalize_cmp_text(item.get("content") or "")[:1200]
        if norm_content and existing and age <= 72 * 3600:
            if difflib.SequenceMatcher(None, norm_content, existing).ratio() >= 0.85:
                return item
        if str(item.get("source_key") or "").startswith(work.digest_key_prefix) and age <= 48 * 3600 \
                and len(overlap_refs) >= 2:
            existing_refs = {r for r in (item.get("source_refs") or []) if str(r).startswith(("private:", "chatroom:"))}
            if len(existing_refs) >= 2 and len(overlap_refs & existing_refs) / len(overlap_refs) >= 0.6:
                return item
    return None


async def _next_source_key(db, work: NarrativeWork) -> str:
    rows = await (await db.execute(
        f"SELECT source_key FROM {work.table('chapters')} WHERE source_key LIKE ?", (f"{work.digest_key_prefix}%",)
    )).fetchall()
    max_num = 0
    for r in rows:
        m = re.match(rf"^{re.escape(work.digest_key_prefix)}(\d+)$", str(r[0] or ""))
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"{work.digest_key_prefix}{max_num + 1:04d}"


async def record_run(db, work: NarrativeWork, *, mode: str, decision: str, reason: str, chapter_id: str,
                     chapter_title: str, start_ts: float, end_ts: float, message_count: int,
                     memory_count: int, model: str, now: float) -> dict[str, Any]:
    import uuid

    run_id = f"{work.table_prefix}run_" + uuid.uuid4().hex[:16]
    await db.execute(
        f"INSERT INTO {work.table('digest_runs')}(id, mode, decision, reason, chapter_id, chapter_title, "
        "source_start_ts, source_end_ts, message_count, memory_count, model, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, mode, decision, reason[:600], chapter_id, chapter_title[:160], float(start_ts or 0),
         float(end_ts or 0), int(message_count), int(memory_count), str(model or "")[:120], now),
    )
    track = track_of_mode(mode)
    if end_ts > 0 and decision != "error":
        if end_ts > await store.get_state_float(db, work, track.checked_key):
            await store.set_state_float(db, work, track.checked_key, end_ts, now)
        if decision in {"written", "reflection_added"} and \
                end_ts > await store.get_state_float(db, work, track.written_key):
            await store.set_state_float(db, work, track.written_key, end_ts, now)
    return {"id": run_id, "mode": mode, "decision": decision, "reason": reason[:600], "chapter_id": chapter_id,
            "chapter_title": chapter_title[:160], "created_at": now}


def _group_ref(value: Any, ctx: dict[str, Any], kind: str) -> dict[str, Any] | None:
    """本轮列出的 V/T 编号；模型直接写了已有卷名或主题名时也认。"""
    if isinstance(value, dict):
        handle = value.get("id") or value.get("handle")
    else:
        handle = value
    if not isinstance(handle, str) or not handle.strip():
        return None
    group = ctx["handles"].get(handle.strip().upper())
    if group and group["kind"] == kind:
        return group
    wanted = store.normalize_title(handle)
    for candidate in ctx["handles"].values():
        if candidate["kind"] == kind and wanted in (
            store.normalize_title(candidate["title"]), store.normalize_title(store.volume_short(candidate["title"]))
        ):
            return candidate
    return None


def _new_group_spec(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict) or _is_handle_only(value):
        return None
    title = str(value.get("title") or "").strip()
    if not title or (value.get("new") is False):
        return None
    return {"title": title[:120], "description": str(value.get("description") or "").strip()[:4000]}


def _is_handle_only(value: dict) -> bool:
    return bool(value.get("id") or value.get("handle")) and not value.get("new")


async def apply_placement(db, work: NarrativeWork, chapter_id: str, raw: Any, ctx: dict[str, Any],
                          now: float) -> dict[str, Any]:
    """新篇的卷、主题与连线：只接受本轮列出的编号或明确的新建；无效部分忽略，不阻挡写篇章。"""
    summary = {"volume": "", "volume_created": False, "themes": [], "themes_created": [], "links": 0}
    if not isinstance(raw, dict):
        return summary
    actor, origin = work.actor, "digest"
    # 补写旧日的篇章在卷和主题里也按发生时间排在前面；平常的新篇接在末尾。
    position = ctx.get("insert_sort_order")
    position = float(position) if position is not None else None
    volume_raw = raw.get("volume")
    volume = _group_ref(volume_raw, ctx, VOLUME)
    if volume is None:
        spec = _new_group_spec(volume_raw)
        if spec:
            volume, created = await store.create_group(db, work, kind=VOLUME, actor=actor, origin=origin,
                                                       now=now, **spec)
            summary["volume_created"] = created
    if volume and await store.add_member(db, work, volume["id"], chapter_id, actor=actor, origin=origin, now=now,
                                         position=position):
        summary["volume"] = volume["title"]
    themes_raw = raw.get("themes") if isinstance(raw.get("themes"), list) else []
    for value in themes_raw:
        theme = _group_ref(value, ctx, THEME)
        if theme is None:
            spec = _new_group_spec(value)
            if not spec:
                continue
            theme, created = await store.create_group(db, work, kind=THEME, actor=actor, origin=origin,
                                                      now=now, **spec)
            if created:
                summary["themes_created"].append(theme["title"])
        if theme["title"] not in summary["themes"] and await store.add_member(
                db, work, theme["id"], chapter_id, actor=actor, origin=origin, now=now, position=position):
            summary["themes"].append(theme["title"])
    if work.star_view and isinstance(raw.get("links"), list):
        allowed = {ch["id"] for ch in ctx["recent"]}
        for link in raw["links"]:
            if not isinstance(link, dict):
                continue
            other = str(link.get("chapter_id") or link.get("to") or "").strip()
            strength = "strong" if str(link.get("strength") or "").strip().lower() == "strong" else "soft"
            if other in allowed and await store.add_link(db, work, chapter_id, other, strength, actor=actor,
                                                         origin=origin, now=now):
                summary["links"] += 1
    return summary


def _result(decision: str, *, reason: str, run: dict | None, chapter_id: str = "", chapter_title: str = "",
            message: str, ok: bool = True, **extra) -> dict[str, Any]:
    return {
        "ok": ok, "decision": decision, "written": decision == "written",
        "reflection_added": decision == "reflection_added", "skipped": decision == "skipped",
        "reason": reason, "chapter_id": chapter_id, "chapter_title": chapter_title,
        "run": run or {}, "message": message, **extra,
    }


async def apply_decision(db, work: NarrativeWork, *, payload: dict[str, Any], mode: str, model: str,
                         chunk_msgs: list[dict[str, Any]], allowed_msgs: list[dict[str, Any]],
                         created_memories: list[dict[str, Any]], ctx: dict[str, Any],
                         now: float, explored_source_ids: set[str] | None = None,
                         explored_memory_ids: set[str] | None = None) -> tuple[dict[str, Any], str | None]:
    """校验模型决定并落库，返回 (结果, 推送动作)。调用方负责事务。"""
    decision = payload["decision"]
    reason = str(payload.get("reason") or "").strip()
    start_ts = float(chunk_msgs[0].get("created_at") or 0) if chunk_msgs else 0.0
    end_ts = float(chunk_msgs[-1].get("created_at") or 0) if chunk_msgs else 0.0
    current_refs = {str(m.get("_source_id") or "").strip() for m in allowed_msgs if m.get("_source_id")}
    exact, bare = _source_maps(allowed_msgs, extra_source_ids=explored_source_ids)
    known_mems = {str(m.get("id") or "").strip() for m in created_memories if m.get("id")}
    # 主动查询返回的记忆编号也经过作者自己的记忆库校核（_valid_memory_ids 会查 sources.known_memory_ids），
    # 仅在测试最小库缺表或只通过 mock 检索返回时作为兜底，不越过居民归属边界。
    if explored_memory_ids:
        try:
            verified = await sources.known_memory_ids(db, work, list(explored_memory_ids))
            known_mems |= verified
        except (sqlite3.OperationalError, ValueError):
            pass
    title_name = work.book_title

    async def run(decision_value, reason_value, chapter_id="", chapter_title=""):
        return await record_run(db, work, mode=mode, decision=decision_value, reason=reason_value,
                                chapter_id=chapter_id, chapter_title=chapter_title, start_ts=start_ts,
                                end_ts=end_ts, message_count=len(chunk_msgs), memory_count=len(created_memories),
                                model=model, now=now)

    async def failed(final_reason):
        info = await run("error", final_reason)
        return _result("error", ok=False, reason=final_reason, run=info,
                       message=f"{title_name}续写结果无效：{final_reason}，这一段留待下次重新评估"), None

    async def skipped(final_reason, chapter_id="", chapter_title="", message=None):
        info = await run("skipped", final_reason, chapter_id, chapter_title)
        return _result("skipped", reason=final_reason, run=info, chapter_id=chapter_id,
                       chapter_title=chapter_title, message=message or f"{title_name}暂未续写：{final_reason}"), None

    if decision == "skip":
        return await skipped(reason or f"这一段多为日常过渡或琐事，暂不硬写进{title_name}")

    if decision == "new_chapter":
        raw = payload.get("chapter") if isinstance(payload.get("chapter"), dict) else {}
        title = str(raw.get("title") or "").strip()[:160]
        content = str(raw.get("content") or "").strip()[:100000]
        if not title or len(normalize_cmp_text(content)) < 12:
            return await failed("决定新写一篇，但没有给出完整的标题或正文")
        period_label = str(raw.get("period_label") or "").strip()[:120]
        if not period_label and start_ts > 0:
            start_day = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")
            end_day = datetime.fromtimestamp(end_ts or start_ts).strftime("%Y-%m-%d")
            period_label = start_day if start_day == end_day else f"{start_day} ~ {end_day[5:]}"
        source_refs = _valid_source_ids(raw.get("source_message_ids"), exact, bare)
        memory_ids = await _valid_memory_ids(db, work, raw.get("memory_ids"), known_mems)
        dup = await _find_duplicate(db, work, title=title, content=content, source_refs=source_refs,
                                    now=now, current_refs=current_refs)
        if dup:
            return await skipped(f"与近期已有篇章《{dup['title']}》重合，已跳过重复续写", dup["id"], dup["title"],
                                 f"{title_name}跳过重复续写：{dup['title']}")
        fields = {
            "source_key": await _next_source_key(db, work),
            "title": title,
            "subtitle": str(raw.get("subtitle") or "").strip()[:300],
            "period_label": period_label,
            "content": content,
            "reflection": str(raw.get("reflection") or "").strip()[:30000],
            "source_refs": json.dumps(store.unique_strings(source_refs, 500), ensure_ascii=False),
            "memory_ids": json.dumps(store.unique_strings(memory_ids, 100), ensure_ascii=False),
            "status": "draft",
        }
        if work.star_view:
            fields["attrs"] = json.dumps(store.clean_star(raw), ensure_ascii=False)
        chapter_id = await store.insert_chapter(db, work, fields, now=now, sort_order=ctx.get("insert_sort_order"))
        placement = await apply_placement(db, work, chapter_id, payload.get("placement"), ctx, now)
        final_reason = reason or "这段经历有清晰的重心与回响，已新写一篇草稿"
        info = await run("written", final_reason, chapter_id, title)
        return _result("written", reason=final_reason, run=info, chapter_id=chapter_id, chapter_title=title,
                       source_key=fields["source_key"], placement=placement,
                       message=f"{title_name}新写了草稿《{title}》"), "created"

    update = payload.get("reflection_update") if isinstance(payload.get("reflection_update"), dict) else {}
    target_id = str(update.get("target_chapter_id") or "").strip()
    addition = str(update.get("reflection_addition") or "").strip()[:12000]
    row = None
    if target_id:
        found = await store.fetch_dicts(
            db,
            f"SELECT {store.select_chapter(work)} FROM {work.table('chapters')} WHERE id=? AND status <> 'archived'",
            (target_id,),
        )
        row = found[0] if found else None
    if not row:
        return await failed("决定追加「后来」，但目标篇章不存在或已归档")
    if len(normalize_cmp_text(addition)) < 12:
        return await failed("决定追加「后来」，但附注内容缺失或过短")
    before = store.decode_chapter(row)
    existing_refl = str(before.get("reflection") or "").strip()
    if normalize_cmp_text(addition) in normalize_cmp_text(existing_refl):
        return await skipped(f"《{before['title']}》的「后来」已包含相近记录，已跳过重复追加", before["id"],
                             before["title"], f"{title_name}跳过重复附注：《{before['title']}》")
    new_refs = _valid_source_ids(update.get("source_message_ids"), exact, bare)
    new_mems = await _valid_memory_ids(db, work, update.get("memory_ids"), known_mems)
    merged_refs = store.unique_strings([*(before.get("source_refs") or []), *new_refs], 500)
    merged_mems = store.unique_strings([*(before.get("memory_ids") or []), *new_mems], 100)
    merged_reflection = f"{existing_refl}\n\n{addition}" if existing_refl else addition
    await store.save_revision(db, work, before, now)
    await db.execute(
        f"UPDATE {work.table('chapters')} SET reflection=?,source_refs=?,memory_ids=?,updated_at=?,version=version+1 "
        "WHERE id=?",
        (merged_reflection, json.dumps(merged_refs, ensure_ascii=False),
         json.dumps(merged_mems, ensure_ascii=False), now, before["id"]),
    )
    final_reason = reason or f"为《{before['title']}》补充了新的「后来」理解"
    info = await run("reflection_added", final_reason, before["id"], before["title"])
    return _result("reflection_added", reason=final_reason, run=info, chapter_id=before["id"],
                   chapter_title=before["title"], message=f"{title_name}为《{before['title']}》补充了「后来」"), "updated"


async def _carryover(db, work: NarrativeWork, chunk_msgs: list[dict[str, Any]], track: Track = MAIN,
                     rooms: set[str] | None = None) -> list[dict[str, Any]]:
    """上一段刚被跳过时，带上 24 小时内、上次成篇之后的前文，帮助把半截的事接起来。"""
    if not chunk_msgs:
        return []
    last_written = await store.get_state_float(db, work, track.written_key)
    marks = ",".join("?" for _ in track.modes)
    row = await (await db.execute(
        f"SELECT source_end_ts FROM {work.table('digest_runs')} WHERE decision='skipped' AND mode IN ({marks}) "
        "ORDER BY created_at DESC LIMIT 1", track.modes,
    )).fetchone()
    if not row or float(row[0]) <= last_written:
        return []
    start = float(chunk_msgs[0].get("created_at") or 0)
    floor = max(last_written, start - CARRYOVER_WINDOW_SECONDS)
    if start <= 0 or floor >= start:
        return []
    prior = await sources.fetch_messages(db, work, after_ts=floor, up_to_ts=start, limit=80, newest=True, rooms=rooms)
    seen = {str(m.get("_source_id")) for m in chunk_msgs}
    return [m for m in prior if float(m.get("created_at") or 0) < start and str(m.get("_source_id")) not in seen]


def _memories_for_chunk(created: list[dict[str, Any]], chunk_msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """本次整理新写的记忆只挂给时间上重叠的那一段；没有时间信息的按旧口径都给。"""
    if not created or not chunk_msgs:
        return []
    start = float(chunk_msgs[0].get("created_at") or 0)
    end = float(chunk_msgs[-1].get("created_at") or 0)
    ids = {str(m.get("_source_id")) for m in chunk_msgs}
    picked = []
    for mem in created:
        refs = set(mem.get("source_message_ids") or [])
        lo, hi = mem.get("source_start_ts"), mem.get("source_end_ts")
        if refs & ids or lo is None or hi is None or (float(hi) >= start - 3600 and float(lo) <= end + 3600):
            picked.append(mem)
    return picked


def _context_text(work: NarrativeWork, msgs: list[dict[str, Any]], ai_name: str, user_name: str) -> tuple[str, list]:
    lines, used, kept = [], 0, []
    for msg in reversed(msgs):
        if not str(msg.get("content") or "").strip():
            continue
        line = transcript_line(work, msg, ai_name, user_name)
        if used + len(line) + 1 > CARRYOVER_CHAR_BUDGET:
            break
        lines.append(line)
        kept.append(msg)
        used += len(line) + 1
    lines.reverse()
    kept.reverse()
    return "\n".join(lines), kept


async def broadcast(work: NarrativeWork, change: str | None, chapter_id: str, run_info: dict[str, Any]) -> None:
    try:
        from ws import manager

        if change and chapter_id:
            await manager.broadcast({"type": work.changed_event, "data": {"action": change, "id": chapter_id}})
        if run_info:
            await manager.broadcast({"type": work.digest_event, "data": run_info})
    except Exception:
        pass


async def _history_sort_order(db, work: NarrativeWork) -> int:
    """补写旧日的新篇按发生时间排在已有篇章之前：第一次取最前一篇之前留出的位置，之后依次往后排。"""
    raw = await store.get_state(db, work, HISTORY_NEXT_SORT)
    if raw is not None:
        return int(raw)
    row = await (await db.execute(f"SELECT COALESCE(MIN(sort_order), 1) FROM {work.table('chapters')}")).fetchone()
    return int(row[0]) - 10000


def _estimate_session_chars(messages: list[dict[str, Any]]) -> int:
    return sum(len(str(m.get("content") or "")) for m in messages)


async def _run_writing_session(
    work: NarrativeWork,
    rt: runtime_mod.Runtime,
    prompt: str,
) -> tuple[str, Optional[dict[str, Any]], set[str], set[str]]:
    """执行单段续写会话：无需查询时 1 次模型调用直出；按需支持只读历史记忆与原文探索循环。"""
    from diary import diary_response_error

    session_messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    explored_source_ids: set[str] = set()
    explored_memory_ids: set[str] = set()
    current_max_rounds = EXPLORE_INITIAL_ROUNDS
    session_max_chars = max(EXPLORE_SESSION_MAX_CHARS, len(prompt) + 60000)
    explore_rounds_used = 0
    total_turns = 0
    max_total_turns = EXPLORE_HARD_MAX_ROUNDS + 4
    format_retried = False

    try:
        while total_turns < max_total_turns:
            total_turns += 1
            raw = await rt.invoke(session_messages)
            error_reason = diary_response_error(raw)
            if error_reason:
                return error_reason, None, explored_source_ids, explored_memory_ids

            payload = parse_payload(raw)
            if payload is not None:
                return "", payload, explored_source_ids, explored_memory_ids

            explore_obj = parse_explore_action(raw)
            if explore_obj is None:
                if explore_rounds_used == 0 or format_retried:
                    return (
                        f"{work.book_title}续写返回内容不是可解析的 JSON",
                        None,
                        explored_source_ids,
                        explored_memory_ids,
                    )
                format_retried = True
                session_messages.append({"role": "assistant", "content": str(raw or "")[:2500]})
                session_messages.append({
                    "role": "user",
                    "content": (
                        "请只输出一个合法 JSON 对象：继续查询请输出 "
                        '{"action":"explore","tool":"search_memory|open_source","args":{...}}，'
                        '结束写作请输出 {"decision":"skip|new_chapter|append_reflection",...}。'
                    ),
                })
                continue

            action = explore_obj["action"]
            if action == "extend":
                try:
                    req_extra = max(1, min(12, int(explore_obj.get("extra_rounds") or 4)))
                except (TypeError, ValueError):
                    req_extra = 4
                if _estimate_session_chars(session_messages) >= session_max_chars:
                    ext_note = "当前上下文已接近容量上限，不便再延长查询；请直接根据已有材料输出最终续写 JSON。"
                elif current_max_rounds >= EXPLORE_HARD_MAX_ROUNDS:
                    ext_note = f"已达到本次续写最大安全查询轮数（{EXPLORE_HARD_MAX_ROUNDS} 轮）；请直接根据已有材料输出最终续写 JSON。"
                else:
                    new_cap = min(EXPLORE_HARD_MAX_ROUNDS, current_max_rounds + req_extra)
                    added = new_cap - current_max_rounds
                    current_max_rounds = new_cap
                    ext_note = f"已批准增加 {added} 轮查询（剩余参考轮数：{max(0, current_max_rounds - explore_rounds_used)}），请继续。"
                session_messages.append({"role": "assistant", "content": str(raw or "")})
                session_messages.append({"role": "user", "content": f"[查询轮数延展回执]\n{ext_note}"})
                continue

            # action == "explore"
            if explore_rounds_used >= current_max_rounds:
                session_messages.append({"role": "assistant", "content": str(raw or "")})
                session_messages.append({
                    "role": "user",
                    "content": (
                        "本段续写的只读查询轮数已用完，不再执行新的查询。"
                        "请直接根据本次待评估聊天原文与已查到的材料，输出最终续写 JSON（decision 取 skip / new_chapter / append_reflection）。"
                    ),
                })
                final_raw = await rt.invoke(session_messages)
                final_err = diary_response_error(final_raw)
                if final_err:
                    return final_err, None, explored_source_ids, explored_memory_ids
                final_payload = parse_payload(final_raw)
                if final_payload is None:
                    return (
                        f"{work.book_title}续写返回内容不是可解析的 JSON",
                        None,
                        explored_source_ids,
                        explored_memory_ids,
                    )
                return "", final_payload, explored_source_ids, explored_memory_ids

            tool_name = str(explore_obj.get("tool") or "").strip()
            tool_args = explore_obj.get("args") if isinstance(explore_obj.get("args"), dict) else {}
            if tool_name not in READONLY_MEMORY_TOOLS:
                tool_out: dict[str, Any] = {
                    "ok": False,
                    "error": f"不支持的只读查询工具：{tool_name}（仅支持 search_memory 和 open_source）",
                }
            else:
                try:
                    tool_out = await execute_readonly_memory_tool(work.actor, tool_name, tool_args)
                except Exception as exc:
                    tool_out = {"ok": False, "error": f"查询失败（{type(exc).__name__}）：{exc}"}

            if isinstance(tool_out, dict) and tool_out.get("ok"):
                _collect_explored_refs(tool_name, tool_out, explored_source_ids, explored_memory_ids)

            explore_rounds_used += 1
            extra_note = ""
            want_more = bool(explore_obj.get("need_more_rounds", False))
            raw_extra = explore_obj.get("extra_rounds")
            try:
                req_extra = int(raw_extra or 0)
            except (TypeError, ValueError):
                req_extra = 0
            if want_more or req_extra > 0:
                delta = max(1, min(12, req_extra or 4))
                if _estimate_session_chars(session_messages) < session_max_chars and current_max_rounds < EXPLORE_HARD_MAX_ROUNDS:
                    new_cap = min(EXPLORE_HARD_MAX_ROUNDS, current_max_rounds + delta)
                    if new_cap > current_max_rounds:
                        extra_note = f"已顺延 {new_cap - current_max_rounds} 轮查询；"
                        current_max_rounds = new_cap

            serialized = json.dumps(tool_out, ensure_ascii=False)
            if len(serialized) > EXPLORE_TOOL_RESULT_MAX_CHARS:
                serialized = (
                    serialized[:EXPLORE_TOOL_RESULT_MAX_CHARS]
                    + "……（结果超出单轮预算，可缩小查询范围或用 open_source 配合 before_n=0, after_n=0 读取单条完整原文）"
                )
            session_messages.append({"role": "assistant", "content": str(raw or "")})
            remaining = max(0, current_max_rounds - explore_rounds_used)
            fail_note = (
                "本次查询未能取得结果；你可以换关键词重试，或直接依据现有材料决定新写、追加「后来」或跳过。"
                if not (isinstance(tool_out, dict) and tool_out.get("ok"))
                else "如需继续核对可再次查询；信息足够时请直接按原格式输出最终续写 JSON。"
            )
            ctx_warn = (
                "当前上下文已较满，建议尽快收束写作；"
                if _estimate_session_chars(session_messages) >= int(session_max_chars * 0.85)
                else ""
            )
            session_messages.append({
                "role": "user",
                "content": (
                    f"[只读查询结果 · {tool_name}]\n{serialized}\n\n"
                    f"（{extra_note}{ctx_warn}剩余参考查询轮数：{remaining}。{fail_note}）"
                ),
            })
        return (
            f"{work.book_title}续写探索轮数超出上限且未输出最终决策",
            None,
            explored_source_ids,
            explored_memory_ids,
        )
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}", None, explored_source_ids, explored_memory_ids


async def _evaluate_chunk(work: NarrativeWork, rt: runtime_mod.Runtime, chunk: list[tuple[dict, str]], *,
                          created_memories: list[dict[str, Any]], mode: str, advance: bool,
                          allow_carryover: bool, track: Track = MAIN, rooms: set[str] | None = None) -> dict[str, Any]:
    """评估一段原文：给出有效决定（含主动跳过）时记录并推进进度；调用失败或结果无效时只记一条失败，进度不动。"""
    chunk_msgs = [m for m, _ in chunk]
    lines = [line for _, line in chunk if line]
    now = time.time()
    history = track is HISTORY
    async with store.connect() as db:
        db.row_factory = aiosqlite.Row
        await store.ensure_schema(db, work)
        await db.commit()
        cursor = await load_cursor(db, work, track)
        if not lines:
            if advance:
                await save_cursor(db, work, chunk_msgs, now, cursor, track)
                await db.commit()
            return _result("skipped", reason="本段没有可读文本内容", run=None, message=f"{work.book_title}本段无可写文本")
        prior = await _carryover(db, work, chunk_msgs, track, rooms) if allow_carryover else []
        context_text, context_msgs = _context_text(work, prior, rt.ai_name, rt.user_name)
        memories = _memories_for_chunk(created_memories, chunk_msgs)
        try:
            found = await sources.memories_in_range(
                db, work, float(chunk_msgs[0].get("created_at") or 0), float(chunk_msgs[-1].get("created_at") or 0),
            )
        except (sqlite3.OperationalError, ValueError):
            found = []
        known = {m["id"] for m in memories if m.get("id")}
        memories += [m for m in found if m["id"] not in known]
        around = await _history_sort_order(db, work) if history else None
        ctx = await book_context(db, work, around=around)
        await db.commit()

    prompt = build_prompt(work, ai_name=rt.ai_name, user_name=rt.user_name, persona_block=rt.persona_block,
                          transcript_text="\n".join(lines), context_text=context_text,
                          created_memories=memories, ctx=ctx, now_ts=now, extra_note=HISTORY_NOTE if history else "")
    error_reason, payload, explored_source_ids, explored_memory_ids = await _run_writing_session(work, rt, prompt)

    start_ts = float(chunk_msgs[0].get("created_at") or 0)
    end_ts = float(chunk_msgs[-1].get("created_at") or 0)
    async with store.connect() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await load_cursor(db, work, track)
            if error_reason or payload is None:
                info = await record_run(db, work, mode=mode, decision="error", reason=error_reason or "续写调用失败",
                                        chapter_id="", chapter_title="", start_ts=start_ts, end_ts=end_ts,
                                        message_count=len(chunk_msgs), memory_count=len(memories),
                                        model=rt.model_label, now=time.time())
                await db.commit()
                result = _result("error", ok=False, reason=error_reason[:300], run=info,
                                 message=f"{work.book_title}续写阶段失败：{error_reason[:120]}")
                change = None
            else:
                if advance and cursor and not any(_after_cursor(m, cursor) for m in chunk_msgs):
                    # 另一处已经评估过这一段（例如手动补写与自动整理撞车），不再重复写。
                    await db.rollback()
                    return _result("skipped", reason="这一段已经评估过", run=None,
                                   message=f"{work.book_title}这一段已经评估过")
                if history:
                    ctx["insert_sort_order"] = await _history_sort_order(db, work)
                result, change = await apply_decision(
                    db, work, payload=payload, mode=mode, model=rt.model_label, chunk_msgs=chunk_msgs,
                    allowed_msgs=chunk_msgs + context_msgs, created_memories=memories, ctx=ctx, now=time.time(),
                    explored_source_ids=explored_source_ids, explored_memory_ids=explored_memory_ids,
                )
                if result["decision"] != "error":
                    if advance:
                        await save_cursor(db, work, chunk_msgs, time.time(), cursor, track)
                    if history and result["decision"] == "written":
                        await store.set_state(db, work, HISTORY_NEXT_SORT, str(ctx["insert_sort_order"] + 1))
                await db.commit()
        except Exception:
            await db.rollback()
            raise
    await broadcast(work, change, result.get("chapter_id") or "", result.get("run") or {})
    return result


def _read_failed(work: NarrativeWork, exc: Exception, results: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """原文读不出来：本轮到此为止，进度停在最后一段成功评估处；还剩多少读不出来，所以不报“已补完”。"""
    failure = _result("error", ok=False, reason="读取原文失败", run=None,
                      message=f"{work.book_title}读取原文失败，进度不动，下次再接着评估")
    print(f"[narrative] {exc}")
    return {**_combine([*(results or []), failure], work, None), "read_failed": True}


def _combine(results: list[dict[str, Any]], work: NarrativeWork, pending_left: int | None) -> dict[str, Any]:
    if not results:
        return _result("skipped", reason="没有可供判断的对话原文", run=None,
                       message=f"{work.book_title}暂无新对话需要评估", pending_left=pending_left)
    errors = [r for r in results if r["decision"] == "error"]
    wrote = [r for r in results if r["decision"] in ("written", "reflection_added")]
    main = wrote[0] if wrote else (errors[0] if errors else results[-1])
    combined = {**main, "chunks": len(results), "pending_left": pending_left, "failed": bool(errors)}
    if len(wrote) > 1:
        combined["message"] = "；".join(r["message"] for r in wrote)
    if wrote and errors:
        combined["message"] += "；另有一段续写失败，留待下次继续"
    return combined


async def _count_pending(db, work: NarrativeWork, track: Track, upper_ts: float | None,
                         rooms: set[str] | None = None) -> int:
    cursor = await load_cursor(db, work, track)
    rows = await pending_messages(db, work, cursor, upper_ts=upper_ts, limit=COUNT_LIMIT, rooms=rooms)
    return len(rows)


async def _run_track(work: NarrativeWork, rt: runtime_mod.Runtime, *, track: Track, upper_ts: float | None,
                     batch: list[dict[str, Any]] | None, created_memories: list[dict[str, Any]], mode: str,
                     max_chunks: int | None, rooms: set[str] | None = None) -> dict[str, Any]:
    """沿一条进度按时间顺序评估连续的原文段；遇到失败立刻停下，进度停在最后一段成功评估处。"""
    results: list[dict[str, Any]] = []
    try:
        return await _walk_track(work, rt, results, track=track, upper_ts=upper_ts, batch=batch,
                                 created_memories=created_memories, mode=mode, max_chunks=max_chunks, rooms=rooms)
    except sources.SourceReadError as exc:
        return _read_failed(work, exc, results)


async def _walk_track(work: NarrativeWork, rt: runtime_mod.Runtime, results: list[dict[str, Any]], *, track: Track,
                      upper_ts: float | None, batch: list[dict[str, Any]] | None,
                      created_memories: list[dict[str, Any]], mode: str, max_chunks: int | None,
                      rooms: set[str] | None) -> dict[str, Any]:
    while max_chunks is None or len(results) < max_chunks:
        async with store.connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await load_cursor(db, work, track)
            pending, complete = await pending_window(db, work, cursor, upper_ts=upper_ts, batch=batch, rooms=rooms)
        if not pending:
            break
        chunks = split_chunks(work, pending, rt.ai_name, rt.user_name)
        if not complete and len(chunks) > 1:
            # 读取被条数上限截断时，最后一段可能还没读全，留给下一轮从截断处重新切段。
            chunks = chunks[:-1]
        for chunk in chunks:
            if max_chunks is not None and len(results) >= max_chunks:
                break
            result = await _evaluate_chunk(work, rt, chunk, created_memories=created_memories, mode=mode,
                                           advance=True, allow_carryover=True, track=track, rooms=rooms)
            results.append(result)
            if result["decision"] == "error":
                async with store.connect() as db:
                    left = await _count_pending(db, work, track, upper_ts, rooms)
                return _combine(results, work, left)
    async with store.connect() as db:
        left = await _count_pending(db, work, track, upper_ts, rooms)
    return _combine(results, work, left)


async def _run_pending(work: NarrativeWork, rt: runtime_mod.Runtime, *, upper_ts: float | None,
                       batch: list[dict[str, Any]] | None, created_memories: list[dict[str, Any]],
                       mode: str) -> dict[str, Any]:
    async with _lock(work):
        async with store.connect() as db:
            db.row_factory = aiosqlite.Row
            await store.ensure_schema(db, work)
            await db.commit()
            try:
                cursor = await load_cursor(db, work)
            except sources.SourceReadError as exc:
                return _read_failed(work, exc)
            if cursor is None:
                if not batch:
                    return _result("skipped", reason="还没有续写进度", run=None,
                                   message=f"{work.book_title}还没有续写进度，等下一次记忆整理后开始")
                # 第一次启用：只从这一批开始，不回头补写全部历史；起点先落库，首段失败也不会丢。
                first = min(float(m.get("created_at") or 0) for m in batch)
                await store.set_state(db, work, CURSOR_TS, repr(first - 1e-3))
                await store.set_state(db, work, CURSOR_IDS, "[]")
                await db.commit()
        return await _run_track(work, rt, track=MAIN, upper_ts=upper_ts, batch=batch,
                                created_memories=created_memories, mode=mode, max_chunks=MAX_CHUNKS_PER_RUN)


async def continue_from_digest(work: NarrativeWork, rt: runtime_mod.Runtime, *, batch_msgs: list[dict[str, Any]],
                               created_memories: list[dict[str, Any]], forced: bool = False) -> dict[str, Any]:
    """记忆整理成功后调用：评估进度到本批末尾之间所有还没评估的原文。"""
    if not batch_msgs:
        return _result("skipped", reason="没有可供判断的对话原文", run=None,
                       message=f"{work.book_title}暂无新对话需要评估")
    upper = max(float(m.get("created_at") or 0) for m in batch_msgs)
    if not forced and not is_capability_enabled(work.capability):
        try:
            await skip_while_disabled(work, upper, batch_msgs)
        except sources.SourceReadError as exc:
            return _read_failed(work, exc)
        return _result("skipped", reason="自动续写未开启", run=None, message=f"{work.book_title}自动续写未开启")
    return await _run_pending(work, rt, upper_ts=upper, batch=batch_msgs, created_memories=created_memories,
                              mode="digest")


async def skip_while_disabled(work: NarrativeWork, upper_ts: float,
                              batch: list[dict[str, Any]] | None = None) -> None:
    """开关关着时整理过的原文不再回头补写，和改造前“关了就不写”的口径一致。"""
    async with store.connect() as db:
        db.row_factory = aiosqlite.Row
        await store.ensure_schema(db, work)
        cursor = await load_cursor(db, work)
        if cursor is not None and cursor[0] >= upper_ts:
            return
        skipped = await pending_messages(db, work, cursor, upper_ts=upper_ts, batch=batch, limit=COUNT_LIMIT) \
            if cursor is not None else list(batch or [])
        at_upper = await sources.fetch_messages(db, work, after_ts=upper_ts - 1e-3, up_to_ts=upper_ts, limit=50)
        at_upper += [m for m in batch or [] if float(m.get("created_at") or 0) == upper_ts]
        # 有意不续写的范围也留一条记录，进度的每一段都能对上是评估过还是按设置跳过。
        start_ts = min((float(m.get("created_at") or 0) for m in skipped), default=upper_ts)
        await record_run(db, work, mode="disabled", decision="skipped", reason="自动续写关闭期间整理的原文，按设置不续写",
                         chapter_id="", chapter_title="", start_ts=start_ts, end_ts=upper_ts,
                         message_count=len(skipped), memory_count=0, model="", now=time.time())
        await save_cursor(db, work, sorted(at_upper, key=lambda m: float(m.get("created_at") or 0)) or
                          [{"created_at": upper_ts, "_source_id": ""}], time.time(), cursor)
        await db.commit()


async def continue_pending(work: NarrativeWork, rt: runtime_mod.Runtime | None = None) -> dict[str, Any]:
    """手动续办：评估进度到记忆整理位置之间还没评估的原文（之前失败或中断留下的）。"""
    rt = rt or await runtime_mod.runtime_for(work)
    async with store.connect() as db:
        anchor = await runtime_mod.digest_anchor(db, work)
    if anchor <= 0:
        return _result("skipped", reason="记忆还没有整理过", run=None, message=f"{work.book_title}暂无已整理的对话")
    return await _run_pending(work, rt, upper_ts=anchor, batch=None, created_memories=[], mode="pending")


async def continue_history(work: NarrativeWork, *, upper_ts: float, rooms: set[str] | None = None,
                           rt: runtime_mod.Runtime | None = None) -> dict[str, Any]:
    """一次性补写旧日：从最早的原文起，按时间评估到 upper_ts 之前，失败即停，再次运行从停下处接着评估。"""
    rt = rt or await runtime_mod.runtime_for(work)
    async with _lock(work):
        async with store.connect() as db:
            await store.ensure_schema(db, work)
            if await load_cursor(db, work, HISTORY) is None:
                await store.set_state(db, work, HISTORY.cursor_ts, repr(0.0))
                await store.set_state(db, work, HISTORY.cursor_ids, "[]")
            await db.commit()
        result = await _run_track(work, rt, track=HISTORY, upper_ts=upper_ts, batch=None, created_memories=[],
                                  mode="history", max_chunks=None, rooms=rooms)
    result["complete"] = not result.get("failed") and result.get("pending_left", 0) == 0
    return result


async def evaluate_messages(work: NarrativeWork, msgs: list[dict[str, Any]], *, mode: str,
                            rt: runtime_mod.Runtime | None = None) -> dict[str, Any]:
    """对一组指定原文做一次评估（手动从近期续写），不移动进度。"""
    rt = rt or await runtime_mod.runtime_for(work)
    async with _lock(work):
        chunks = split_chunks(work, msgs, rt.ai_name, rt.user_name)
        results = []
        done = 0
        for chunk in chunks[:MAX_CHUNKS_PER_RUN]:
            result = await _evaluate_chunk(work, rt, chunk, created_memories=[], mode=mode, advance=False,
                                           allow_carryover=False)
            results.append(result)
            if result["decision"] == "error":
                break
            done += 1
        return _combine(results, work, sum(len(c) for c in chunks[done:]))


async def continue_recent(work: NarrativeWork, days: int = 3, *, rt: runtime_mod.Runtime | None = None) -> dict[str, Any]:
    """从最近 N 天、上次成篇之后的原文出发，手动重读评估一次。"""
    window = max(1, min(int(days or 3), 14))
    since = time.time() - window * 86400
    async with store.connect() as db:
        db.row_factory = aiosqlite.Row
        await store.ensure_schema(db, work)
        await db.commit()
        floor = max(since, await store.get_state_float(db, work, "last_written_end_ts"))
        msgs = await sources.fetch_messages(db, work, after_ts=floor, limit=FETCH_LIMIT, newest=True)
    if not msgs:
        return _result("skipped", reason=f"最近 {window} 天内没有尚未写进{work.book_title}的新对话", run=None,
                       message=f"最近 {window} 天内暂无新的未写入对话")
    return await evaluate_messages(work, msgs, mode="recent", rt=rt)


async def status(work: NarrativeWork, limit: int = 12) -> dict[str, Any]:
    """书页「记忆续写」面板：开关、整理与评估进度、最近判断与整理记录。"""
    async with store.connect() as db:
        db.row_factory = aiosqlite.Row
        await store.ensure_schema(db, work)
        await db.commit()
        anchor = await runtime_mod.digest_anchor(db, work)
        cursor = await load_cursor(db, work)
        waiting = await pending_messages(db, work, cursor, upper_ts=anchor, limit=COUNT_LIMIT) if cursor and anchor else []
        undigested = await sources.fetch_messages(db, work, after_ts=anchor, limit=COUNT_LIMIT)
        last_written = await store.get_state_float(db, work, "last_written_end_ts")
        row = await (await db.execute(
            f"SELECT COUNT(*) FROM {work.table('chapters')} WHERE source_key LIKE ? AND status <> 'archived'",
            (f"{work.digest_key_prefix}%",),
        )).fetchone()
        runs = []
        for r in await (await db.execute(
            f"SELECT id, mode, decision, reason, chapter_id, chapter_title, source_start_ts, source_end_ts, "
            f"message_count, memory_count, model, created_at FROM {work.table('digest_runs')} "
            "ORDER BY created_at DESC LIMIT ?", (max(1, min(int(limit or 12), 50)),),
        )).fetchall():
            item = dict(r)
            item["created_label"] = format_ts(item.get("created_at") or 0)
            runs.append(item)
        events = await store.recent_index_events(db, work, 12)
    return {
        "enabled": is_capability_enabled(work.capability),
        "anchor_ts": anchor,
        "anchor_label": format_ts(anchor) if anchor > 0 else "从未整理",
        "pending_count": len(undigested),
        "awaiting_count": len(waiting),
        "evaluated_label": format_ts(cursor[0]) if cursor else "尚未开始",
        "last_written_end_ts": last_written,
        "last_written_label": format_ts(last_written) if last_written > 0 else "尚无续写记录",
        "digest_chapter_count": int(row[0]) if row else 0,
        "runs": runs,
        "index_events": events,
    }
