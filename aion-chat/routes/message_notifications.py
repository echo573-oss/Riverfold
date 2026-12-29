"""首页红点与侧边栏未读对账：返回最新收到消息坐标并持久化跨端已读位置。"""

import json
import math
import re
import time
from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

import resident_scenes as scenes
import residents
import steward
from database import get_db
from ws import manager

_DUE_ID = re.compile(r"cm_due_\d+")
_READ_STATE_KEY = "message_notifications_read_state_v1"
_MAX_SCOPE_LEN = 200


router = APIRouter(prefix="/api/message-notifications", tags=["message-notifications"])


class ReadStateUpdate(BaseModel):
    kind: Optional[Literal["chat", "chatroom", "lumi"]] = None
    scope_id: Optional[str] = None
    cursor: Optional[list[Any]] = None
    mark_all_kind: Optional[Literal["chat", "chatroom", "lumi", "all"]] = None
    baseline: Optional[float] = None


def _normalize_cursor(raw: Any) -> Optional[list[Any]]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    ts, msg_id = raw
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return None
    if not isinstance(msg_id, str) or not msg_id.strip() or len(msg_id) > _MAX_SCOPE_LEN:
        return None
    return [float(ts), msg_id]


def _is_newer(a: Optional[list[Any]], b: Optional[list[Any]]) -> bool:
    return bool(a) and (b is None or a[0] > b[0] or (a[0] == b[0] and a[1] > b[1]))


def _storage_scope_key(kind: str, scope_id: str) -> str:
    bucket = "chatroom" if kind == "lumi" else kind
    return f"{bucket}:{scope_id}"


async def _fetch_latest_cursors(db) -> list[dict[str, Any]]:
    cursor = await db.execute("""
        SELECT 'chat', c.id, m.id, m.created_at
          FROM conversations c JOIN messages m ON m.id = (
            SELECT id FROM messages WHERE conv_id = c.id AND role = 'assistant'
            ORDER BY created_at DESC, id DESC LIMIT 1
          )
        UNION ALL
        SELECT CASE WHEN r.type='connor_1v1' THEN 'lumi' ELSE 'chatroom' END, r.id, m.id, m.created_at
          FROM chatroom_rooms r JOIN chatroom_messages m ON m.id = (
            SELECT id FROM chatroom_messages WHERE room_id = r.id AND (sender NOT IN ('user', 'system', '')
                OR (sender='system' AND id GLOB 'cm_due_[0-9]*' AND id NOT GLOB 'cm_due_*[^0-9]*'))
            ORDER BY created_at DESC, id DESC LIMIT 1
          )
    """)
    rows = await cursor.fetchall()
    return [
        {"kind": kind, "scope_id": scope, "id": msg_id, "created_at": created_at}
        for kind, scope, msg_id, created_at in rows
    ]


async def _load_read_state(db) -> dict[str, Any]:
    cur = await db.execute(
        "SELECT value FROM runtime_state WHERE key = ?",
        (_READ_STATE_KEY,),
    )
    row = await cur.fetchone()
    if not row or not row[0]:
        return {"baseline": None, "read": {}}
    try:
        parsed = json.loads(row[0])
    except Exception:
        return {"baseline": None, "read": {}}
    if not isinstance(parsed, dict):
        return {"baseline": None, "read": {}}
    raw_baseline = parsed.get("baseline")
    baseline = (
        float(raw_baseline)
        if not isinstance(raw_baseline, bool)
        and isinstance(raw_baseline, (int, float))
        and math.isfinite(raw_baseline)
        else None
    )
    clean_read: dict[str, list[Any]] = {}
    raw_read = parsed.get("read")
    if isinstance(raw_read, dict):
        for key, value in raw_read.items():
            if not isinstance(key, str) or len(key) > _MAX_SCOPE_LEN + 16:
                continue
            normalized = _normalize_cursor(value)
            if normalized is not None:
                clean_read[key] = normalized
    return {"baseline": baseline, "read": clean_read}


async def _save_read_state(db, state: dict[str, Any], now: float) -> None:
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    await db.execute(
        """
        INSERT INTO runtime_state (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at = excluded.updated_at
        """,
        (_READ_STATE_KEY, payload, now),
    )


