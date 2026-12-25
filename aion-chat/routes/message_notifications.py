"""首页红点对账：只返回每个会话最后一条收到的消息坐标。"""

import re
import time

from fastapi import APIRouter, Response

import resident_scenes as scenes
import residents
import steward
from database import get_db

_DUE_ID = re.compile(r"cm_due_\d+")


router = APIRouter(prefix="/api/message-notifications", tags=["message-notifications"])


@router.get("/latest")
async def latest_incoming_messages(response: Response):
    response.headers["Cache-Control"] = "no-store"
    # 首次打开只以当时的历史为基线，不把刚到的消息算进旧历史。
    as_of = time.time()
    async with get_db() as db:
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
    return {
        "as_of": as_of,
        "latest": [
            {"kind": kind, "scope_id": scope, "id": msg_id, "created_at": created_at}
            for kind, scope, msg_id, created_at in rows
        ],
    }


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
