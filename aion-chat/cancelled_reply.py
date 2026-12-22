"""Persist visible partial replies without invoking tools, links, or speech."""
import residents
import resident_scenes as scenes
import json
import time

from database import get_db
from private_messages import private_event
from room_messages import room_event
from safe_live_stream import KnownCommandStreamFilter


async def save_cancelled_replies(scope, clean_text):
    messages = []
    async with get_db() as db:
        # 房间核对、写入与补读登记在同一个写事务里，期间成员变化不会夹进来。
        await db.execute('BEGIN IMMEDIATE')
        for partial in scope.partials.values():
            # Do not flush an unfinished command at the interruption boundary.
            text = clean_text(KnownCommandStreamFilter().feed(partial['content'])).strip()
            if not text:
                continue
            now = time.time()
            if scope.surface == 'private':
                cursor = await db.execute(
                    'INSERT OR IGNORE INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)',
                    (partial['id'], scope.target, 'assistant', text, now, '[]'))
                message = dict(id=partial['id'], conv_id=scope.target, role='assistant', content=text, created_at=now, attachments=[])
                table, key, target_table = 'messages', 'conv_id', 'conversations'
            else:
                # 正常手动停止且成员未变才保存半截；撤权或成员变化的那位跳过，不影响其他人的半截。
                try:
                    await scenes.check_room(db, scope.target, partial["sender"],
                                            version=partial.get("roster_version"))
                except residents.IdentityError:
                    continue
                cursor = await db.execute(
                    'INSERT OR IGNORE INTO chatroom_messages (id, room_id, sender, content, created_at, attachments) VALUES (?,?,?,?,?,?)',
                    (partial['id'], scope.target, partial['sender'], text, now, '[]'))
                message = dict(id=partial['id'], room_id=scope.target, sender=partial['sender'], content=text, created_at=now, attachments=[])
                table, key, target_table = 'chatroom_messages', 'room_id', 'chatroom_rooms'
            if cursor.rowcount:
                await db.execute(f'UPDATE {target_table} SET updated_at=? WHERE id=?', (now, scope.target))
            else:
                # A reply may have been committed just before stop arrived.
                cur = await db.execute(f'SELECT content, created_at, attachments FROM {table} WHERE id=? AND {key}=?', (partial['id'], scope.target))
                row = await cur.fetchone()
                if row:
                    message.update(content=row[0], created_at=row[1], attachments=json.loads(row[2] or '[]'))
            message['interrupted'] = True
            if cursor.rowcount:
                # 仅补读：实时端仍只接收 generation_stopped，不启动语音、通知、微信或工具。
                if scope.surface == 'private':
                    await private_event(db, 'msg_created', message)
                else:
                    await room_event(db, 'chatroom_msg_created', message)
            messages.append(message)
        await db.commit()
    # This is state reconciliation only. Normal message-created broadcasts can
    # trigger notification, WeChat mirroring and other post-reply actions.
    from ws import manager
    await manager.broadcast({'type': 'generation_stopped', 'data': {
        'generation_id': scope.id, 'surface': scope.surface, 'target': scope.target,
        'message_ids': list(scope.message_ids), 'messages': messages,
    }})
    return messages
