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
    if not steward.actor():
        return []
    allowed: dict[str, bool] = {}
    items = []
    async with get_db() as db:
        rows = await (await db.execute(
            "SELECT m.id,m.room_id FROM chatroom_messages m JOIN chatroom_rooms r ON m.room_id=r.id "
            "WHERE m.sender='system' AND m.id GLOB 'cm_due_[0-9]*' AND m.id NOT GLOB 'cm_due_*[^0-9]*' "
            "AND m.created_at>=? AND r.type='connor_1v1' ORDER BY m.created_at DESC LIMIT 64",
            (time.time() - 86400,))).fetchall()
        for mid, room in reversed(rows):
            if not _DUE_ID.fullmatch(mid or ""):
                continue
            if room not in allowed:
                try:
                    allowed[room] = steward.designated(await scenes.roster(db, room))
                except residents.IdentityError:
                    allowed[room] = False
            if allowed[room]:
                items.append(dict(id=mid, room_id=room, sender="system"))
    return items
