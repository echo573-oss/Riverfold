import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import re
import time
import uuid
from weakref import WeakKeyDictionary
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiosqlite

from ai_providers import simple_ai_call
from config import DEFAULT_MODEL, load_worldbook, save_worldbook
from database import get_db
import resident_scenes as scenes
import residents
from persona_micro_anchor import (
    get_micro_anchor,
    is_micro_anchor_enabled,
    run_micro_anchor_review,
)
from persona_traits import (
    ACTOR_CONNOR,
    ACTOR_MAIN_AI,
    EVOLUTION_ACTORS,
    MAX_CONFIRMED_TRAITS,
    PROMOTE_THRESHOLD,
    _fetch_actor_rows,
    apply_trait_operations,
    apply_trait_operations_in_tx,
    ensure_persona_traits_table,
    list_actor_traits,
    restore_actor_traits_snapshot,
    rollback_actor_traits_diff,
    snapshot_actor_traits,
)


BEIJING_TZ = ZoneInfo("Asia/Shanghai")
REVIEW_HOUR = 12
REVIEW_MINUTE = 40
EVOLUTION_RUN_RETENTION_SECONDS = 30 * 24 * 60 * 60
SCHEDULED_MAX_RETRY_ATTEMPTS = 3
SCHEDULED_RETRY_BACKOFF_SECONDS = (300.0, 900.0)
_INFLIGHT_LOCKS_BY_LOOP: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, list]] = WeakKeyDictionary()
_TERMINAL_FAILURE_PATTERNS = (
    "unsupported persona actor",
    "unknown model",
    "未配置",
    "api key",
    "invalid_api_key",
    "unauthorized",
    "forbidden",
    "permission denied",
)


@asynccontextmanager
async def acquire_inflight_lock(key: tuple):
    """按事件循环隔离并自动清理的在途单飞锁。"""
    loop = asyncio.get_running_loop()
    bucket = _INFLIGHT_LOCKS_BY_LOOP.get(loop)
    if bucket is None:
        bucket = {}
        _INFLIGHT_LOCKS_BY_LOOP[loop] = bucket
    entry = bucket.get(key)
    if entry is None:
        entry = [asyncio.Lock(), 0]
        bucket[key] = entry
    lock = entry[0]
    entry[1] += 1
    try:
        async with lock:
            yield
    finally:
        entry[1] -= 1
        if entry[1] <= 0 and bucket.get(key) is entry:
            bucket.pop(key, None)


def _is_terminal_failure_error(error: str | None) -> bool:
    lower = str(error or "").strip().lower()
    if not lower:
        return False
    return any(pat in lower for pat in _TERMINAL_FAILURE_PATTERNS)


