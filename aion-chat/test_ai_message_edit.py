"""Text edits must preserve the transcript and feed the next model context."""
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite
from database import ensure_sync_events
import scene_migration
import resident_scenes as scenes
import residents
from fastapi import HTTPException

import context_builder
from routes import chat, chatroom


class AiMessageEditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'chat.db'
        async with self.db() as db:
            await db.executescript("""
                CREATE TABLE messages(id TEXT PRIMARY KEY, conv_id TEXT, role TEXT,
                    content TEXT, created_at REAL, attachments TEXT, starred INTEGER);
                CREATE TABLE chatroom_rooms(id TEXT PRIMARY KEY, type TEXT);
                CREATE TABLE chatroom_messages(id TEXT PRIMARY KEY, room_id TEXT, sender TEXT,
                    content TEXT, created_at REAL, attachments TEXT, reasoning_content TEXT);
                INSERT INTO chatroom_rooms VALUES('group','group'),('private','connor_1v1');
            """)
            await ensure_sync_events(db)
            await db.commit()
            # 与启动时相同：旧结构的聊天室先迁移到成员表，再按成员判定读写。
            await scene_migration.migrate(db)
        for target in (chat, chatroom, context_builder):
            p = patch.object(target, 'get_db', self.db)
            p.start()
            self.addCleanup(p.stop)
        for target, name in ((chat.manager, 'broadcast'), (chat, 'export_conversation'),
                             (chatroom, 'broadcast_synced')):
            p = patch.object(target, name, AsyncMock())
            p.start()
            self.addCleanup(p.stop)

    @asynccontextmanager
    async def db(self):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            yield db

    async def insert(self, table, msg_id, room, sender):
        async with self.db() as db:
            columns = ('id,conv_id,role,content,created_at,attachments,starred' if table == 'messages'
                       else 'id,room_id,sender,content,created_at,attachments,reasoning_content')
            await db.execute(f'INSERT INTO {table}({columns}) VALUES(?,?,?,?,?,?,?)',
                             (msg_id, room, sender, '旧错字', 123,
                              json.dumps([{'type': 'image', 'url': '/keep.png'}]),
                              1 if table == 'messages' else '保留思考'))
            await db.commit()

    async def rows(self, table):
        async with self.db() as db:
            return [dict(r) for r in await (await db.execute(f'SELECT * FROM {table} ORDER BY id')).fetchall()]

    async def test_edits_in_all_chats_preserve_other_fields_and_reach_context(self):
        for table, room, sender, who, route in (
            ('messages', 'main', 'assistant', 'aion', chat),
            ('chatroom_messages', 'group', 'aion', 'aion', chatroom),
            ('chatroom_messages', 'group', 'connor', 'connor', chatroom),
            ('chatroom_messages', 'private', 'connor', 'connor', chatroom),
        ):
            with self.subTest(room=room, sender=sender):
                msg_id = room + sender
                await self.insert(table, msg_id, room, sender)
                await self.insert(table, msg_id + '-later', room, 'user')
                before = await self.rows(table)
                content = '修正后的文本\n\n[HOME:on|不会执行]\n  保留缩进  '
                result = await route.update_message(msg_id, route.MsgUpdate(content=content))
                expected = [{**r, 'content': content} if r['id'] == msg_id else r for r in before]
                self.assertEqual(await self.rows(table), expected)
                self.assertEqual(result['message']['content'], content)
                merged = await context_builder.fetch_merged_timeline(who, 100, conv_id='main')
                saved = next(m for m in merged if m['id'] == msg_id)
                self.assertEqual(saved['content'], content)
                history = context_builder.render_merged_timeline([saved], who)
                self.assertTrue(any('修正后的文本' in m['content'] for m in history))
                self.assertFalse(any('旧错字' in m['content'] for m in history))

    async def test_invalid_edits_leave_messages_unchanged(self):
        for table, route, ai_sender in (('messages', chat, 'assistant'),
                                        ('chatroom_messages', chatroom, 'connor')):
            await self.insert(table, 'ai', 'private', ai_sender)
            await self.insert(table, 'system', 'private', 'system')
            before = await self.rows(table)
            for msg_id, content, status in (('ai', ' \n ', 400), ('missing', '新文本', 404),
                                            ('system', '新文本', 400)):
                with self.subTest(table=table, msg_id=msg_id):
                    with self.assertRaises(HTTPException) as raised:
                        await route.update_message(msg_id, route.MsgUpdate(content=content))
                    self.assertEqual(raised.exception.status_code, status)
                    self.assertEqual(await self.rows(table), before)

    async def test_resident_edit_checks_historical_presence_and_anonymity(self):
        actor = '5b0f4f3e-9d5c-4c4e-8f43-6f4f1c1b2a77'
        self.enterContext(patch.object(residents, 'DIRECTORY', residents.Directory([
            *residents.DIRECTORY.active(), residents.Resident('小满', actor),
        ])))
        await self.insert('chatroom_messages', 'too-early', 'group', 'user')
        async with self.db() as db:
            await scenes.join(db, 'group', actor)
            await db.commit()
        await self.insert('chatroom_messages', 'reply', 'group', actor)
        await self.insert('chatroom_messages', 'later', 'group', 'user')
        async with self.db() as db:
            await scenes.leave(db, 'group', actor)
            await db.commit()
        self.enterContext(patch.object(residents, 'DIRECTORY', residents.Directory([
            *(r for r in residents.DIRECTORY.active() if r.id != actor),
            residents.Resident('小满', actor, active=False),
        ])))
        await self.insert('chatroom_messages', 'not-registered', 'group', 'user')
        # 注入绕过写入守卫的旧坏数据，验证原位编辑不会给错误署名背书。
        async with self.db() as db:
            await db.executemany("UPDATE chatroom_messages SET sender=? WHERE id=?",
                                 [(actor, 'too-early'), ('made-up', 'not-registered')])
            await db.commit()
        before = await self.rows('chatroom_messages')
        options = {'anonymous': {'active': True, 'aliases': {actor: '匿名甲'}}}
        chatroom.broadcast_synced.reset_mock()
        with patch.object(chatroom.group_room_options, 'get_room_options', return_value=options):
            with self.assertRaises(HTTPException):
                await chatroom.update_message('reply', chatroom.MsgUpdate(content='不应写入'))
        for message_id in ('too-early', 'not-registered', 'later'):
            with self.assertRaises(HTTPException):
                await chatroom.update_message(message_id, chatroom.MsgUpdate(content='不应写入'))
        self.assertEqual(await self.rows('chatroom_messages'), before)
        chatroom.broadcast_synced.assert_not_awaited()
        result = await chatroom.update_message('reply', chatroom.MsgUpdate(content='修好'))
        self.assertEqual(result['message']['sender'], actor)
        self.assertEqual(await self.rows('chatroom_messages'), [
            {**r, 'content': '修好'} if r['id'] == 'reply' else r for r in before
        ])
