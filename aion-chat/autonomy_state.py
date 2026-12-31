"""Persistent per-actor autonomy configuration and compact state packets."""

from __future__ import annotations

import residents
import json
import copy
import random
from autonomy_markup import consume_state_block, strip_autonomy_state
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import aiosqlite

from config import DB_PATH
from db_connection import connect_db
from context_blocks import instruction_insert_index


ACTOR_IDS = residents.LEGACY_IDS
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 24 * 60
MAX_STATE_CHARS = 800
ACTION_IDS = (
    "rest",
    "private_chat",
    "role_chat",
    "billiards_play",
    "home_dynamics",
    "study_visit",
    "memory_browse",
    "room_visit",
    "river_browse",
    "nebula_browse",
    "album_browse",
    "web_roam",
    "xhs_roam",
    "taobao_roam",
    "friend_visit",
    "board_check",
    "board_visit",
    "seeky_interaction",
    "wish_pool",
    "agent_delegation",
)
DEFAULT_OFF_ACTIONS = {"album_browse", "board_check", "board_visit", "billiards_play", "study_visit", "agent_delegation"}
# 翻看自己的书：每位作者只翻自己那一部（narrative/works.py）。
BOOK_ACTIONS = {"river_browse": "river", "nebula_browse": "nebula"}
ACTOR_ONLY_ACTIONS: dict[str, tuple[str, ...]] = {
    "river_browse": (residents.PRIMARY,),
    "nebula_browse": (residents.COMPANION,),
}


def action_allowed_for_actor(action: str, actor: str | None) -> bool:
    allowed = ACTOR_ONLY_ACTIONS.get(action)
    if not allowed or not actor:
        return True
    return actor in allowed

_AUTONOMY_WAKE_ACTOR = ContextVar("autonomy_wake_actor", default="")
_WAKE_DELIVERY = ContextVar("autonomy_wake_delivery", default=None)
_WAKE_CHAT_ACTION = ContextVar("autonomy_wake_chat_action", default="")


class WakeDeliverySkipped(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@contextmanager
def wake_delivery_scope(actor: str, latest_user_at: float):
    token = _WAKE_DELIVERY.set((actor, latest_user_at))
    try:
        yield
    finally:
        _WAKE_DELIVERY.reset(token)


@contextmanager
def wake_chat_action(action: str):
    """在带有明确去向的行动写入消息时，复核相应动作开关。"""
    token = _WAKE_CHAT_ACTION.set(action)
    try:
        yield
    finally:
        _WAKE_CHAT_ACTION.reset(token)


async def check_wake_delivery(
    db=None, *, lock_for_write: bool = False, include_actions: bool = False,
) -> dict[str, bool] | None:
    """只约束本次闲时唤醒及其发起的回复，不影响普通聊天。"""
    scope = _WAKE_DELIVERY.get()
    if scope is None:
        return
    if db is None:
        async with connect_db(DB_PATH) as conn:
            return await check_wake_delivery(conn, include_actions=include_actions)
    if lock_for_write:
        # 和接下来的消息写入同一个短事务，避免检查后夹进用户新消息或关停操作。
        await db.execute("BEGIN IMMEDIATE")
    actor, latest_user_at = scope
    cur = await db.execute(
        """SELECT enabled,
                  EXISTS(SELECT 1 FROM messages WHERE role='user' AND created_at>?)
                  OR EXISTS(SELECT 1 FROM chatroom_messages WHERE sender='user' AND created_at>?),
                  actions_json
           FROM autonomy_actor_configs WHERE actor_id=?""",
        (latest_user_at, latest_user_at, actor),
    )
    row = await cur.fetchone()
    if row is None or not row[0]:
        raise WakeDeliverySkipped("disabled")
    if row[1]:
        raise WakeDeliverySkipped("user_active")
    required_action = _WAKE_CHAT_ACTION.get()
    actions = _decode_actions(row[2], actor) if required_action or include_actions else None
    if required_action and not actions.get(required_action):
        raise WakeDeliverySkipped("action_disabled")
    return actions if include_actions else None


def wake_summary_timeline_title(title: str, actor_name: str, metadata: dict | None) -> str | None:
    """Return the one objective timeline entry retained for a wake closeout."""
    if (metadata or {}).get("session_id"):
        return str(title or "").strip() or None
    selected_action = str((metadata or {}).get("selected_action") or "")
    if selected_action == "rest":
        return str(title or "").strip() or None
    if selected_action == "private_chat":
        return f"{actor_name}说了一句话"
    return None


def normalize_actor(actor: str) -> str:
    value = str(actor or "").strip().lower()
    return residents.require_actor(value)


def _clamp_minutes(value: Any, fallback: int) -> int:
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        minutes = fallback
    return max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, minutes))