def _format_retry_wait(seconds: float) -> str:
    sec = max(1, int(round(seconds)))
    if sec >= 60:
        mins = max(1, (sec + 59) // 60)
        return f"约 {mins} 分钟"
    return f"{sec} 秒"


async def check_scheduled_window_gate(
    db,
    *,
    table: str,
    actor: str,
    start_ts: float,
    end_ts: float,
    terminal_success_statuses: tuple[str, ...],
    now: float | None = None,
) -> tuple[str, dict | None]:
    """判定定时窗口是否已完成、可立即补跑、退避等待或已达重试上限。"""
    if table not in ("persona_evolution_runs", "persona_micro_anchor_runs"):
        raise ValueError(f"Unsupported scheduled table: {table}")
    db.row_factory = aiosqlite.Row
    cur = await db.execute(
        f"SELECT id, status, error, created_at FROM {table} "
        "WHERE actor=? AND trigger='scheduled' AND window_start_ts=? AND window_end_ts=? "
        "ORDER BY created_at DESC, rowid DESC",
        (actor, start_ts, end_ts),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return "ready", None
    for row in rows:
        if row.get("status") in terminal_success_statuses:
            return "done", row
    failed_rows = [row for row in rows if row.get("status") == "failed"]
    if not failed_rows:
        return "ready", None
    latest = failed_rows[0]
    failed_count = len(failed_rows)
    if _is_terminal_failure_error(latest.get("error")) or failed_count >= SCHEDULED_MAX_RETRY_ATTEMPTS:
        return "exhausted", {
            **latest,
            "failed_count": failed_count,
            "max_retries": SCHEDULED_MAX_RETRY_ATTEMPTS,
        }
    backoff_idx = min(max(0, failed_count - 1), len(SCHEDULED_RETRY_BACKOFF_SECONDS) - 1)
    backoff_sec = SCHEDULED_RETRY_BACKOFF_SECONDS[backoff_idx]
    cur_now = float(now if now is not None else time.time())
    elapsed = cur_now - float(latest.get("created_at") or 0)
    if elapsed < backoff_sec:
        return "backoff", {
            **latest,
            "failed_count": failed_count,
            "max_retries": SCHEDULED_MAX_RETRY_ATTEMPTS,
            "retry_after_seconds": max(1.0, backoff_sec - elapsed),
        }
    return "ready", None

_AI_SECTION_LABELS = [
    ("identity_core", "核心身份"),
    ("relationship_core", "关系锚点"),
    ("personality_core", "人格与判断"),
    ("communication_style", "表达与互动方式"),
    ("boundaries_and_forbidden", "边界与禁令"),
    ("relationship_protocol", "协议边界"),
    ("tool_and_capability_rules", "能力与工具规则"),
    ("prompt_hygiene_rules", "提示边界"),
    ("evolution_notes", "进化备注"),
]
_AI_SECTION_KEYS = [key for key, _ in _AI_SECTION_LABELS]
_AI_SECTION_LABEL_MAP = dict(_AI_SECTION_LABELS)
_CONNOR_SECTION_LABEL_MAP = {**_AI_SECTION_LABEL_MAP, "evolution_notes": "用户信息"}


def _require_actor(actor: str) -> str:
    actor = (actor or "").strip() or ACTOR_MAIN_AI
    if actor not in EVOLUTION_ACTORS:
        raise ValueError(f"Unsupported persona evolution actor: {actor}")
    return actor


def _section_label_map_for_actor(actor: str) -> dict[str, str]:
    return _CONNOR_SECTION_LABEL_MAP if _require_actor(actor) == ACTOR_CONNOR else _AI_SECTION_LABEL_MAP


def _section_labels_for_actor(actor: str) -> list[tuple[str, str]]:
    labels = _section_label_map_for_actor(actor)
    return [(key, labels.get(key, label)) for key, label in _AI_SECTION_LABELS]


def _chatroom_config() -> dict:
    from chatroom import load_chatroom_config

    return load_chatroom_config()


def _save_chatroom_config(cfg: dict) -> None:
    from chatroom import save_chatroom_config

    save_chatroom_config(cfg)


def _chatroom_names() -> tuple[str, str, str]:
    try:
        from chatroom import get_chatroom_names

        return get_chatroom_names()
    except Exception:
        wb = load_worldbook()
        cfg = _chatroom_config()
        return (
            wb.get("user_name") or "user",
            wb.get("ai_name") or "AI",
            cfg.get("connor_name") or "AI",
        )


def _actor_display_names(actor: str) -> dict:
    user_name, ai_name, connor_name = _chatroom_names()
    target_name = connor_name if actor == ACTOR_CONNOR else ai_name
    other_name = ai_name if actor == ACTOR_CONNOR else connor_name
    return {
        "user_name": user_name,
        "target_name": target_name,
        "main_ai_name": ai_name,
        "connor_name": connor_name,
        "other_ai_name": other_name,
    }


def _now_bj() -> datetime:
    return datetime.now(BEIJING_TZ)


def _as_bj(dt: datetime | None = None) -> datetime:
    current = dt or _now_bj()
    if current.tzinfo is None:
        return current.replace(tzinfo=BEIJING_TZ)
    return current.astimezone(BEIJING_TZ)


def _ts(dt: datetime) -> float:
    return dt.timestamp()


def _fmt_ts(ts_value: float) -> str:
    return datetime.fromtimestamp(float(ts_value), BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _window_label(start_ts: float, end_ts: float) -> str:
    return f"{_fmt_ts(start_ts)} ~ {_fmt_ts(end_ts)}"


def current_test_window(now: datetime | None = None) -> tuple[float, float, str]:
    current = _as_bj(now)
    start = current.replace(hour=REVIEW_HOUR, minute=REVIEW_MINUTE, second=0, microsecond=0)
    if current < start:
        start -= timedelta(days=1)
    return _ts(start), _ts(current), _window_label(_ts(start), _ts(current))


def previous_closed_window(now: datetime | None = None) -> tuple[float, float, str]:
    current = _as_bj(now)
    end = current.replace(hour=REVIEW_HOUR, minute=REVIEW_MINUTE, second=0, microsecond=0)
    if current <= end:
        end -= timedelta(days=1)
    start = end - timedelta(days=1)
    return _ts(start), _ts(end), _window_label(_ts(start), _ts(end))


def today_closed_window_if_due(now: datetime | None = None) -> tuple[float, float, str] | None:
    """若当前已过今天 12:40，返回刚闭合的 [昨天 12:40, 今天 12:40) 窗口，否则返回 None。"""
    current = _as_bj(now)
    today_boundary = current.replace(hour=REVIEW_HOUR, minute=REVIEW_MINUTE, second=0, microsecond=0)
    if current < today_boundary:
        return None
    start = today_boundary - timedelta(days=1)
    return _ts(start), _ts(today_boundary), _window_label(_ts(start), _ts(today_boundary))


def date_window(date_text: str, now: datetime | None = None) -> tuple[float, float, str]:
    value = (date_text or "").strip()
    try:
        day = datetime.strptime(value[:10], "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("日期格式需要是 YYYY-MM-DD。") from exc
    start = datetime(day.year, day.month, day.day, REVIEW_HOUR, REVIEW_MINUTE, 0, tzinfo=BEIJING_TZ)
    current = _as_bj(now)
    if start > current:
        raise ValueError("不能复盘未来日期。")
    end = min(start + timedelta(days=1), current)
    return _ts(start), _ts(end), _window_label(_ts(start), _ts(end))


def _seconds_until_next_review(now: datetime | None = None) -> float:
    current = _as_bj(now)
    target = current.replace(hour=REVIEW_HOUR, minute=REVIEW_MINUTE, second=2, microsecond=0)
    if current >= target:
        target += timedelta(days=1)
    return max(1.0, (target - current).total_seconds())


def _seconds_until_next_5() -> float:
    return _seconds_until_next_review()


def _run_id() -> str:
    return f"pe_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"


def _item_id(run_id: str, msg_id: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", msg_id or "")
    return f"{run_id}_{safe[:80]}"


def _feedback_fingerprint(feedback_items: list[dict]) -> str:
    if not feedback_items:
        return ""
    payload = [
        {
            "source": item.get("source") or "",
            "message_id": item.get("message_id") or "",
            "rating": item.get("rating") or "",
            "reason": item.get("reason") or "",
            "feedback_updated_at": item.get("feedback_updated_at") or 0,
        }
        for item in feedback_items
    ]
    payload.sort(key=lambda item: (item["source"], item["message_id"]))
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _evolution_input_fingerprint(feedback_items: list[dict], daily_memory_summaries: list[dict]) -> str:
    if not feedback_items:
        return ""
    payload = {
        "feedback": [
            {
                "source": item.get("source") or "",
                "message_id": item.get("message_id") or "",
                "rating": item.get("rating") or "",
                "reason": item.get("reason") or "",
                "feedback_updated_at": item.get("feedback_updated_at") or 0,
            }
            for item in feedback_items
        ],
        "daily_memory_summaries": [
            {
                "id": item.get("id") or "",
                "source_start_ts": item.get("source_start_ts") or 0,
                "source_end_ts": item.get("source_end_ts") or 0,
                "summary": item.get("summary") or "",
            }
            for item in daily_memory_summaries
        ],
    }
    payload["feedback"].sort(key=lambda item: (item["source"], item["message_id"]))
    payload["daily_memory_summaries"].sort(key=lambda item: (item["source_start_ts"], item["id"]))
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _safe_short(text: str, limit: int = 900) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "..."


def _json_list(value) -> list:
    if isinstance(value, list):
        return value
    if not value:
        return []
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _context_key(source: str, msg_id: str) -> str:
    return f"{source}:{msg_id}"


def _context_item(row: aiosqlite.Row, source: str, relation: str, user_name: str) -> dict:
    room_title = row["title"] if "title" in row.keys() and row["title"] else ""
    if not room_title:
        room_title = "私聊" if source == "main_private" else "群聊"
    return {
        "id": _context_key(source, row["id"]),
        "source": source,
        "room": room_title,
        "speaker": user_name,
        "time": _fmt_ts(row["created_at"]),
        "created_at": row["created_at"],
        "relation": relation,
        "text": _safe_short(row["content"], 500),
    }


async def _timeline_user_neighbor(
    db,
    actor: str,
    created_at: float,
    relation: str,
    user_name: str,
) -> dict | None:
    before = relation == "previous_user"
    op = "<" if before else ">"
    order = "DESC" if before else "ASC"
    actor = _require_actor(actor)
    # 聊天室里只取本人当时在场的消息：别的居民的单聊、本人不在的群聊都不进人格演化。
    if actor == ACTOR_CONNOR:
        cur = await db.execute(
            f"""
            SELECT id, content, created_at, title, source FROM (
                SELECT m.id, m.content, m.created_at, r.title, 'connor_private' AS source
                FROM chatroom_messages m
                JOIN chatroom_rooms r ON r.id = m.room_id
                WHERE {scenes.history_filter(residents.COMPANION, scenes.DIRECT)}
                  AND m.sender='user' AND m.created_at {op} ?
                UNION ALL
                SELECT m.id, m.content, m.created_at, r.title, 'group' AS source
                FROM chatroom_messages m
                JOIN chatroom_rooms r ON r.id = m.room_id
                WHERE {scenes.history_filter(residents.COMPANION, scenes.GROUP)}
                  AND m.sender='user' AND m.created_at {op} ?
            )
            ORDER BY created_at {order} LIMIT 1
            """,
            (created_at, created_at),
        )
    else:
        cur = await db.execute(
            f"""
            SELECT id, content, created_at, title, source FROM (
                SELECT m.id, m.content, m.created_at, c.title, 'main_private' AS source
                FROM messages m
                LEFT JOIN conversations c ON c.id = m.conv_id
                WHERE m.role='user' AND m.created_at {op} ?
                UNION ALL
                SELECT m.id, m.content, m.created_at, r.title, 'group' AS source
                FROM chatroom_messages m
                JOIN chatroom_rooms r ON r.id = m.room_id
                WHERE {scenes.history_filter(residents.PRIMARY, scenes.GROUP)}
                  AND m.sender='user' AND m.created_at {op} ?
            )
            ORDER BY created_at {order} LIMIT 1
            """,
            (created_at, created_at),
        )
    row = await cur.fetchone()
    if not row:
        return None
    return _context_item(row, row["source"], relation, user_name)


async def _timeline_user_context(db, actor: str, created_at: float, user_name: str) -> list[dict]:
    context = []
    for relation in ("previous_user", "next_user"):
        item = await _timeline_user_neighbor(db, actor, created_at, relation, user_name)
        if item:
            context.append(item)
    return context


async def fetch_main_ai_feedback(start_ts: float, end_ts: float) -> list[dict]:
    wb = load_worldbook()
    user_name = wb.get("user_name") or "用户"
    ai_name = wb.get("ai_name") or "AI"
    items: list[dict] = []
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, conv_id, role, content, created_at, ai_feedback_rating, "
            "ai_feedback_reason, ai_feedback_updated_at FROM messages "
            "WHERE role='assistant' "
            "AND ai_feedback_rating IN ('like','dislike') "
            "AND COALESCE(ai_feedback_reason, '') != '' "
            "AND ai_feedback_updated_at >= ? AND ai_feedback_updated_at < ? "
            "ORDER BY ai_feedback_updated_at ASC",
            (start_ts, end_ts),
        )
        for row in await cur.fetchall():
            data = dict(row)
            items.append(
                {
                    "source": "main_private",
                    "message_id": data["id"],
                    "conv_id": data["conv_id"],
                    "room_id": "",
                    "room_title": "私聊",
                    "speaker": ai_name,
                    "rating": data["ai_feedback_rating"],
                    "reason": data["ai_feedback_reason"],
                    "message_content": data["content"],
                    "message_created_at": data["created_at"],
                    "feedback_updated_at": data["ai_feedback_updated_at"],
                    "context": await _timeline_user_context(db, ACTOR_MAIN_AI, data["created_at"], user_name),
                }
            )

        cur = await db.execute(
            "SELECT m.id, m.room_id, r.title AS room_title, m.sender, m.content, m.created_at, "
            "m.ai_feedback_rating, m.ai_feedback_reason, m.ai_feedback_updated_at "
            "FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id "
            "WHERE r.type='group' AND m.sender='aion' "
            "AND m.ai_feedback_rating IN ('like','dislike') "
            "AND COALESCE(m.ai_feedback_reason, '') != '' "
            "AND m.ai_feedback_updated_at >= ? AND m.ai_feedback_updated_at < ? "
            "ORDER BY m.ai_feedback_updated_at ASC",
            (start_ts, end_ts),
        )
        for row in await cur.fetchall():
            data = dict(row)
            items.append(
                {
                    "source": "group",
                    "message_id": data["id"],
                    "conv_id": "",
                    "room_id": data["room_id"],
                    "room_title": data.get("room_title") or "群聊",
                    "speaker": ai_name,
                    "rating": data["ai_feedback_rating"],
                    "reason": data["ai_feedback_reason"],
                    "message_content": data["content"],
                    "message_created_at": data["created_at"],
                    "feedback_updated_at": data["ai_feedback_updated_at"],
                    "context": await _timeline_user_context(db, ACTOR_MAIN_AI, data["created_at"], user_name),
                }
            )
    items.sort(key=lambda item: item.get("feedback_updated_at") or 0)
    return items


async def fetch_connor_feedback(start_ts: float, end_ts: float) -> list[dict]:
    names = _actor_display_names(ACTOR_CONNOR)
    user_name = names["user_name"]
    connor_name = names["target_name"]
    items: list[dict] = []
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT m.id, m.room_id, r.title AS room_title, r.type AS room_type, "
            "m.sender, m.content, m.created_at, m.ai_feedback_rating, "
            "m.ai_feedback_reason, m.ai_feedback_updated_at "
            "FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id "
            "WHERE r.type IN ('group','connor_1v1') AND m.sender='connor' "
            "AND m.ai_feedback_rating IN ('like','dislike') "
            "AND COALESCE(m.ai_feedback_reason, '') != '' "
            "AND m.ai_feedback_updated_at >= ? AND m.ai_feedback_updated_at < ? "
            "ORDER BY m.ai_feedback_updated_at ASC",
            (start_ts, end_ts),
        )
        for row in await cur.fetchall():
            data = dict(row)
            source = "connor_private" if data.get("room_type") == "connor_1v1" else "group"
            items.append(
                {
                    "source": source,
                    "message_id": data["id"],
                    "conv_id": "",
                    "room_id": data["room_id"],
                    "room_title": data.get("room_title") or ("private" if source == "connor_private" else "group"),
                    "speaker": connor_name,
                    "rating": data["ai_feedback_rating"],
                    "reason": data["ai_feedback_reason"],
                    "message_content": data["content"],
                    "message_created_at": data["created_at"],
                    "feedback_updated_at": data["ai_feedback_updated_at"],
                    "context": await _timeline_user_context(db, ACTOR_CONNOR, data["created_at"], user_name),
                }
            )
    items.sort(key=lambda item: item.get("feedback_updated_at") or 0)
    return items


async def fetch_daily_memory_summaries(start_ts: float, end_ts: float, limit: int = 12) -> list[dict]:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, content, created_at, source_start_ts, source_end_ts, importance, unresolved "
            "FROM memories "
            "WHERE type='digest' "
            "AND COALESCE(source_start_ts, created_at) < ? "
            "AND COALESCE(source_end_ts, created_at) >= ? "
            "ORDER BY COALESCE(source_start_ts, created_at) ASC, created_at ASC "
            "LIMIT ?",
            (end_ts, start_ts, limit),
        )
        rows = await cur.fetchall()
    result = []
    for row in rows:
        result.append(
            {
                "id": row["id"],
                "time_range": _window_label(
                    row["source_start_ts"] or row["created_at"],
                    row["source_end_ts"] or row["created_at"],
                ),
                "source_start_ts": row["source_start_ts"] or row["created_at"],
                "source_end_ts": row["source_end_ts"] or row["created_at"],
                "summary": _safe_short(row["content"] or "", 600),
                "importance": row["importance"],
                "unresolved": bool(row["unresolved"]),
            }
        )
    return result


async def fetch_connor_daily_memory_summaries(start_ts: float, end_ts: float, limit: int = 12) -> list[dict]:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, room_id, content, created_at, source_start_ts, source_end_ts, importance, unresolved "
            "FROM chatroom_memories "
            "WHERE scope='connor' "
            "AND COALESCE(source_start_ts, created_at) < ? "
            "AND COALESCE(source_end_ts, created_at) >= ? "
            "ORDER BY COALESCE(source_start_ts, created_at) ASC, created_at ASC "
            "LIMIT ?",
            (end_ts, start_ts, limit),
        )
        rows = await cur.fetchall()
    result = []
    for row in rows:
        result.append(
            {
                "id": row["id"],
                "room_id": row["room_id"],
                "time_range": _window_label(
                    row["source_start_ts"] or row["created_at"],
                    row["source_end_ts"] or row["created_at"],
                ),
                "source_start_ts": row["source_start_ts"] or row["created_at"],
                "source_end_ts": row["source_end_ts"] or row["created_at"],
                "summary": _safe_short(row["content"] or "", 600),
                "importance": row["importance"],
                "unresolved": bool(row["unresolved"]),
            }
        )
    return result


async def fetch_actor_feedback(actor: str, start_ts: float, end_ts: float) -> list[dict]:
    actor = _require_actor(actor)
    if actor == ACTOR_CONNOR:
        return await fetch_connor_feedback(start_ts, end_ts)
    return await fetch_main_ai_feedback(start_ts, end_ts)


async def fetch_actor_daily_memory_summaries(actor: str, start_ts: float, end_ts: float) -> list[dict]:
    actor = _require_actor(actor)
    if actor == ACTOR_CONNOR:
        return await fetch_connor_daily_memory_summaries(start_ts, end_ts)
    return await fetch_daily_memory_summaries(start_ts, end_ts)


async def _main_ai_model() -> str:
    cfg = _chatroom_config()
    configured_model = (cfg.get("aion_model") or "").strip()
    if configured_model:
        return configured_model
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT model FROM conversations ORDER BY updated_at DESC LIMIT 1")
        row = await cur.fetchone()
    return (row["model"] if row and row["model"] else DEFAULT_MODEL) or DEFAULT_MODEL


async def _actor_model(actor: str) -> str:
    actor = _require_actor(actor)
    if actor == ACTOR_CONNOR:
        cfg = _chatroom_config()
        return (cfg.get("connor_model") or "Codex").strip() or "Codex"
    return await _main_ai_model()


async def _call_actor_model(actor: str, messages: list[dict], model_key: str) -> str:
    actor = _require_actor(actor)
    if actor == ACTOR_CONNOR:
        from chatroom import simple_connor_cli_call

        prompt = "\n\n".join(str(message.get("content") or "") for message in messages)
        result = await simple_connor_cli_call(prompt, model_key=model_key)
        if result is None:
            raise RuntimeError("connor model returned empty response")
        return result
    return await simple_ai_call(messages, model_key, temperature=0.2)


def _extract_json(text: str) -> dict:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start : end + 1]
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("AI response is not a JSON object")
    return parsed


