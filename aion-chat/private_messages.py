"""私聊消息与增量回放共用调用方的事务。返回的事件只能在提交后广播。"""
import json

from sync_log import append_sync_event, attach_sync_seq


async def private_event(db, kind, message):
    event = {"type": kind, "data": message}
    seq = await append_sync_event(db, event)
    if seq is None:
        raise ValueError(f"不支持的私聊事件: {kind}")
    return attach_sync_seq(event, seq)


async def insert_private_message(db, message, *, touch=True):
    """不提交、不广播。调用方可在同一事务登记去重、记忆等关联数据。"""
    # 写入层只认旧表角色，不把居民 ID 当作 role 或自行推断发言者。
    if message["role"] not in ("user", "assistant", "system"):
        raise ValueError("无效的私聊消息角色")
    data = dict(message)
    attachments = list(data.get("attachments") or [])
    data["attachments"] = attachments
    # 保留纯文字主回复的空值约定，音乐历史会跳过无附件记录。
    raw_attachments = json.dumps(attachments, ensure_ascii=False)
    if not attachments and message.get("attachments", []) is None:
        raw_attachments = ""
    params = (data["id"], data["conv_id"], data["role"], data["content"],
              data["created_at"], raw_attachments)
    if "reasoning_content" in data:
        cursor = await db.execute(
            "INSERT INTO messages (id,conv_id,role,content,created_at,attachments,reasoning_content) "
            "VALUES (?,?,?,?,?,?,?)", (*params, data["reasoning_content"]),
        )
    else:
        cursor = await db.execute(
            "INSERT INTO messages (id,conv_id,role,content,created_at,attachments) VALUES (?,?,?,?,?,?)",
            params,
        )
    if cursor.rowcount != 1:
        raise RuntimeError("私聊消息未写入")
    if touch:
        await db.execute("UPDATE conversations SET updated_at=? WHERE id=?",
                         (data["created_at"], data["conv_id"]))
    return await private_event(db, "msg_created", data)


async def update_private_message(db, msg_id, **fields):
    """只更新允许的列；客户端整条替换消息，因此总是回读真实完整行。"""
    allowed = {"content", "attachments", "created_at", "starred", "ai_feedback_rating",
               "ai_feedback_reason", "ai_feedback_created_at", "ai_feedback_updated_at"}
    if not fields or fields.keys() - allowed:
        raise ValueError("无效的私聊更新字段")
    if "attachments" in fields:
        fields["attachments"] = json.dumps(fields["attachments"], ensure_ascii=False)
    assignments = ", ".join(f"{key}=?" for key in fields)
    cursor = await db.execute(f"UPDATE messages SET {assignments} WHERE id=?", (*fields.values(), msg_id))
    if cursor.rowcount != 1:
        raise RuntimeError("私聊消息未更新")
    cursor = await db.execute("SELECT * FROM messages WHERE id=?", (msg_id,))
    row = await cursor.fetchone()
    message = dict(zip((col[0] for col in cursor.description), row, strict=True))
    try:
        message["attachments"] = json.loads(message.get("attachments") or "[]")
    except (TypeError, ValueError):
        message["attachments"] = []
    return await private_event(db, "msg_updated", message)


async def delete_private_message(db, conv_id, msg_id):
    cursor = await db.execute("DELETE FROM messages WHERE id=? AND conv_id=?", (msg_id, conv_id))
    if cursor.rowcount != 1:
        raise RuntimeError("私聊消息未删除")
    return await private_event(db, "msg_deleted", {"id": msg_id, "conv_id": conv_id})
