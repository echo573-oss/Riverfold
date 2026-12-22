"""聊天室消息与增量回放共用调用方的事务。返回的事件只能在提交后广播。

与 private_messages 对称：只写 chatroom_messages 并在同一事务里登记补读事件，不提交、不广播。
房间核对（成员在场、成员版本、生活房）由调用方在同一个写事务里先做。
载荷就是调用方交给客户端的那条消息：实时帧与补读事件取同一份数据，不另行回读。
"""
import json

from sync_log import append_sync_event, attach_sync_seq

_KINDS = ("chatroom_msg_created", "chatroom_msg_updated", "chatroom_msg_deleted")
_UPDATABLE = {"content", "attachments", "created_at", "starred", "ai_feedback_rating",
              "ai_feedback_reason", "ai_feedback_created_at", "ai_feedback_updated_at"}


async def room_event(db, kind, message):
    if kind not in _KINDS:
        raise ValueError(f"不支持的聊天室消息事件: {kind}")
    event = {"type": kind, "data": message}
    return attach_sync_seq(event, await append_sync_event(db, event))


async def insert_room_message(db, message, *, touch=True):
    """写入一条房间消息并登记 chatroom_msg_created；touch 时顺带刷新房间的更新时间。"""
    data = dict(message)
    data["attachments"] = list(data.get("attachments") or [])
    columns = ["id", "room_id", "sender", "content", "created_at", "attachments"]
    values = [data["id"], data["room_id"], data["sender"], data["content"], data["created_at"],
              json.dumps(data["attachments"], ensure_ascii=False)]
    if "reasoning_content" in data:
        columns.append("reasoning_content")
        values.append(data["reasoning_content"])
    cursor = await db.execute(
        f"INSERT INTO chatroom_messages ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        values,
    )
    if cursor.rowcount != 1:
        raise RuntimeError("聊天室消息未写入")
    if touch:
        await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (data["created_at"], data["room_id"]))
    return await room_event(db, "chatroom_msg_created", data)


async def update_room_message(db, message, **fields):
    """只更新允许的列；message 是要发给客户端的整条消息，须带 id 与 room_id。"""
    if not fields or fields.keys() - _UPDATABLE:
        raise ValueError("无效的聊天室消息更新字段")
    values = {key: json.dumps(value, ensure_ascii=False) if key == "attachments" else value
              for key, value in fields.items()}
    assignments = ", ".join(f"{key}=?" for key in values)
    cursor = await db.execute(
        f"UPDATE chatroom_messages SET {assignments} WHERE id=? AND room_id=?",
        (*values.values(), message["id"], message["room_id"]),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("聊天室消息未更新")
    return await room_event(db, "chatroom_msg_updated", message)


async def delete_room_message(db, room_id, msg_id):
    cursor = await db.execute("DELETE FROM chatroom_messages WHERE id=? AND room_id=?", (msg_id, room_id))
    if cursor.rowcount != 1:
        raise RuntimeError("聊天室消息未删除")
    return await room_event(db, "chatroom_msg_deleted", {"id": msg_id, "room_id": room_id})