def _compile_ai_persona_sections(sections: dict, actor: str = ACTOR_MAIN_AI) -> str:
    parts = []
    for key, label in _section_labels_for_actor(actor):
        value = (sections.get(key) or "").strip()
        if value:
            parts.append(f"[{label}]\n{value}")
    return "\n\n".join(parts)


def _clean_section_heading(heading: str) -> str:
    label = re.sub(r"^#{1,6}\s*", "", heading or "").strip()
    label = re.sub(r"^\*\*|\*\*$", "", label).strip()
    return label.lower()


def _section_bucket_for_heading(heading: str, user_name: str = "") -> str:
    text = (heading or "").lower()
    bare = _clean_section_heading(heading)
    user_label = (user_name or "").strip().lower()
    if any(
        key in text
        for key in ("用户信息", "用户资料", "用户档案", "用户设定", "user info", "user profile")
    ):
        return "evolution_notes"
    if user_label and (
        bare == user_label
        or (
            user_label in bare
            and any(key in bare for key in ("信息", "资料", "档案", "设定", "profile"))
        )
    ):
        return "evolution_notes"
    if any(key in text for key in ("协议", "protocol")):
        return "relationship_protocol"
    if any(key in text for key in ("prompt", "system", "叙事", "安全")):
        return "prompt_hygiene_rules"
    if any(key in text for key in ("能力", "工具", "tool")):
        return "tool_and_capability_rules"
    if any(key in text for key in ("边界", "禁止", "forbidden", "boundary")):
        return "boundaries_and_forbidden"
    if any(key in text for key in ("说话", "表达", "互动", "情绪", "提醒", "communication")):
        return "communication_style"
    if any(key in text for key in ("人格", "性格", "判断", "personality")):
        return "personality_core"
    if any(key in text for key in ("关系", "锚点", "relationship")):
        return "relationship_core"
    if any(key in text for key in ("身份", "identity")):
        return "identity_core"
    return "evolution_notes"


def _migrate_persona_sections_from_text(text: str, user_name: str = "") -> dict:
    clean = (text or "").replace("\r\n", "\n").strip()
    result = {key: "" for key in _AI_SECTION_KEYS}
    if not clean:
        return result
    heading_re = re.compile(r"(?m)^(#{1,6}\s+.+|\*\*[^*\n]+\*\*)\s*$")
    matches = list(heading_re.finditer(clean))
    if not matches:
        result["identity_core"] = clean
        return result
    intro = clean[: matches[0].start()].strip()
    if intro:
        result["identity_core"] = intro
    for idx, match in enumerate(matches):
        heading = match.group(1).strip()
        body_start = match.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(clean)
        body = clean[body_start:body_end].strip()
        if not body:
            continue
        key = _section_bucket_for_heading(heading, user_name=user_name)
        block = f"{heading}\n{body}".strip()
        result[key] = (result[key] + "\n\n" + block).strip() if result[key] else block
    return result


