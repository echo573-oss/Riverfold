"""只在调用者事务中追加跨端补读事件；不打开连接、不投递。"""
import json
import copy
import time
from typing import Any

from autonomy_markup import strip_autonomy_state


_ENTITY_BY_EVENT = {
    "conv_created": "conversation",
    "conv_updated": "conversation",
    "file_synced": "conversation",
    "conv_deleted": "conversation",
    "msg_created": "message",
    "msg_updated": "message",
    "msg_deleted": "message",
    "chatroom_msg_created": "chatroom_message",
    "chatroom_msg_updated": "chatroom_message",
    "chatroom_msg_deleted": "chatroom_message",
    "chatroom_room_created": "chatroom_room",
    "chatroom_room_updated": "chatroom_room",
    "chatroom_room_deleted": "chatroom_room",
    "memory_added": "memory",
    "memory_updated": "memory",
    "memory_deleted": "memory",
    "memory_collection_changed": "memory",
    "moment_new": "moment",
    "moment_updated": "moment",
    "moment_deleted": "moment",
    "moment_comment": "moment_comment",
    "moment_comment_deleted": "moment_comment",
    "moment_reaction": "moment_reaction",
    "moment_reaction_removed": "moment_reaction",
    "chatroom_settings_updated": "chatroom_settings",
}


def is_sync_event_type(event_type: str) -> bool:
    return event_type in _ENTITY_BY_EVENT


_MESSAGE_SURFACES = {"message": "私聊", "chatroom_message": "聊天室"}


def require_message_cursor(event: dict) -> None:
    # 私聊与聊天室消息都不能回到“先提交消息、广播时再补事件”。重发既有消息显式带空游标；
    # 存量写口只能显式走 sync_events.broadcast_after_commit。
    surface = _MESSAGE_SURFACES.get(_ENTITY_BY_EVENT.get(event.get("type")))
    if surface and "sync_seq" not in event:
        raise ValueError(f"{surface}消息必须在写入事务中登记同步事件")


def sanitize_sync_event(event: dict) -> dict:
    """Keep hidden persona metadata out of durable reconnect payloads."""
    cleaned = copy.deepcopy(event)
    data = cleaned.get("data") if isinstance(cleaned.get("data"), dict) else None
    if data is not None and isinstance(data.get("content"), str):
        data["content"] = strip_autonomy_state(data["content"])
    return cleaned


def _entity_id(event_type: str, data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("id", "message_id", "comment_id", "moment_id", "room_id", "conv_id"):
        value = data.get(key)
        if value is not None and str(value):
            return str(value)
    return ""


async def append_sync_event(db, event: dict) -> int | None:
    """Append a supported event using the caller's transaction."""
    event = sanitize_sync_event(event)
    event_type = str(event.get("type") or "")
    entity_type = _ENTITY_BY_EVENT.get(event_type)
    if not entity_type:
        return None
    data = event.get("data")
    cursor = await db.execute(
        "INSERT INTO sync_events (event_type, entity_type, entity_id, payload, created_at) "
        "VALUES (?,?,?,?,?)",
        (
            event_type,
            entity_type,
            _entity_id(event_type, data),
            json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            time.time(),
        ),
    )
    lastrowid = getattr(cursor, "lastrowid", None)
    if lastrowid is None or cursor.rowcount == 0:
        raise RuntimeError("同步事件缺少持久游标")
    seq = int(lastrowid)
    # 同事务和独立提交共用同一个补读窗口，不能只靠后者触发清理。
    if seq % 100 == 0:
        await db.execute("DELETE FROM sync_events WHERE seq <= ?", (seq - 20_000,))
    return seq


def attach_sync_seq(event: dict, seq: int | None) -> dict:
    payload = dict(event)
    payload["sync_seq"] = int(seq) if seq is not None else None
    return payload