@router.get("/latest")
async def latest_incoming_messages(response: Response):
    response.headers["Cache-Control"] = "no-store"
    # 首次打开只以当时的历史为基线，不把刚到的消息算进旧历史。
    as_of = time.time()
    async with get_db() as db:
        latest = await _fetch_latest_cursors(db)
        read_state = await _load_read_state(db)
    return {
        "as_of": as_of,
        "latest": latest,
        "read_state": read_state,
    }


@router.post("/read")
async def update_read_state(body: ReadStateUpdate, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if body.baseline is not None and (
        isinstance(body.baseline, bool) or not math.isfinite(body.baseline)
    ):
        raise HTTPException(status_code=400, detail="baseline 必须是有效数字")

    single_point = None
    single_key = None
    if body.mark_all_kind is None:
        scope_id = (body.scope_id or "").strip()
        single_point = _normalize_cursor(body.cursor)
        if not body.kind or not scope_id or len(scope_id) > _MAX_SCOPE_LEN or single_point is None:
            raise HTTPException(status_code=400, detail="需要提供有效的 kind、scope_id 与 cursor，或指定 mark_all_kind")
        single_key = _storage_scope_key(body.kind, scope_id)

    now = time.time()
    changed = False
    async with get_db() as db:
        state = await _load_read_state(db)
        read_map: dict[str, list[Any]] = state["read"]

        if body.mark_all_kind is not None:
            latest = await _fetch_latest_cursors(db)
            for item in latest:
                if body.mark_all_kind != "all" and item["kind"] != body.mark_all_kind:
                    continue
                point = _normalize_cursor([item["created_at"], item["id"]])
                if point is None:
                    continue
                key = _storage_scope_key(item["kind"], item["scope_id"])
                if _is_newer(point, read_map.get(key)):
                    read_map[key] = point
                    changed = True
            if len(read_map) > 500:
                valid_keys = {_storage_scope_key(i["kind"], i["scope_id"]) for i in latest}
                pruned = {k: v for k, v in read_map.items() if k in valid_keys}
                if len(pruned) != len(read_map):
                    state["read"] = pruned
                    changed = True
        elif single_key is not None and single_point is not None:
            if _is_newer(single_point, read_map.get(single_key)):
                read_map[single_key] = single_point
                changed = True

        if state["baseline"] is None:
            if body.baseline is not None and body.baseline <= now:
                state["baseline"] = float(body.baseline)
            else:
                state["baseline"] = now
            changed = True

        if changed:
            await _save_read_state(db, state, now)
            await db.commit()

    if changed:
        try:
            await manager.broadcast({
                "type": "message_notifications_read_updated",
                "data": state,
            })
        except Exception:
            pass

    return {"ok": True, "read_state": state}


@router.get("/steward")
async def recent_steward_reminders(response: Response):
    """手机断线补读最近一天的到期卡坐标，不向通知服务发送私聊正文。"""
    response.headers["Cache-Control"] = "no-store"
    actor_id = steward.actor()
    if not actor_id:
        return []
    async with get_db() as db:
        candidates = await (await db.execute(
            "SELECT DISTINCT r.id FROM chatroom_rooms r "
            "JOIN chatroom_members cm ON cm.room_id=r.id "
            "WHERE r.type='connor_1v1' AND cm.member_id=? AND cm.left_seq IS NULL",
            (actor_id,))).fetchall()
        valid_rooms = []
        for (room,) in candidates:
            try:
                if steward.designated(await scenes.roster(db, room)):
                    valid_rooms.append(room)
            except residents.IdentityError:
                continue
        if not valid_rooms:
            return []
        marks = ",".join("?" * len(valid_rooms))
        rows = await (await db.execute(
            f"SELECT id,room_id FROM chatroom_messages "
            f"WHERE room_id IN ({marks}) AND sender='system' "
            f"AND id GLOB 'cm_due_[0-9]*' AND id NOT GLOB 'cm_due_*[^0-9]*' "
            f"AND created_at>=? ORDER BY created_at DESC LIMIT 64",
            (*valid_rooms, time.time() - 86400))).fetchall()
    return [dict(id=mid, room_id=room, sender="system")
            for mid, room in reversed(rows) if _DUE_ID.fullmatch(mid or "")]