def _current_ai_sections(wb: dict) -> dict:
    current = dict(wb.get("ai_persona_sections") or {})
    for key in _AI_SECTION_KEYS:
        current.setdefault(key, "")
    return {key: str(current.get(key) or "") for key in _AI_SECTION_KEYS}


def _current_connor_sections(cfg: dict | None = None) -> dict:
    cfg = cfg or _chatroom_config()
    current = dict(cfg.get("connor_persona_sections") or {})
    if not any(str(current.get(key) or "").strip() for key in _AI_SECTION_KEYS):
        user_name, _, _ = _chatroom_names()
        current = _migrate_persona_sections_from_text(cfg.get("connor_persona") or "", user_name=user_name)
    for key in _AI_SECTION_KEYS:
        current.setdefault(key, "")
    return {key: str(current.get(key) or "") for key in _AI_SECTION_KEYS}


def _current_actor_sections(actor: str) -> dict:
    actor = _require_actor(actor)
    if actor == ACTOR_CONNOR:
        return _current_connor_sections()
    return _current_ai_sections(load_worldbook())


def _iter_json_objects(text: str) -> list[dict]:
    objects = []
    raw = text or ""
    start = None
    depth = 0
    in_string = False
    escape = False
    for idx, ch in enumerate(raw):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    parsed = json.loads(raw[start : idx + 1])
                    if isinstance(parsed, dict):
                        objects.append(parsed)
                except Exception:
                    pass
                start = None
    return objects


def _parse_response(raw_response: str) -> tuple[dict, str]:
    try:
        return _extract_json(raw_response), ""
    except Exception as exc:
        return {}, str(exc)


def _section_from_target(value: str) -> str:
    target = str(value or "").strip()
    for prefix in ("ai_persona_sections.", "connor_persona_sections.", "target_persona_sections."):
        if target.startswith(prefix):
            return target.split(".", 1)[1]
    return target


def _coerce_section_update(section: str, value, source: str, before_sections: dict) -> dict | None:
    key = _section_from_target(section)
    if key not in _AI_SECTION_KEYS:
        return None
    reason = ""
    action = "replace"
    content = None
    if isinstance(value, dict):
        action = str(value.get("action") or value.get("op") or "replace").strip().lower()
        reason = _safe_short(str(value.get("reason") or value.get("why") or ""), 600)
        if action in {"delete", "clear", "remove"}:
            content = ""
        elif "content" in value:
            content = value.get("content")
        elif "after" in value:
            content = value.get("after")
        elif "value" in value:
            content = value.get("value")
        elif "text" in value:
            content = value.get("text")
    else:
        content = value
    if content is None:
        return None
    content = str(content).strip()
    if action == "append":
        existing = (before_sections.get(key) or "").strip()
        content = (existing + "\n\n" + content).strip() if existing and content else content
    return {
        "section": key,
        "content": content,
        "reason": reason,
        "source": source,
    }


def _add_update(updates: dict, update: dict | None) -> None:
    if update:
        updates[update["section"]] = update


def _collect_section_updates(parsed: dict, raw_response: str, before_sections: dict) -> dict:
    updates: dict[str, dict] = {}

    section_updates = parsed.get("section_updates") or parsed.get("ai_persona_section_updates")
    if isinstance(section_updates, dict):
        for section, value in section_updates.items():
            _add_update(updates, _coerce_section_update(section, value, "section_updates", before_sections))
    elif isinstance(section_updates, list):
        for item in section_updates:
            if not isinstance(item, dict):
                continue
            section = item.get("section") or item.get("key") or item.get("target")
            _add_update(updates, _coerce_section_update(section, item, "section_updates", before_sections))

    after_sections = parsed.get("ai_persona_sections_after") or parsed.get("ai_persona_after")
    if isinstance(after_sections, dict):
        for section, value in after_sections.items():
            _add_update(updates, _coerce_section_update(section, value, "ai_persona_sections_after", before_sections))

    for patch in parsed.get("patches") or []:
        if not isinstance(patch, dict):
            continue
        target = patch.get("target") or patch.get("section")
        _add_update(updates, _coerce_section_update(target, patch, "patches", before_sections))

    if not parsed:
        for obj in _iter_json_objects(raw_response):
            section = obj.get("section") or obj.get("key") or obj.get("target")
            if section:
                _add_update(updates, _coerce_section_update(section, obj, "partial_json_object", before_sections))
            for key in _AI_SECTION_KEYS:
                if key in obj:
                    _add_update(updates, _coerce_section_update(key, obj[key], "partial_json_object", before_sections))

    return updates


def _preview_text(text: str, limit: int = 220) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return _safe_short(" / ".join(lines), limit)


def _diff_sections(
    before_sections: dict,
    after_sections: dict,
    updates: dict,
    actor: str = ACTOR_MAIN_AI,
) -> list[dict]:
    diffs = []
    label_map = _section_label_map_for_actor(actor)
    for key in _AI_SECTION_KEYS:
        before = (before_sections.get(key) or "").strip()
        after = (after_sections.get(key) or "").strip()
        if before == after:
            continue
        if before and not after:
            action = "cleared"
        elif after and not before:
            action = "added"
        else:
            action = "modified"
        diffs.append(
            {
                "section": key,
                "label": label_map.get(key, key),
                "action": action,
                "before_preview": _preview_text(before),
                "after_preview": _preview_text(after),
                "reason": _safe_short((updates.get(key) or {}).get("reason") or "", 600),
                "source": (updates.get(key) or {}).get("source") or "",
            }
        )
    return diffs


def _apply_section_updates(actor: str, before_sections: dict, updates: dict) -> tuple[dict, list[dict]]:
    actor = _require_actor(actor)
    after_sections = dict(before_sections)
    for key, update in updates.items():
        if key in _AI_SECTION_KEYS:
            after_sections[key] = str(update.get("content") or "").strip()
    diffs = _diff_sections(before_sections, after_sections, updates, actor=actor)
    if not diffs:
        return after_sections, []
    if actor == ACTOR_CONNOR:
        cfg = _chatroom_config()
        cfg["connor_persona_sections"] = after_sections
        cfg["connor_persona"] = _compile_ai_persona_sections(after_sections, actor=actor)
        _save_chatroom_config(cfg)
    else:
        wb = load_worldbook()
        wb["ai_persona_sections"] = after_sections
        wb["ai_persona"] = _compile_ai_persona_sections(after_sections, actor=actor)
        save_worldbook(wb)
    return after_sections, diffs


def _context_payload(feedback_items: list[dict]) -> tuple[list[dict], dict[str, list[dict]]]:
    pool_by_id: dict[str, dict] = {}
    refs_by_msg: dict[str, list[dict]] = {}
    for item in feedback_items:
        refs = []
        for ctx in item.get("context") or []:
            ctx_id = ctx.get("id")
            if not ctx_id:
                continue
            if ctx_id not in pool_by_id:
                pool_by_id[ctx_id] = {
                    "id": ctx_id,
                    "source": ctx.get("source") or "",
                    "room": ctx.get("room") or "",
                    "speaker": ctx.get("speaker") or "",
                    "time": ctx.get("time") or "",
                    "text": ctx.get("text") or "",
                }
            refs.append({"relation": ctx.get("relation") or "", "context_id": ctx_id})
        refs_by_msg[item["message_id"]] = refs
    pool = sorted(
        pool_by_id.values(),
        key=lambda ctx: ctx.get("time") or "",
    )
    return pool, refs_by_msg


async def _fetch_recent_evolution_context(actor: str, limit: int = 2) -> list[dict]:
    """读取最近几次复盘摘要与变更，供本轮复盘延续脉络、减少前后摇摆。"""
    actor = _require_actor(actor)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT window_label, status, summary, diff_json, rolled_back_at "
            "FROM persona_evolution_runs "
            "WHERE actor=? AND status IN ('applied', 'reviewed') AND rolled_back_at IS NULL "
            "ORDER BY created_at DESC LIMIT ?",
            (actor, limit),
        )
        rows = await cur.fetchall()
    history = []
    for row in rows:
        try:
            diffs = json.loads(row["diff_json"] or "[]")
        except Exception:
            diffs = []
        history.append(
            {
                "window": row["window_label"] or "",
                "status": row["status"] or "",
                "summary": _safe_short(row["summary"] or "", 300),
                "changes": [
                    {
                        "action": d.get("action") or "",
                        "after": _safe_short(d.get("after_preview") or "", 120),
                        "reason": _safe_short(d.get("reason") or "", 160),
                    }
                    for d in (diffs if isinstance(diffs, list) else [])[:6]
                    if isinstance(d, dict)
                ],
            }
        )
    return history