def _default_actions(actor: str | None = None) -> dict[str, bool]:
    return {
        key: (key not in DEFAULT_OFF_ACTIONS) and action_allowed_for_actor(key, actor)
        for key in ACTION_IDS
    }


async def ensure_autonomy_tables(db) -> None:
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS autonomy_actor_configs (
            actor_id TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            min_interval_minutes INTEGER NOT NULL DEFAULT 5,
            max_interval_minutes INTEGER NOT NULL DEFAULT 1440,
            relationship_started_on TEXT,
            actions_json TEXT NOT NULL DEFAULT '{}',
            monitor_enabled INTEGER NOT NULL DEFAULT 1,
            device_context_enabled INTEGER NOT NULL DEFAULT 1,
            timer_started_at REAL,
            next_wake_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    cur = await db.execute("PRAGMA table_info(autonomy_actor_configs)")
    config_columns = {str(row[1]) for row in await cur.fetchall()}
    if "timer_started_at" not in config_columns:
        await db.execute("ALTER TABLE autonomy_actor_configs ADD COLUMN timer_started_at REAL")
    if "next_wake_at" not in config_columns:
        await db.execute("ALTER TABLE autonomy_actor_configs ADD COLUMN next_wake_at REAL")
    if "relationship_started_on" not in config_columns:
        await db.execute("ALTER TABLE autonomy_actor_configs ADD COLUMN relationship_started_on TEXT")
    if "monitor_enabled" not in config_columns:
        # 1 = 自主醒来会抓摄像头画面；0 = 只给设备上下文，不拍摄像头
        await db.execute(
            "ALTER TABLE autonomy_actor_configs ADD COLUMN monitor_enabled INTEGER NOT NULL DEFAULT 1"
        )
    if "device_context_enabled" not in config_columns:
        # 1 = 自主醒来会给电脑桌面 / 手机截屏这类设备上下文；0 = 一点画面都不给
        await db.execute(
            "ALTER TABLE autonomy_actor_configs ADD COLUMN device_context_enabled INTEGER NOT NULL DEFAULT 1"
        )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS autonomy_state_packets (
            id TEXT PRIMARY KEY,
            actor_id TEXT NOT NULL,
            previous_id TEXT DEFAULT '',
            source TEXT NOT NULL,
            state_json TEXT NOT NULL DEFAULT '{}',
            wake_at REAL,
            status TEXT NOT NULL,
            last_action TEXT DEFAULT '',
            error TEXT DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_autonomy_packets_actor_created "
        "ON autonomy_state_packets(actor_id, created_at DESC)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_autonomy_packets_due "
        "ON autonomy_state_packets(status, wake_at)"
    )
    now = time.time()
    for actor in ACTOR_IDS:
        defaults = json.dumps(_default_actions(actor), ensure_ascii=False)
        await db.execute(
            "INSERT OR IGNORE INTO autonomy_actor_configs "
            "(actor_id,enabled,min_interval_minutes,max_interval_minutes,actions_json,created_at,updated_at) "
            "VALUES(?,0,5,1440,?,?,?)",
            (actor, defaults, now, now),
        )
    await db.commit()


def _decode_actions(raw: str | None, actor: str | None = None) -> dict[str, bool]:
    try:
        stored = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        stored = {}
    if "room_visit" not in stored and "diary_browse" in stored:
        stored = dict(stored)
        stored["room_visit"] = bool(stored["diary_browse"])
    return {
        key: bool(stored.get(key, key not in DEFAULT_OFF_ACTIONS)) and action_allowed_for_actor(key, actor)
        for key in ACTION_IDS
    }


def _config_from_row(row) -> dict:
    try:
        columns = set(row.keys())
    except AttributeError:
        columns = set()
    monitor_enabled = (
        bool(row["monitor_enabled"])
        if "monitor_enabled" in columns
        else True
    )
    device_context_enabled = (
        bool(row["device_context_enabled"])
        if "device_context_enabled" in columns
        else True
    )
    return {
        "actor": row["actor_id"],
        "enabled": bool(row["enabled"]),
        "min_interval_minutes": int(row["min_interval_minutes"]),
        "max_interval_minutes": int(row["max_interval_minutes"]),
        "relationship_started_on": row["relationship_started_on"] or None,
        "actions": _decode_actions(row["actions_json"], row["actor_id"]),
        "monitor_enabled": monitor_enabled,
        "device_context_enabled": device_context_enabled,
        "timer_started_at": float(row["timer_started_at"]) if row["timer_started_at"] is not None else None,
        "next_wake_at": float(row["next_wake_at"]) if row["next_wake_at"] is not None else None,
        "updated_at": float(row["updated_at"]),
    }


async def get_actor_config(actor: str, db=None) -> dict:
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        cur = await db.execute(
            "SELECT * FROM autonomy_actor_configs WHERE actor_id=?", (actor,)
        )
        return _config_from_row(await cur.fetchone())
    finally:
        if owns_db:
            await db.close()


async def update_actor_config(
    actor: str,
    *,
    enabled: bool | None = None,
    min_interval_minutes: int | None = None,
    max_interval_minutes: int | None = None,
    relationship_started_on: str | None = None,
    actions: dict[str, bool] | None = None,
    monitor_enabled: bool | None = None,
    device_context_enabled: bool | None = None,
    db=None,
) -> dict:
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        current = await get_actor_config(actor, db=db)
        next_enabled = current["enabled"] if enabled is None else bool(enabled)
        min_minutes = current["min_interval_minutes"] if min_interval_minutes is None else _clamp_minutes(min_interval_minutes, 5)
        max_minutes = current["max_interval_minutes"] if max_interval_minutes is None else _clamp_minutes(max_interval_minutes, 1440)
        next_relationship_started_on = (
            current["relationship_started_on"]
            if relationship_started_on is None
            else str(relationship_started_on)
        )
        if max_minutes < min_minutes:
            min_minutes, max_minutes = max_minutes, min_minutes
        next_actions = dict(current["actions"])
        if isinstance(actions, dict):
            for key in ACTION_IDS:
                if key in actions:
                    next_actions[key] = bool(actions[key]) and action_allowed_for_actor(key, actor)
        next_monitor_enabled = (
            current.get("monitor_enabled", True)
            if monitor_enabled is None
            else bool(monitor_enabled)
        )
        next_device_context_enabled = (
            current.get("device_context_enabled", True)
            if device_context_enabled is None
            else bool(device_context_enabled)
        )
        now = time.time()
        timer_started_at = current.get("timer_started_at")
        next_wake_at = current.get("next_wake_at")
        intervals_changed = min_interval_minutes is not None or max_interval_minutes is not None
        if not next_enabled:
            timer_started_at = None
            next_wake_at = None
        elif not current["enabled"] or intervals_changed:
            timer_started_at = now
            next_wake_at = now + random.randint(min_minutes, max_minutes) * 60
        await db.execute(
            "UPDATE autonomy_actor_configs SET enabled=?,min_interval_minutes=?,max_interval_minutes=?,relationship_started_on=?,actions_json=?,"
            "monitor_enabled=?,device_context_enabled=?,timer_started_at=?,next_wake_at=?,updated_at=? WHERE actor_id=?",
            (
                int(next_enabled), min_minutes, max_minutes, next_relationship_started_on,
                json.dumps(next_actions, ensure_ascii=False), int(next_monitor_enabled),
                int(next_device_context_enabled),
                timer_started_at, next_wake_at, now, actor,
            ),
        )
        if enabled is False:
            await db.execute(
                "UPDATE autonomy_state_packets SET status='cancelled_by_disable',wake_at=NULL,updated_at=? "
                "WHERE actor_id=? AND status IN ('active','running')",
                (now, actor),
            )
        await db.commit()
        return await get_actor_config(actor, db=db)
    finally:
        if owns_db:
            await db.close()


async def schedule_actor_wake(
    actor: str,
    *,
    anchor_at: float | None = None,
    delay_minutes: int | None = None,
    db=None,
) -> dict:
    """Start one actor's next countdown without touching the other actor."""
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        cfg = await get_actor_config(actor, db=db)
        if not cfg["enabled"]:
            await db.execute(
                "UPDATE autonomy_actor_configs SET timer_started_at=NULL,next_wake_at=NULL,updated_at=? WHERE actor_id=?",
                (time.time(), actor),
            )
            await db.commit()
            return await get_actor_config(actor, db=db)
        anchor = float(time.time() if anchor_at is None else anchor_at)
        if delay_minutes is None:
            delay = random.randint(cfg["min_interval_minutes"], cfg["max_interval_minutes"])
        else:
            delay = max(cfg["min_interval_minutes"], min(cfg["max_interval_minutes"], int(delay_minutes)))
        await db.execute(
            "UPDATE autonomy_actor_configs SET timer_started_at=?,next_wake_at=?,updated_at=? WHERE actor_id=?",
            (anchor, anchor + delay * 60, time.time(), actor),
        )
        await db.commit()
        return await get_actor_config(actor, db=db)
    finally:
        if owns_db:
            await db.close()


async def refresh_actor_wake_for_user(
    actor: str,
    *,
    latest_user_at: float,
    delay_minutes: int | None = None,
    db=None,
) -> bool:
    """Restart an actor's countdown once for each newer user message."""
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        cfg = await get_actor_config(actor, db=db)
        if not cfg["enabled"] or not latest_user_at:
            return False
        if cfg.get("timer_started_at") is not None and latest_user_at <= cfg["timer_started_at"]:
            return False
        await schedule_actor_wake(
            actor,
            anchor_at=latest_user_at,
            delay_minutes=delay_minutes,
            db=db,
        )
        return True
    finally:
        if owns_db:
            await db.close()


async def claim_due_wake(actor: str, *, now: float | None = None, db=None) -> dict | None:
    """Atomically claim one due actor countdown."""
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        timestamp = float(time.time() if now is None else now)
        cur = await db.execute(
            "SELECT * FROM autonomy_actor_configs WHERE actor_id=? AND enabled=1 "
            "AND next_wake_at IS NOT NULL AND next_wake_at<=?",
            (actor, timestamp),
        )
        row = await cur.fetchone()
        if not row:
            return None
        claimed = _config_from_row(row)
        cur = await db.execute(
            "UPDATE autonomy_actor_configs SET next_wake_at=NULL,updated_at=? "
            "WHERE actor_id=? AND enabled=1 AND next_wake_at IS NOT NULL AND next_wake_at<=?",
            (timestamp, actor, timestamp),
        )
        await db.commit()
        return claimed if cur.rowcount else None
    finally:
        if owns_db:
            await db.close()


def _short_text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def normalize_state_payload(payload: dict, min_minutes: int, max_minutes: int) -> tuple[dict, str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        payload = {}
        errors.append("invalid payload")
    facts = [_short_text(item, 160) for item in payload.get("facts", []) if _short_text(item, 160)] if isinstance(payload.get("facts"), list) else []
    guesses = [_short_text(item, 160) for item in payload.get("guesses", []) if _short_text(item, 160)] if isinstance(payload.get("guesses"), list) else []
    raw_intentions = payload.get("intentions") if isinstance(payload.get("intentions"), list) else []
    intentions = []
    for item in raw_intentions[:3]:
        if isinstance(item, str):
            kind = "goal"
            text = _short_text(item, 180)
        elif isinstance(item, dict):
            kind = str(item.get("type") or "goal").strip().lower()
            text = _short_text(item.get("text"), 180)
        else:
            continue
        if text:
            if kind not in {"goal", "promise", "followup", "observe"}:
                kind = "goal"
            intentions.append({"type": kind, "text": text})
    if len(facts) > 2 or len(guesses) > 2 or len(raw_intentions) > 3:
        errors.append("trimmed live items")
    next_data = payload.get("next") if isinstance(payload.get("next"), dict) else {}
    low = _clamp_minutes(min_minutes, 5)
    high = _clamp_minutes(max_minutes, 1440)
    if high < low:
        low, high = high, low
    requested = _clamp_minutes(next_data.get("after_minutes"), max(low, min(high, 120)))
    bounded = max(low, min(high, requested))
    if bounded != requested or next_data.get("after_minutes") != bounded:
        errors.append("bounded wake time")
    normalized = {
        "state": _short_text(payload.get("state"), 240),
        "facts": facts[:2],
        "guesses": guesses[:2],
        "intentions": intentions,
        "next": {
            "after_minutes": bounded,
            "purpose": _short_text(next_data.get("purpose"), 180),
            "check": _short_text(next_data.get("check"), 180),
        },
    }
    while len(json.dumps(normalized, ensure_ascii=False)) > MAX_STATE_CHARS and normalized["intentions"]:
        normalized["intentions"].pop()
        errors.append("trimmed state length")
    return normalized, "; ".join(dict.fromkeys(errors))


def _packet_from_row(row) -> dict:
    state = json.loads(row["state_json"] or "{}")
    return {
        "id": row["id"],
        "actor": row["actor_id"],
        "previous_id": row["previous_id"] or "",
        "source": row["source"],
        "state": state,
        "wake_at": float(row["wake_at"]) if row["wake_at"] is not None else None,
        "status": row["status"],
        "last_action": row["last_action"] or "",
        "error": row["error"] or "",
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


async def get_current_packet(actor: str, db=None) -> dict | None:
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        cur = await db.execute(
            "SELECT * FROM autonomy_state_packets WHERE actor_id=? AND status='active' ORDER BY created_at DESC LIMIT 1",
            (actor,),
        )
        row = await cur.fetchone()
        return _packet_from_row(row) if row else None
    finally:
        if owns_db:
            await db.close()


async def list_packets(actor: str, limit: int = 50, db=None) -> list[dict]:
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        cur = await db.execute(
            "SELECT * FROM autonomy_state_packets WHERE actor_id=? ORDER BY created_at DESC LIMIT ?",
            (actor, max(1, min(200, int(limit)))),
        )
        return [_packet_from_row(row) for row in await cur.fetchall()]
    finally:
        if owns_db:
            await db.close()


async def record_persona_state(
    actor: str,
    payload: dict,
    source: str,
    created_at: float,
    error: str = "",
    *,
    last_action: str = "",
    db=None,
) -> dict:
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        cfg = await get_actor_config(actor, db=db)
        normalized, validation_error = normalize_state_payload(
            payload, cfg["min_interval_minutes"], cfg["max_interval_minutes"]
        )
        previous = await get_current_packet(actor, db=db)
        now = float(created_at or time.time())
        packet_id = f"asp_{actor}_{uuid.uuid4().hex}"
        wake_at = now + normalized["next"]["after_minutes"] * 60 if cfg["enabled"] else None
        status = "active" if cfg["enabled"] else "cancelled_by_disable"
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "UPDATE autonomy_state_packets SET status='superseded',wake_at=NULL,updated_at=? WHERE actor_id=? AND status='active'",
            (now, actor),
        )
        await db.execute(
            "INSERT INTO autonomy_state_packets (id,actor_id,previous_id,source,state_json,wake_at,status,last_action,error,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                packet_id, actor, previous["id"] if previous else "", _short_text(source, 80),
                json.dumps(normalized, ensure_ascii=False), wake_at, status, _short_text(last_action, 240),
                "; ".join(filter(None, [error, validation_error])), now, now,
            ),
        )
        await db.commit()
        return await get_packet(packet_id, db=db)
    finally:
        if owns_db:
            await db.close()


async def get_packet(packet_id: str, db=None) -> dict | None:
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        cur = await db.execute("SELECT * FROM autonomy_state_packets WHERE id=?", (packet_id,))
        row = await cur.fetchone()
        return _packet_from_row(row) if row else None
    finally:
        if owns_db:
            await db.close()


async def expire_overdue_packets(db=None, *, now: float | None = None) -> int:
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
    try:
        timestamp = float(now or time.time())
        cur = await db.execute(
            "UPDATE autonomy_state_packets SET status='missed_during_downtime',wake_at=NULL,updated_at=? "
            "WHERE status='active' AND wake_at IS NOT NULL AND wake_at<=?",
            (timestamp, timestamp),
        )
        changed = int(cur.rowcount or 0)
        cur = await db.execute(
            "UPDATE autonomy_state_packets SET status='abandoned',wake_at=NULL,updated_at=?,"
            "error=CASE WHEN error='' THEN 'interrupted by server shutdown' ELSE error END "
            "WHERE status='running'",
            (timestamp,),
        )
        changed += int(cur.rowcount or 0)
        await db.commit()
        return changed
    finally:
        if owns_db:
            await db.close()


async def claim_due_packet(actor: str, *, now: float | None = None, db=None) -> dict | None:
    actor = normalize_actor(actor)
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
        db.row_factory = aiosqlite.Row
    try:
        await ensure_autonomy_tables(db)
        timestamp = float(now or time.time())
        cur = await db.execute(
            "SELECT p.id FROM autonomy_state_packets p "
            "JOIN autonomy_actor_configs c ON c.actor_id=p.actor_id "
            "WHERE p.actor_id=? AND p.status='active' AND p.wake_at IS NOT NULL "
            "AND p.wake_at<=? AND c.enabled=1 ORDER BY p.created_at DESC LIMIT 1",
            (actor, timestamp),
        )
        row = await cur.fetchone()
        if not row:
            return None
        packet_id = row["id"] if hasattr(row, "keys") else row[0]
        cur = await db.execute(
            "UPDATE autonomy_state_packets SET status='running',wake_at=NULL,updated_at=? "
            "WHERE id=? AND status='active'",
            (timestamp, packet_id),
        )
        await db.commit()
        if not cur.rowcount:
            return None
        return await get_packet(packet_id, db=db)
    finally:
        if owns_db:
            await db.close()


async def finish_claimed_packet(packet_id: str, status: str, *, error: str = "", db=None) -> None:
    if status not in {"completed", "abandoned", "failed"}:
        raise ValueError("invalid autonomy completion status")
    owns_db = db is None
    if owns_db:
        db = await connect_db(DB_PATH)
    try:
        await db.execute(
            "UPDATE autonomy_state_packets SET status=?,error=CASE WHEN ?='' THEN error ELSE ? END,updated_at=? "
            "WHERE id=? AND status='running'",
            (status, error, error, time.time(), packet_id),
        )
        await db.commit()
    finally:
        if owns_db:
            await db.close()


async def autonomy_prompt_text(actor: str) -> str:
    normalize_actor(actor)
    return ""


async def inject_autonomy_ability(messages: list[dict], actor: str) -> list[dict]:
    text = await autonomy_prompt_text(actor)
    if not text:
        return messages
    # 插进指令区（最后一条 system 之后），别落到用户发言后面
    messages.insert(instruction_insert_index(messages), {"role": "system", "content": text})
    return messages


def _event_actor(event: dict) -> str | None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if event.get("type") == "msg_created" and str(data.get("role") or "").lower() == "assistant":
        return "aion"
    if event.get("type") == "chatroom_msg_created":
        sender = str(data.get("sender") or "").lower()
        return sender if sender in ACTOR_IDS else None
    return None


async def process_persona_message_event(event: dict) -> tuple[dict, bool]:
    actor = _event_actor(event)
    if actor is None:
        return event, False
    updated = copy.deepcopy(event)
    data = updated["data"]
    data["content"] = strip_autonomy_state(str(data.get("content") or ""))
    return updated, False


async def autonomy_status_payload() -> dict:
    from chatroom import get_chatroom_names

    _user_name, ai_name, connor_name = get_chatroom_names()
    names = {"aion": ai_name, "connor": connor_name}
    roles = []
    now = time.time()
    for actor in ACTOR_IDS:
        cfg = await get_actor_config(actor)
        wake_at = cfg.get("next_wake_at")
        roles.append({
            "actor": actor,
            "name": names[actor],
            "config": cfg,
            "current": None,
            "latest": None,
            "next_wake_at": wake_at,
            "remaining_minutes": max(0, int((wake_at - now + 59) // 60)) if wake_at else None,
        })
    return {"roles": roles}