def _collect_trait_ops(parsed: dict, raw_response: str) -> list[dict]:
    raw_ops = parsed.get("trait_ops") or parsed.get("operations") or parsed.get("trait_updates")
    if isinstance(raw_ops, list):
        return [dict(item) for item in raw_ops if isinstance(item, dict)]
    if not parsed:
        ops: list[dict] = []
        for obj in _iter_json_objects(raw_response):
            if isinstance(obj.get("trait_ops"), list):
                ops.extend(dict(item) for item in obj["trait_ops"] if isinstance(item, dict))
            elif obj.get("op") or obj.get("action"):
                ops.append(dict(obj))
        return ops
    return []


def _build_prompt(
    actor: str,
    feedback_items: list[dict],
    window_label: str,
    daily_memory_summaries: list[dict] | None = None,
    *,
    current_traits: dict | None = None,
    current_micro_anchor: str = "",
    recent_runs: list[dict] | None = None,
) -> list[dict]:
    wb = load_worldbook()
    actor = _require_actor(actor)
    names = _actor_display_names(actor)
    ai_name = names["target_name"]
    user_name = names["user_name"]
    if actor == ACTOR_CONNOR:
        cfg = _chatroom_config()
        ai_sections = _current_connor_sections(cfg)
        compiled_ai_persona = _compile_ai_persona_sections(ai_sections, actor=actor)
        ai_persona_text = compiled_ai_persona or cfg.get("connor_persona") or ""
    else:
        ai_persona_text = wb.get("ai_persona") or ""
    timeline_context, context_refs = _context_payload(feedback_items)
    traits_state = current_traits or {"confirmed": [], "observing": []}
    payload = {
        "target_actor": actor,
        "window": window_label,
        "ai_name": ai_name,
        "target_ai_name": ai_name,
        "other_ai_name": names["other_ai_name"],
        "user_name": user_name,
        "base_persona_readonly": _safe_short(ai_persona_text, 2400),
        "current_micro_anchor": current_micro_anchor or "",
        "traits_policy": {
            "max_confirmed": MAX_CONFIRMED_TRAITS,
            "promote_threshold": PROMOTE_THRESHOLD,
            "categories": {"habit": "相处习惯", "boundary": "沟通雷点", "stance": "立场倾向"},
        },
        "current_traits": {
            "confirmed": [
                {
                    "id": item.get("id"),
                    "category": item.get("category"),
                    "text": item.get("text"),
                    "evidence_count": item.get("evidence_count"),
                }
                for item in (traits_state.get("confirmed") or [])
            ],
            "observing": [
                {
                    "id": item.get("id"),
                    "category": item.get("category"),
                    "text": item.get("text"),
                    "evidence_count": item.get("evidence_count"),
                }
                for item in (traits_state.get("observing") or [])
            ],
        },
        "recent_evolution_context": recent_runs or [],
        "daily_memory_summaries": daily_memory_summaries or [],
        "timeline_context": timeline_context,
        "feedback": [
            {
                "source": item["source"],
                "room": item["room_title"],
                "message_id": item["message_id"],
                "message_time": _fmt_ts(item["message_created_at"]),
                "rating": item["rating"],
                "reason": item["reason"],
                "message": _safe_short(item["message_content"], 900),
                "timeline_context_refs": context_refs.get(item["message_id"], []),
            }
            for item in feedback_items
        ],
    }
    instruction = f"""
你是 {ai_name}。请你以恋人的身份，根据这次 {user_name} 对你回复的赞/踩和原因，结合你自己的近期脉络，做一次温和而克制的习惯复盘。

重要原则：
1. 不要改写底层手写人设（base_persona_readonly 只读背景），也不要覆盖整段文字；你只通过「结构化习惯条目（trait_ops）」做单条增、改、合并或淡出。
2. 观察区 → 转正机制：
   - 第 1 次出现的新信号或单日反馈，优先用 op="observe" 放进观察区，不要一次情绪化反馈就直接定死；
   - 当观察区或已转正里已有同类/相近条目被再次印证时，用 op="reinforce"（填上对应的 trait_id），累计确认达到 {PROMOTE_THRESHOLD} 次会自动转正；
   - 单条内容应凝练成不超过 80 字的相处习惯/雷点/立场倾向，严禁写具体台词例句或套话模板，只写方向、边界和分寸；
   - 已转正条目上限 {MAX_CONFIRMED_TRAITS} 条。若接近或达到上限，请先用 op="merge"（合并同类项）或 op="retire"（淡出过时条目）腾出位置。
3. 参考 recent_evolution_context 中的最近 1～2 次复盘脉络，避免仅因一条偶发反馈就推翻前几天刚建立的稳定认知。
4. daily_memory_summaries 是这个 12:40 窗口内你自己的记忆库摘要，只用于理解当天语境；timeline_context 只包含上一条/下一条用户发言。
5. 如果这次反馈比较零散、或现有条目与观察区已经覆盖，请设 should_update=false、trait_ops=[]。
6. 如果你对习惯条目做了改动，请写 user_message，用第一人称对 {user_name} 简短说说你复盘后的感受。
7. 你始终保留自己的判断与立场，不必机械迎合每一条反馈，只需沉淀那些真正让这段关系更舒服、让你更像自己的部分。

只返回 JSON，不要 Markdown：
{{
  "summary": "以{ai_name}身份视角进行本轮反馈复盘摘要",
  "preference_insights": ["观察到的偏好或雷点"],
  "should_update": true,
  "user_message": "如果 should_update 为 true，这里写给伴侣看的话",
  "trait_ops": [
    {{
      "op": "observe",
      "trait_id": "如果是 reinforce/update/retire 填对应 id；observe 留空",
      "source_ids": ["仅 merge 时填写要合并的两个或多个 id"],
      "category": "habit",
      "text": "凝练的单条习惯/雷点/倾向（<=80字）",
      "reason": "为什么新增/强化/调整/合并/淡出"
    }}
  ]
}}
"""
    return [
        {"role": "user", "content": instruction.strip()},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
    ]


async def _insert_run_rows(
    db,
    *,
    actor: str,
    run_id: str,
    trigger: str,
    status: str,
    model: str,
    start_ts: float,
    end_ts: float,
    window_label: str,
    feedback_items: list[dict],
    summary: str = "",
    patches: list[dict] | None = None,
    before_sections: dict | None = None,
    after_sections: dict | None = None,
    diffs: list[dict] | None = None,
    feedback_fingerprint: str = "",
    daily_memory_summaries: list[dict] | None = None,
    user_message: str = "",
    raw_response: str = "",
    error: str = "",
    auto_applied: int = 0,
    run_kind: str = "traits",
    now: float | None = None,
) -> None:
    ts = float(now if now is not None else time.time())
    await db.execute(
        "INSERT INTO persona_evolution_runs ("
        "id, actor, trigger, status, model, window_start_ts, window_end_ts, window_label, "
        "feedback_count, summary, patch_json, user_message, raw_response, error, auto_applied, "
        "before_json, after_json, diff_json, feedback_fingerprint, daily_memory_json, "
        "run_kind, created_at, updated_at, applied_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            actor,
            trigger,
            status,
            model,
            start_ts,
            end_ts,
            window_label,
            len(feedback_items),
            summary,
            json.dumps(diffs if diffs is not None else (patches or []), ensure_ascii=False),
            user_message,
            raw_response,
            error,
            1 if auto_applied else 0,
            json.dumps(before_sections or {}, ensure_ascii=False),
            json.dumps(after_sections or {}, ensure_ascii=False),
            json.dumps(diffs or [], ensure_ascii=False),
            feedback_fingerprint,
            json.dumps(daily_memory_summaries or [], ensure_ascii=False),
            run_kind,
            ts,
            ts,
            ts if auto_applied else None,
        ),
    )
    for item in feedback_items:
        await db.execute(
            "INSERT INTO persona_evolution_items ("
            "id, run_id, source, message_id, conv_id, room_id, room_title, speaker, rating, reason, "
            "message_content, context_json, message_created_at, feedback_updated_at, created_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                _item_id(run_id, item["message_id"]),
                run_id,
                item["source"],
                item["message_id"],
                item.get("conv_id") or "",
                item.get("room_id") or "",
                item.get("room_title") or "",
                item.get("speaker") or "",
                item.get("rating") or "",
                item.get("reason") or "",
                item.get("message_content") or "",
                json.dumps(item.get("context") or [], ensure_ascii=False),
                item.get("message_created_at"),
                item.get("feedback_updated_at"),
                ts,
            ),
        )


async def _store_run(
    *,
    actor: str,
    run_id: str,
    trigger: str,
    status: str,
    model: str,
    start_ts: float,
    end_ts: float,
    window_label: str,
    feedback_items: list[dict],
    summary: str = "",
    patches: list[dict] | None = None,
    before_sections: dict | None = None,
    after_sections: dict | None = None,
    diffs: list[dict] | None = None,
    feedback_fingerprint: str = "",
    daily_memory_summaries: list[dict] | None = None,
    user_message: str = "",
    raw_response: str = "",
    error: str = "",
    auto_applied: int = 0,
    run_kind: str = "traits",
    db=None,
) -> None:
    actor = _require_actor(actor)
    now = time.time()
    kwargs = dict(
        actor=actor,
        run_id=run_id,
        trigger=trigger,
        status=status,
        model=model,
        start_ts=start_ts,
        end_ts=end_ts,
        window_label=window_label,
        feedback_items=feedback_items,
        summary=summary,
        patches=patches,
        before_sections=before_sections,
        after_sections=after_sections,
        diffs=diffs,
        feedback_fingerprint=feedback_fingerprint,
        daily_memory_summaries=daily_memory_summaries,
        user_message=user_message,
        raw_response=raw_response,
        error=error,
        auto_applied=auto_applied,
        run_kind=run_kind,
        now=now,
    )
    if db is not None:
        await _insert_run_rows(db, **kwargs)
        return
    async with get_db() as own_db:
        await _insert_run_rows(own_db, **kwargs)
        await own_db.commit()


async def cleanup_old_evolution_runs(
    actor: str = ACTOR_MAIN_AI,
    max_age_seconds: int = EVOLUTION_RUN_RETENTION_SECONDS,
) -> int:
    actor = _require_actor(actor)
    cutoff = time.time() - max_age_seconds
    async with get_db() as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM persona_evolution_runs WHERE actor=? AND created_at < ?",
            (actor, cutoff),
        )
        row = await cur.fetchone()
        count = int(row[0] or 0) if row else 0
        if not count:
            return 0
        await db.execute(
            "DELETE FROM persona_evolution_items WHERE run_id IN ("
            "SELECT id FROM persona_evolution_runs WHERE actor=? AND created_at < ?"
            ")",
            (actor, cutoff),
        )
        await db.execute(
            "DELETE FROM persona_evolution_runs WHERE actor=? AND created_at < ?",
            (actor, cutoff),
        )
        await db.commit()
        return count


async def _scheduled_run_gate(actor: str, start_ts: float, end_ts: float, label: str) -> dict | None:
    actor = _require_actor(actor)
    async with get_db() as db:
        decision, info = await check_scheduled_window_gate(
            db,
            table="persona_evolution_runs",
            actor=actor,
            start_ts=start_ts,
            end_ts=end_ts,
            terminal_success_statuses=("applied", "reviewed", "skipped"),
        )
    if decision == "ready":
        return None
    if decision == "done":
        return {
            "ok": True,
            "status": "duplicate",
            "run_id": (info or {}).get("id") or "",
            "message": "该窗口已经执行过。",
            "window_label": label,
        }
    if decision == "backoff":
        retry_after = float((info or {}).get("retry_after_seconds") or 0)
        return {
            "ok": True,
            "status": "retry_pending",
            "retry_after_seconds": round(retry_after, 1),
            "retry_count": int((info or {}).get("failed_count") or 0),
            "max_retries": SCHEDULED_MAX_RETRY_ATTEMPTS,
            "window_label": label,
            "message": f"该窗口上次自动复盘失败，将在 {_format_retry_wait(retry_after)} 后自动重试。",
        }
    return {
        "ok": False,
        "status": "retry_exhausted",
        "retry_count": int((info or {}).get("failed_count") or 0),
        "max_retries": SCHEDULED_MAX_RETRY_ATTEMPTS,
        "window_label": label,
        "message": "该窗口自动重试次数已达上限或遇到不可恢复配置错误，可手动点击「立即复盘」。",
    }


async def _scheduled_run_exists(actor: str, start_ts: float, end_ts: float) -> bool:
    actor = _require_actor(actor)
    async with get_db() as db:
        decision, _ = await check_scheduled_window_gate(
            db,
            table="persona_evolution_runs",
            actor=actor,
            start_ts=start_ts,
            end_ts=end_ts,
            terminal_success_statuses=("applied", "reviewed", "skipped"),
        )
        return decision in ("done", "exhausted", "backoff")


async def _fingerprint_for_run(db, run_id: str) -> str:
    cur = await db.execute(
        "SELECT source, message_id, rating, reason, feedback_updated_at "
        "FROM persona_evolution_items WHERE run_id=?",
        (run_id,),
    )
    rows = await cur.fetchall()
    return _feedback_fingerprint(
        [
            {
                "source": row[0],
                "message_id": row[1],
                "rating": row[2],
                "reason": row[3],
                "feedback_updated_at": row[4],
            }
            for row in rows
        ]
    )


async def _latest_run_for_feedback(actor: str, fingerprint: str, *, db=None) -> dict | None:
    if not fingerprint:
        return None
    actor = _require_actor(actor)
    if db is not None:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM persona_evolution_runs "
            "WHERE actor=? AND feedback_fingerprint=? AND status IN ('applied','reviewed') "
            "AND rolled_back_at IS NULL "
            "ORDER BY created_at DESC LIMIT 1",
            (actor, fingerprint),
        )
        row = await cur.fetchone()
        return dict(row) if row else None
    await normalize_evolution_fingerprints(actor)
    async with get_db() as own_db:
        own_db.row_factory = aiosqlite.Row
        cur = await own_db.execute(
            "SELECT * FROM persona_evolution_runs "
            "WHERE actor=? AND feedback_fingerprint=? AND status IN ('applied','reviewed') "
            "AND rolled_back_at IS NULL "
            "ORDER BY created_at DESC LIMIT 1",
            (actor, fingerprint),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def normalize_evolution_fingerprints(actor: str = ACTOR_MAIN_AI) -> int:
    actor = _require_actor(actor)
    cutoff = time.time() - EVOLUTION_RUN_RETENTION_SECONDS
    deleted = 0
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, status, auto_applied, feedback_count, feedback_fingerprint, rolled_back_at, created_at "
            "FROM persona_evolution_runs WHERE actor=? AND created_at >= ? "
            "ORDER BY created_at DESC, rowid DESC",
            (actor, cutoff),
        )
        rows = await cur.fetchall()
        seen: set[str] = set()
        delete_ids: list[str] = []
        for row in rows:
            if row["rolled_back_at"]:
                continue
            fingerprint = row["feedback_fingerprint"] or ""
            if not fingerprint and row["feedback_count"]:
                fingerprint = await _fingerprint_for_run(db, row["id"])
                if fingerprint:
                    await db.execute(
                        "UPDATE persona_evolution_runs SET feedback_fingerprint=? WHERE id=?",
                        (fingerprint, row["id"]),
                    )
            if not fingerprint or row["status"] not in ("applied", "reviewed"):
                continue
            if fingerprint in seen:
                # 绝不删掉已经实际应用过变更的 applied 历史记录，以免掩盖重复写入
                if row["status"] == "reviewed" and not int(row["auto_applied"] or 0):
                    delete_ids.append(row["id"])
            else:
                seen.add(fingerprint)
        for run_id in delete_ids:
            await db.execute("DELETE FROM persona_evolution_items WHERE run_id=?", (run_id,))
            await db.execute("DELETE FROM persona_evolution_runs WHERE id=?", (run_id,))
        if delete_ids:
            deleted = len(delete_ids)
        await db.commit()
    return deleted


async def run_persona_evolution(
    actor: str = ACTOR_MAIN_AI,
    trigger: str = "manual",
    window_mode: str = "current",
    window_date: str | None = None,
    _window_override: tuple[float, float, str] | None = None,
) -> dict:
    actor = _require_actor(actor)
    names = _actor_display_names(actor)
    target_name = names["target_name"]
    await cleanup_old_evolution_runs(actor)
    if _window_override is not None:
        start_ts, end_ts, label = _window_override
    elif window_date:
        start_ts, end_ts, label = date_window(window_date)
    elif window_mode == "previous":
        start_ts, end_ts, label = previous_closed_window()
    else:
        start_ts, end_ts, label = current_test_window()

    if trigger == "scheduled":
        gated = await _scheduled_run_gate(actor, start_ts, end_ts, label)
        if gated is not None:
            return gated

    feedback_items = await fetch_actor_feedback(actor, start_ts, end_ts)
    daily_memory_summaries = await fetch_actor_daily_memory_summaries(actor, start_ts, end_ts)
    model_key = await _actor_model(actor)
    feedback_fingerprint = _evolution_input_fingerprint(feedback_items, daily_memory_summaries)
    if not feedback_items:
        run_id = _run_id()
        if trigger != "scheduled":
            await _store_run(
                actor=actor,
                run_id=run_id,
                trigger=trigger,
                status="skipped",
                model=model_key,
                start_ts=start_ts,
                end_ts=end_ts,
                window_label=label,
                feedback_items=[],
                daily_memory_summaries=daily_memory_summaries,
                summary="本窗口没有带原因的赞/踩反馈，跳过。",
                run_kind="traits",
            )
        return {
            "ok": True,
            "status": "skipped",
            "run_id": run_id,
            "run_kind": "traits",
            "feedback_count": 0,
            "window_label": label,
            "message": "这个窗口里没有带原因的赞/踩反馈，已跳过。",
        }

    # 按 (actor, 指纹) 串行化在途请求，防止手动与定时复盘同时放行重复强化同一个特质
    async with acquire_inflight_lock(("traits", actor, feedback_fingerprint)):
        if trigger == "scheduled":
            gated = await _scheduled_run_gate(actor, start_ts, end_ts, label)
            if gated is not None:
                return gated

        duplicate_run = await _latest_run_for_feedback(actor, feedback_fingerprint)
        if duplicate_run:
            return {
                "ok": True,
                "status": "duplicate",
                "run_id": duplicate_run.get("id") or "",
                "run_kind": duplicate_run.get("run_kind") or "traits",
                "feedback_count": len(feedback_items),
                "window_label": duplicate_run.get("window_label") or label,
                "message": "这批带原因的反馈已经复盘过，已使用最近一次记录。",
            }

        run_id = _run_id()
        raw_response = ""
        diffs: list[dict] = []
        summary = ""
        user_message = ""
        status = "reviewed"
        auto_count = 0
        try:
            current_traits = await list_actor_traits(actor)
            current_anchor = await get_micro_anchor(actor)
            recent_runs = await _fetch_recent_evolution_context(actor, limit=2)
            raw_response = await _call_actor_model(
                actor,
                _build_prompt(
                    actor,
                    feedback_items,
                    label,
                    daily_memory_summaries,
                    current_traits=current_traits,
                    current_micro_anchor=current_anchor.get("content") or "",
                    recent_runs=recent_runs,
                ),
                model_key,
            )
            parsed, parse_error = _parse_response(raw_response)
            summary = _safe_short(str(parsed.get("summary") or ""), 1200)
            user_message = _safe_short(str(parsed.get("user_message") or ""), 1200)
            trait_ops = _collect_trait_ops(parsed, raw_response)
            should_update = bool(parsed.get("should_update", parsed.get("should_patch"))) or bool(trait_ops)
            feedback_date = _fmt_ts(end_ts)[:10]

            # 模型调用留在事务外；事务内再复核唯一性与窗口，并把特质变更与运行记录一次性提交
            duplicate_in_tx: dict | None = None
            scheduled_gate_in_tx: tuple[str, dict | None] = ("ready", None)
            async with get_db() as db:
                db.row_factory = aiosqlite.Row
                await ensure_persona_traits_table(db)
                await db.execute("BEGIN IMMEDIATE")
                try:
                    duplicate_in_tx = await _latest_run_for_feedback(actor, feedback_fingerprint, db=db)
                    if not duplicate_in_tx and trigger == "scheduled":
                        scheduled_gate_in_tx = await check_scheduled_window_gate(
                            db,
                            table="persona_evolution_runs",
                            actor=actor,
                            start_ts=start_ts,
                            end_ts=end_ts,
                            terminal_success_statuses=("applied", "reviewed", "skipped"),
                        )
                    if duplicate_in_tx or scheduled_gate_in_tx[0] != "ready":
                        await db.rollback()
                    else:
                        if should_update and trait_ops:
                            before_traits, after_traits, diffs = await apply_trait_operations_in_tx(
                                db,
                                actor,
                                trait_ops,
                                feedback_date=feedback_date,
                            )
                            auto_count = len(diffs)
                        else:
                            before_traits = await _fetch_actor_rows(db, actor, include_retired=False)
                            after_traits = list(before_traits)
                        if auto_count:
                            status = "applied"
                        elif parse_error and not parsed:
                            status = "failed"
                        else:
                            status = "reviewed"
                        if auto_count and not user_message:
                            user_message = f"{target_name} 已完成这次习惯复盘，并更新了沉淀条目。"
                        error = ""
                        if parse_error:
                            error = f"完整 JSON 解析失败；已应用可识别的部分。{parse_error}" if auto_count else parse_error
                        await _store_run(
                            actor=actor,
                            run_id=run_id,
                            trigger=trigger,
                            status=status,
                            model=model_key,
                            start_ts=start_ts,
                            end_ts=end_ts,
                            window_label=label,
                            feedback_items=feedback_items,
                            summary=summary,
                            patches=diffs,
                            before_sections={"traits": before_traits},
                            after_sections={"traits": after_traits},
                            diffs=diffs,
                            feedback_fingerprint=feedback_fingerprint,
                            daily_memory_summaries=daily_memory_summaries,
                            user_message=user_message,
                            raw_response=raw_response,
                            error=error,
                            auto_applied=auto_count,
                            run_kind="traits",
                            db=db,
                        )
                        await db.commit()
                except BaseException:
                    await db.rollback()
                    raise

            if duplicate_in_tx:
                return {
                    "ok": True,
                    "status": "duplicate",
                    "run_id": duplicate_in_tx.get("id") or "",
                    "run_kind": duplicate_in_tx.get("run_kind") or "traits",
                    "feedback_count": len(feedback_items),
                    "window_label": duplicate_in_tx.get("window_label") or label,
                    "message": "这批带原因的反馈已经复盘过，已使用最近一次记录。",
                }
            if trigger == "scheduled" and scheduled_gate_in_tx[0] != "ready":
                return await _scheduled_run_gate(actor, start_ts, end_ts, label) or {
                    "ok": True,
                    "status": "duplicate",
                    "window_label": label,
                    "message": "该窗口已经执行过。",
                }

            updated_traits = await list_actor_traits(actor)
            return {
                "ok": status != "failed",
                "status": status,
                "run_id": run_id,
                "run_kind": "traits",
                "feedback_count": len(feedback_items),
                "window_label": label,
                "summary": summary,
                "user_message": user_message,
                "patches": diffs,
                "diffs": diffs,
                "auto_applied_count": auto_count,
                "traits": updated_traits,
                "message": f"{target_name} 习惯复盘已完成。" if status != "failed" else f"{target_name} 习惯复盘未得到可应用的更新。",
            }
        except Exception as exc:
            try:
                await _store_run(
                    actor=actor,
                    run_id=run_id,
                    trigger=trigger,
                    status="failed",
                    model=model_key,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    window_label=label,
                    feedback_items=feedback_items,
                    feedback_fingerprint=feedback_fingerprint,
                    daily_memory_summaries=daily_memory_summaries,
                    raw_response=raw_response,
                    error=str(exc),
                    run_kind="traits",
                )
            except Exception:
                pass
            return {
                "ok": False,
                "status": "failed",
                "run_id": run_id,
                "run_kind": "traits",
                "feedback_count": len(feedback_items),
                "window_label": label,
                "error": str(exc),
                "message": f"{target_name} 习惯复盘失败。",
            }


async def list_evolution_runs(actor: str = ACTOR_MAIN_AI, limit: int = 30) -> list[dict]:
    actor = _require_actor(actor)
    await cleanup_old_evolution_runs(actor)
    await normalize_evolution_fingerprints(actor)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM persona_evolution_runs WHERE actor=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (actor, limit),
        )
        rows = await cur.fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["patches"] = json.loads(item.get("patch_json") or "[]")
        except Exception:
            item["patches"] = []
        try:
            item["diffs"] = json.loads(item.get("diff_json") or "[]")
        except Exception:
            item["diffs"] = []
        try:
            before_obj = json.loads(item.get("before_json") or "{}")
        except Exception:
            before_obj = {}
        try:
            after_obj = json.loads(item.get("after_json") or "{}")
        except Exception:
            after_obj = {}
        try:
            item["daily_memory_summaries"] = json.loads(item.get("daily_memory_json") or "[]")
        except Exception:
            item["daily_memory_summaries"] = []
        run_kind = item.get("run_kind") or ""
        if not run_kind:
            run_kind = "traits" if isinstance(before_obj, dict) and "traits" in before_obj else "sections"
        item["run_kind"] = run_kind
        if run_kind == "traits":
            item["before_traits"] = before_obj.get("traits", []) if isinstance(before_obj, dict) else []
            item["after_traits"] = after_obj.get("traits", []) if isinstance(after_obj, dict) else []
            item["before_sections"] = {}
            item["after_sections"] = {}
        else:
            item["before_sections"] = before_obj if isinstance(before_obj, dict) else {}
            item["after_sections"] = after_obj if isinstance(after_obj, dict) else {}
        item.pop("patch_json", None)
        item.pop("diff_json", None)
        item.pop("before_json", None)
        item.pop("after_json", None)
        item.pop("daily_memory_json", None)
        result.append(item)
    return result


async def rollback_evolution_run(actor: str, run_id: str) -> dict:
    """将习惯进化或历史人设进化记录一键回退到修改前（习惯回退仅撤销未冲突的受影响条目）。"""
    actor = _require_actor(actor)
    now = time.time()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await ensure_persona_traits_table(db)
        cur = await db.execute(
            "SELECT * FROM persona_evolution_runs WHERE actor=? AND id=? LIMIT 1",
            (actor, run_id),
        )
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "message": "记录不存在或已删除。"}
        if row["rolled_back_at"] if "rolled_back_at" in row.keys() else None:
            return {"ok": False, "message": "这条记录已经回退过了。"}
        try:
            before_obj = json.loads(row["before_json"] or "{}")
        except Exception:
            before_obj = {}
        try:
            after_obj = json.loads(row["after_json"] or "{}")
        except Exception:
            after_obj = {}
        run_kind = (row["run_kind"] if "run_kind" in row.keys() else "") or ""
        if not run_kind:
            run_kind = "traits" if isinstance(before_obj, dict) and "traits" in before_obj else "sections"

        if run_kind == "traits" or (isinstance(before_obj, dict) and "traits" in before_obj):
            if row["status"] != "applied":
                return {"ok": False, "message": "这条记录没有可回退的习惯变更。"}
            before_traits = before_obj.get("traits") if isinstance(before_obj, dict) else None
            after_traits = after_obj.get("traits") if isinstance(after_obj, dict) else None
            if not isinstance(before_traits, list) or not isinstance(after_traits, list):
                return {"ok": False, "message": "这条旧记录缺少差量快照，为避免误删其他习惯暂不支持直接回退。"}
            await db.execute("BEGIN IMMEDIATE")
            try:
                rb = await rollback_actor_traits_diff(
                    db,
                    actor,
                    before_traits,
                    after_traits,
                    now=now,
                )
                if not rb.get("ok"):
                    await db.rollback()
                    return {
                        "ok": False,
                        "status": "conflict" if rb.get("conflict") else "error",
                        "conflict": bool(rb.get("conflict")),
                        "conflicts": rb.get("conflicts") or [],
                        "message": rb.get("message") or "无法回退这条习惯复盘记录。",
                    }
                upd = await db.execute(
                    "UPDATE persona_evolution_runs SET rolled_back_at=?, updated_at=? "
                    "WHERE actor=? AND id=? AND rolled_back_at IS NULL",
                    (now, now, actor, run_id),
                )
                if int(upd.rowcount or 0) != 1:
                    await db.rollback()
                    return {"ok": False, "message": "这条记录已经回退过了。"}
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
            return {
                "ok": True,
                "run_id": run_id,
                "run_kind": run_kind,
                "rolled_back_at": now,
                "message": "已安全回退本次涉及的习惯变更，后来新增的手工习惯已保留。",
                "traits": await list_actor_traits(actor),
                "reverted_count": rb.get("reverted_count", 0),
            }

        if isinstance(before_obj, dict) and any(k in _AI_SECTION_KEYS for k in before_obj.keys()):
            restored_sections = {key: str(before_obj.get(key) or "").strip() for key in _AI_SECTION_KEYS}
            if actor == ACTOR_CONNOR:
                cfg = _chatroom_config()
                cfg["connor_persona_sections"] = restored_sections
                cfg["connor_persona"] = _compile_ai_persona_sections(restored_sections, actor=actor)
                _save_chatroom_config(cfg)
            else:
                wb = load_worldbook()
                wb["ai_persona_sections"] = restored_sections
                wb["ai_persona"] = _compile_ai_persona_sections(restored_sections, actor=actor)
                save_worldbook(wb)
            await db.execute(
                "UPDATE persona_evolution_runs SET rolled_back_at=?, updated_at=? WHERE actor=? AND id=?",
                (now, now, actor, run_id),
            )
            await db.commit()
            return {
                "ok": True,
                "run_id": run_id,
                "run_kind": run_kind,
                "rolled_back_at": now,
                "message": "已回退到本次修改前的状态。",
                "restored_sections": restored_sections,
            }

        return {"ok": False, "message": "这条记录没有可回退的快照。"}


async def delete_evolution_run(actor: str, run_id: str) -> dict:
    actor = _require_actor(actor)
    async with get_db() as db:
        cur = await db.execute(
            "SELECT id FROM persona_evolution_runs WHERE actor=? AND id=? LIMIT 1",
            (actor, run_id),
        )
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "deleted": False, "message": "记录不存在或已删除。"}
        await db.execute("DELETE FROM persona_evolution_items WHERE run_id=?", (run_id,))
        await db.execute(
            "DELETE FROM persona_evolution_runs WHERE actor=? AND id=?",
            (actor, run_id),
        )
        await db.commit()
    return {"ok": True, "deleted": True, "message": "记录已删除。"}


async def cleanup_old_main_ai_evolution_runs(max_age_seconds: int = EVOLUTION_RUN_RETENTION_SECONDS) -> int:
    return await cleanup_old_evolution_runs(ACTOR_MAIN_AI, max_age_seconds)


async def normalize_main_ai_evolution_fingerprints() -> int:
    return await normalize_evolution_fingerprints(ACTOR_MAIN_AI)


async def run_main_ai_persona_evolution(
    trigger: str = "manual",
    window_mode: str = "current",
    window_date: str | None = None,
) -> dict:
    return await run_persona_evolution(
        ACTOR_MAIN_AI,
        trigger=trigger,
        window_mode=window_mode,
        window_date=window_date,
    )


async def run_connor_persona_evolution(
    trigger: str = "manual",
    window_mode: str = "current",
    window_date: str | None = None,
) -> dict:
    return await run_persona_evolution(
        ACTOR_CONNOR,
        trigger=trigger,
        window_mode=window_mode,
        window_date=window_date,
    )


async def list_main_ai_evolution_runs(limit: int = 30) -> list[dict]:
    return await list_evolution_runs(ACTOR_MAIN_AI, limit)


async def list_connor_evolution_runs(limit: int = 30) -> list[dict]:
    return await list_evolution_runs(ACTOR_CONNOR, limit)


async def delete_main_ai_evolution_run(run_id: str) -> dict:
    return await delete_evolution_run(ACTOR_MAIN_AI, run_id)


async def delete_connor_evolution_run(run_id: str) -> dict:
    return await delete_evolution_run(ACTOR_CONNOR, run_id)


async def rollback_main_ai_evolution_run(run_id: str) -> dict:
    return await rollback_evolution_run(ACTOR_MAIN_AI, run_id)


async def rollback_connor_evolution_run(run_id: str) -> dict:
    return await rollback_evolution_run(ACTOR_CONNOR, run_id)


def _actor_auto_enabled(actor: str) -> bool:
    actor = _require_actor(actor)
    if actor == ACTOR_CONNOR:
        return bool(_chatroom_config().get("connor_persona_evolution_enabled"))
    return bool(load_worldbook().get("persona_evolution_enabled"))


async def run_due_scheduled_reviews(actor: str, *, now: datetime | None = None) -> dict:
    """检查今日 12:40 窗口是否已闭合；若尚未执行且对应开关开启，则分别补跑一次。"""
    actor = _require_actor(actor)
    due = today_closed_window_if_due(now)
    if due is None:
        return {"ok": True, "due": False}
    _, _, label = due
    results: dict = {"ok": True, "due": True, "window_label": label}
    if _actor_auto_enabled(actor):
        try:
            results["traits"] = await run_persona_evolution(
                actor, trigger="scheduled", window_mode="previous", _window_override=due,
            )
        except Exception as exc:
            results["traits"] = {"ok": False, "status": "failed", "error": str(exc)}
    if is_micro_anchor_enabled(actor):
        try:
            results["micro_anchor"] = await run_micro_anchor_review(
                actor, trigger="scheduled", window_mode="previous", _window_override=due,
            )
        except Exception as exc:
            results["micro_anchor"] = {"ok": False, "status": "failed", "error": str(exc)}
    return results


async def persona_evolution_loop(actor: str, *, startup_delay: float = 15.0):
    actor = _require_actor(actor)
    try:
        if startup_delay > 0:
            await asyncio.sleep(startup_delay)
    except asyncio.CancelledError:
        return
    while True:
        try:
            result = await run_due_scheduled_reviews(actor)
            if result.get("traits"):
                tr = result["traits"]
                print(f"[persona_evolution] {actor} traits {tr.get('status')}: {tr.get('message')}")
            if result.get("micro_anchor"):
                ma = result["micro_anchor"]
                print(f"[persona_evolution] {actor} micro_anchor {ma.get('status')}: {ma.get('message')}")
            await asyncio.sleep(min(_seconds_until_next_review(), 300.0))
        except asyncio.CancelledError:
            break
        except Exception as exc:
            print(f"[persona_evolution] {actor} scheduled error: {exc}")
            await asyncio.sleep(60)


async def main_ai_persona_evolution_loop():
    await persona_evolution_loop(ACTOR_MAIN_AI)


async def connor_persona_evolution_loop():
    await persona_evolution_loop(ACTOR_CONNOR)
