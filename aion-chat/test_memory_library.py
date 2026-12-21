"""Small integration checks for the shared memory manager (temporary database only)."""
import asyncio
import json
import tempfile
import unittest
import scene_migration
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import memory_library as library
import memory_compression
from memory_observability import init_recall_stats


class MemoryLibraryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'library.db'
        self.connect = lambda: aiosqlite.connect(self.path)
        self.patches = [patch.object(m, 'get_db', self.connect) for m in (library, memory_compression)]
        self.patches += [patch.object(library, 'get_embedding', AsyncMock(return_value=None)),
                         patch.object(library, '_names', return_value=('用户','主AI','第二AI')),
                         patch.object(library, '_broadcast', AsyncMock())]
        for p in self.patches:
            p.start()
        async with self.connect() as db:
            for table in ('memories', 'chatroom_memories'):
                await db.execute(f'''CREATE TABLE {table} (
                    id TEXT PRIMARY KEY, content TEXT, type TEXT DEFAULT 'daily', scope TEXT DEFAULT 'connor',
                    room_id TEXT, source_conv TEXT, created_at REAL DEFAULT 100, source_start_ts REAL,
                    source_end_ts REAL, source_msg_id TEXT, keywords TEXT DEFAULT '', importance REAL DEFAULT .5,
                    embedding BLOB, unresolved INTEGER DEFAULT 0, memory_kind TEXT DEFAULT 'daily',
                    evidence_summary TEXT DEFAULT '', evidence_detail_level TEXT DEFAULT 'summary',
                    archive_state TEXT DEFAULT 'active', compression_stage INTEGER DEFAULT 0,
                    period_kind TEXT DEFAULT '', compression_batch_id TEXT DEFAULT '', source_memory_ids TEXT)''')
                await db.executemany(f'INSERT INTO {table} (id,content,archive_state,source_msg_id) VALUES (?,?,?,?)',
                                     [('one','花市','cold','["private:m"]'), ('two','早餐','active',None)])
                await db.execute(f"INSERT INTO {table} (id,content,compression_stage,compression_batch_id,source_memory_ids) VALUES ('summary','花市摘要',1,'batch','[\"one\"]')")
                await db.execute(f"INSERT INTO {table} (id,content,period_kind,compression_batch_id,source_memory_ids) VALUES ('fact','提炼事实','fact','batch','[\"one\"]')")
            await init_recall_stats(db)
            await db.execute("INSERT INTO chatroom_memories (id,content,scope) VALUES ('other','旧群聊库','group')")
            await db.execute('CREATE TABLE memory_compression_batch_inputs (batch_id TEXT, store TEXT, memory_id TEXT)')
            await db.execute('CREATE TABLE messages (id TEXT, conv_id TEXT, role TEXT, content TEXT, created_at REAL)')
            await db.execute('CREATE TABLE chatroom_rooms (id TEXT, type TEXT)')
            await db.execute('CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT, content TEXT, created_at REAL)')
            await db.commit()
            # 与启动时相同：旧结构聊天室先迁移到成员表，再按成员判定读写。
            await scene_migration.migrate(db)
            await db.execute("INSERT INTO messages VALUES ('m','window','system','拍一拍',100)")
            await db.execute("INSERT INTO chatroom_rooms(id, type) VALUES ('private','connor_1v1')")
            await db.execute("INSERT INTO chatroom_messages(id, room_id, sender, content, created_at) VALUES ('c','private','system','点歌',100)")
            await db.commit()
        app = FastAPI()
        app.include_router(library.router)
        self.client = TestClient(app)

    async def asyncTearDown(self):
        self.client.close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    async def test_archive_filter_and_equal_time_paging_keep_stores_separate(self):
        for store in ('main','chatroom'):
            url = f'/api/memory-library/{store}?view=atoms&limit=1'
            first = self.client.get(url).json()
            second = self.client.get(url + '&page=2').json()
            self.assertEqual(first['total'], 2)
            self.assertEqual({first['items'][0]['id'], second['items'][0]['id']}, {'one','two'})
            cold = self.client.get(url + '&state=cold&q=花市').json()
            self.assertEqual([m['id'] for m in cold['items']], ['one'])
        self.assertEqual(self.client.get('/api/memory-library/chatroom/other').status_code, 404)

    async def test_lan_thought_is_separate_and_never_counted_as_long_term(self):
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO memories (id,content,type,source_msg_id,archive_state) "
                "VALUES (?,?,?,?,?)",
                ('thought-1','岚的想法：值得以后继续琢磨。','lan_thought','[]','active'),
            )
            await db.commit()
        thought = self.client.get('/api/memory-library/main?kind=lan_thought').json()
        self.assertEqual([row['id'] for row in thought['items']], ['thought-1'])
        self.assertEqual(thought['items'][0]['memory_kind'], 'lan_thought')
        long_term = self.client.get('/api/memory-library/main?kind=long_term').json()
        self.assertNotIn('thought-1', [row['id'] for row in long_term['items']])
        self.assertEqual(
            400,
            self.client.post(
                '/api/memory-library/chatroom',
                json={'content':'不是岚的记忆','memory_kind':'lan_thought'},
            ).status_code,
        )

    async def test_lumi_thought_is_separate_in_chatroom_store(self):
        res = self.client.post(
            '/api/memory-library/chatroom',
            json={'content': 'Lumi 想记住的长期念头', 'memory_kind': 'lumi_thought'},
        )
        self.assertEqual(res.status_code, 200)
        thought_id = res.json()['id']
        thought = self.client.get('/api/memory-library/chatroom?kind=lumi_thought').json()
        self.assertEqual([row['id'] for row in thought['items']], [thought_id])
        self.assertEqual(thought['items'][0]['memory_kind'], 'lumi_thought')
        long_term = self.client.get('/api/memory-library/chatroom?kind=long_term').json()
        self.assertNotIn(thought_id, [row['id'] for row in long_term['items']])
        self.assertEqual(
            400,
            self.client.post(
                '/api/memory-library/main',
                json={'content': '不是主库的记忆', 'memory_kind': 'lumi_thought'},
            ).status_code,
        )

    async def test_large_library_returns_only_requested_page_without_vectors(self):
        async with self.connect() as db:
            await db.executemany('INSERT INTO memories (id,content,embedding) VALUES (?,?,?)',
                                 [(f'bulk-{i:04}', '分页测试', b'large-vector') for i in range(2138)])
            await db.commit()
        url = '/api/memory-library/main?view=atoms&limit=20'
        first = self.client.get(url).json()
        last = self.client.get(url + '&page=107').json()
        self.assertEqual((last['total'], last['page'], len(last['items'])), (2140, 107, 20))
        self.assertTrue({m['id'] for m in first['items']}.isdisjoint(m['id'] for m in last['items']))
        self.assertTrue(all('embedding' not in m for m in first['items'] + last['items']))
        self.assertEqual(self.client.get(url + '&page=999').json()['page'], 107)

    async def test_edit_preserves_sources_and_delete_requires_acknowledging_relations(self):
        async with self.connect() as db:
            await db.execute("UPDATE memories SET embedding=? WHERE id='one'", (b'old-vector',))
            await db.commit()
        response = self.client.put('/api/memory-library/main/one', json={'content':'新的花市记忆','memory_kind':'long_term','keywords':'花市'})
        self.assertEqual(response.status_code, 200)
        async with self.connect() as db:
            row = await (await db.execute("SELECT source_msg_id, archive_state, embedding FROM memories WHERE id='one'")).fetchone()
        self.assertEqual(row, ('["private:m"]','cold',None))
        self.assertEqual(self.client.delete('/api/memory-library/main/one').status_code, 409)
        self.assertEqual(self.client.delete('/api/memory-library/main/one?confirm_related=true').status_code, 200)
        self.assertEqual(self.client.get('/api/memory-library/chatroom/one').status_code, 200)
        async with self.connect() as db:
            self.assertEqual((await (await db.execute("SELECT content,source_memory_ids FROM memories WHERE id='summary'")).fetchone()), ('花市摘要','[]'))
            self.assertEqual((await (await db.execute('SELECT COUNT(*) FROM messages')).fetchone())[0], 1)

    async def test_sources_include_system_events_and_reject_other_store_private_chat(self):
        result = self.client.get('/api/memory-library/main/one/sources').json()
        self.assertEqual([m['content'] for m in result['messages']], ['拍一拍'])
        self.assertEqual(self.client.get('/api/memory-library/chatroom/one/sources').json()['messages'], [])
        async with self.connect() as db:
            await db.execute("UPDATE memories SET source_msg_id='[\"chatroom:c\"]' WHERE id='two'")
            await db.execute("UPDATE chatroom_memories SET source_msg_id='[\"chatroom:c\"]' WHERE id='two'")
            await db.commit()
        self.assertEqual(self.client.get('/api/memory-library/main/two/sources').json()['messages'], [])
        self.assertEqual(self.client.get('/api/memory-library/chatroom/two/sources').json()['messages'][0]['content'], '点歌')

    async def test_source_paging_and_explicit_empty_selection(self):
        async with self.connect() as db:
            await db.execute("UPDATE memories SET source_msg_id='private:m' WHERE id='one'")
            await db.execute("UPDATE memories SET source_start_ts=100,source_end_ts=100 WHERE id='two'")
            await db.executemany('INSERT INTO messages VALUES (?,?,?,?,?)', [(f'page-{i:02}','window','user','来源',100) for i in range(52)])
            await db.commit()
        self.assertEqual(self.client.get('/api/memory-library/main/one/sources').json()['total'], 1)
        first = self.client.get('/api/memory-library/main/two/sources').json()
        second = self.client.get('/api/memory-library/main/two/sources?page=2').json()
        self.assertEqual((len(first['messages']), len(second['messages']), first['total']), (50,3,53))
        self.assertFalse(first['exact'])
        self.assertEqual(len({m['id'] for m in first['messages'] + second['messages']}), 53)
        self.assertEqual(self.client.put('/api/memory-library/main/two/sources', json={'source_message_ids':[]}).status_code, 200)
        self.assertEqual(self.client.get('/api/memory-library/main/two/sources').json()['total'], 0)

    async def test_create_and_input_validation(self):
        for store in ('main','chatroom'):
            response = self.client.post(f'/api/memory-library/{store}', json={'content':'新记忆','memory_kind':'daily','date':'2026-10-03','keywords':'生活'})
            self.assertEqual(response.status_code, 200)
            item = self.client.get(f'/api/memory-library/{store}/' + response.json()['id']).json()['item']
            self.assertEqual(item['memory_kind'], 'daily')
            self.assertEqual(item['keywords'], '生活')
        self.assertEqual(self.client.post('/api/memory-library/main', json={'content':'  '}).status_code, 422)
        self.assertEqual(self.client.get('/api/memory-library/main?start=2026-10-04&end=2026-10-03').status_code, 400)

    async def test_friend_category_is_separate_and_can_be_reclassified(self):
        for store in ('main','chatroom'):
            url = f'/api/memory-library/{store}'
            created = self.client.post(url, json={'content':'和朋友看兔子的约定','memory_kind':'friend'})
            self.assertEqual(created.status_code, 200)
            mem_id = created.json()['id']
            friends = self.client.get(url+'?kind=friend').json()['items']
            self.assertEqual([m['id'] for m in friends], [mem_id])
            self.assertEqual(friends[0]['memory_kind'], 'friend')
            self.assertNotIn(mem_id, [m['id'] for m in self.client.get(url+'?kind=long_term').json()['items']])
            self.assertEqual(self.client.put(url+'/'+mem_id, json={'content':'约定保留','memory_kind':'long_term'}).status_code, 200)
            self.assertEqual(self.client.get(url+'?kind=friend').json()['total'], 0)

    async def test_unresolved_view_and_category_find_old_records_in_both_stores(self):
        async with self.connect() as db:
            for table in ('memories', 'chatroom_memories'):
                await db.execute(f"UPDATE {table} SET unresolved=1 WHERE id IN ('one','summary')")
            await db.execute("UPDATE chatroom_memories SET unresolved=1 WHERE id='other'")
            await db.commit()
        for store in ('main', 'chatroom'):
            url = f'/api/memory-library/{store}'
            for query in ('view=unresolved', 'kind=unresolved'):
                response = self.client.get(url + '?' + query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual({m['id'] for m in response.json()['items']}, {'one', 'summary'})
                page = self.client.get(url + '?' + query + '&q=花市&limit=1&page=2').json()
                self.assertEqual((page['total'], page['page'], len(page['items'])), (2, 2, 1))
            self.assertEqual(self.client.get(url + '?view=unresolved&kind=friend').json()['total'], 0)
            response = self.client.put(url + '/one', json={'content':'花市','memory_kind':'daily','unresolved':False})
            self.assertEqual(response.status_code, 200)
            self.assertEqual([m['id'] for m in self.client.get(url + '?view=unresolved').json()['items']], ['summary'])
            item = self.client.get(url + '/one').json()['item']
            self.assertEqual((item['archive_state'], item['source_msg_id']), ('cold', '["private:m"]'))

    async def test_downgrading_compressed_fact_to_daily_promotes_stage_and_avoids_recompression(self):
        for store in ('main', 'chatroom'):
            response = self.client.put(
                f'/api/memory-library/{store}/fact',
                json={'content': '没那么重要的提炼事实', 'memory_kind': 'daily'},
            )
            self.assertEqual(response.status_code, 200)
            item = self.client.get(f'/api/memory-library/{store}/fact').json()['item']
            self.assertEqual(item['memory_kind'], 'daily')
            self.assertEqual(item['compression_stage'], 1)
            self.assertEqual(item['period_kind'], 'day')

    async def test_mailbox_unread_filters_actions_and_edit_confirms(self):
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO memories (id,content,type,period_kind,compression_stage,archive_state,embedding) "
                "VALUES ('wk','一周回忆','daily','week',2,'active',X'0102')"
            )
            await db.execute(
                "INSERT INTO memories (id,content,type,period_kind,compression_stage,archive_state) "
                "VALUES ('mo','月度大事','daily','month',3,'active')"
            )
            await db.execute(
                "INSERT INTO memories (id,content,type,period_kind,compression_stage,archive_state,embedding) "
                "VALUES ('imp','喜欢喝桂花乌龙','important','',0,'active',X'0304')"
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id,content,scope,memory_kind,period_kind,compression_stage,archive_state) "
                "VALUES ('cr-imp','周日逛美术馆','connor','long_term','',0,'active')"
            )
            await db.commit()

        unread = self.client.get('/api/memory-library/mailbox/unread').json()
        # main: fact + wk + mo + imp = 4; chatroom: fact + cr-imp = 2 (excludes daily 'two','summary' & cold 'one')
        self.assertEqual(unread, {'count': 6, 'main': 4, 'chatroom': 2})

        wk_only = self.client.get('/api/memory-library/main/mailbox?status=pending&category=week').json()
        self.assertEqual([x['id'] for x in wk_only['items']], ['wk'])
        self.assertEqual(wk_only['counts'], {'week': 1, 'month': 1, 'fact': 1, 'important': 1})

        # Confirm month card
        res = self.client.post('/api/memory-library/main/mo/mailbox-action', json={'action': 'confirm'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['item']['review_state'], 'confirmed')
        self.assertEqual(self.client.get('/api/memory-library/mailbox/unread').json()['main'], 3)
        confirmed = self.client.get('/api/memory-library/main/mailbox?status=confirmed').json()
        self.assertEqual([x['id'] for x in confirmed['items']], ['mo'])

        # Downgrade week card to daily (exits mailbox and will not re-enter daily compression)
        res = self.client.post('/api/memory-library/main/wk/mailbox-action', json={'action': 'downgrade_daily'})
        self.assertEqual(res.status_code, 200)
        wk_item = res.json()['item']
        self.assertEqual((wk_item['memory_kind'], wk_item['compression_stage'], wk_item['period_kind'], wk_item['review_state']),
                         ('daily', 2, 'day', 'confirmed'))
        self.assertEqual(self.client.get('/api/memory-library/main/mailbox?status=all&category=week').json()['total'], 0)

        # Cold archive drops embedding and marks confirmed
        res = self.client.post('/api/memory-library/main/imp/mailbox-action', json={'action': 'cold_archive'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['item']['archive_state'], 'cold')
        async with self.connect() as db:
            emb = (await (await db.execute("SELECT embedding FROM memories WHERE id='imp'")).fetchone())[0]
        self.assertIsNone(emb)

        # 信箱的「保存并签收」显式确认，不与记忆库的普通保存混用。
        res = self.client.put('/api/memory-library/chatroom/cr-imp', json={
            'content': '周日一起逛了美术馆', 'memory_kind': 'long_term', 'confirm_review': True,
        })
        self.assertEqual(res.status_code, 200)
        edited = self.client.get('/api/memory-library/chatroom/cr-imp').json()['item']
        self.assertEqual(edited['review_state'], 'confirmed')
        self.assertEqual(self.client.get('/api/memory-library/mailbox/unread').json()['chatroom'], 1)

    async def test_new_and_reclassified_long_term_cards_are_delivered_without_compression(self):
        for store in ('main', 'chatroom'):
            with self.subTest(store=store):
                url = f'/api/memory-library/{store}'
                body = {'content': '我记得我们约好一起看海', 'memory_kind': 'long_term'}
                created = self.client.post(url, json=body).json()['id']
                pending = f'{url}/mailbox?status=pending&category=important'
                self.assertEqual({item['id'] for item in self.client.get(pending).json()['items']}, {created})
                edited = self.client.put(f'{url}/{created}', json=body)
                self.assertEqual(edited.json()['review_state'], 'pending')

                # 重新提级一张曾签收、后来降级的卡，以及一张冷藏原文。
                self.client.post(f'{url}/{created}/mailbox-action', json={'action': 'downgrade_daily'})
                for card_id in (created, 'one'):
                    for _ in range(2):
                        result = self.client.put(f'{url}/{card_id}', json=body)
                        self.assertEqual(result.status_code, 200)
                        self.assertEqual(result.json()['review_state'], 'pending')
                items = {item['id']: item for item in self.client.get(pending).json()['items']}
                self.assertEqual(set(items), {created, 'one'})
                self.assertEqual(self.client.get('/api/memory-library/mailbox/unread').json()[store], 3)
                self.assertIsNone(items[created]['reviewed_at'])
                self.assertEqual(items['one']['archive_state'], 'cold')

                result = self.client.put(f'{url}/{created}', json={**body, 'confirm_review': True})
                self.assertEqual(result.json()['review_state'], 'confirmed')
                result = self.client.put(f'{url}/{created}', json=body)
                self.assertEqual(result.json()['review_state'], 'confirmed')
                self.assertEqual({item['id'] for item in self.client.get(pending).json()['items']}, {'one'})

    async def test_lumi_chat_writes_go_straight_to_its_own_mailbox(self):
        import chatroom
        from routes import chatroom as chatroom_routes
        from ws import manager

        pending = '/api/memory-library/chatroom/mailbox?status=pending&category=important'
        unread_url = '/api/memory-library/mailbox/unread'
        unread_before = self.client.get(unread_url).json()
        async with self.connect() as db:
            await db.execute("INSERT INTO chatroom_rooms(id, type) VALUES ('group','group')")
            await db.commit()

        with patch.object(chatroom, 'get_db', self.connect), \
             patch.object(chatroom_routes, 'get_db', self.connect), \
             patch.object(chatroom, 'get_embedding', AsyncMock(return_value=None)), \
             patch.object(chatroom_routes, '_name_for_identity', return_value='Lumi'), \
             patch.object(chatroom_routes, '_chatroom_sys_msg', AsyncMock()), \
             patch.object(manager, 'broadcast', AsyncMock()):
            for offset, room_id in enumerate(('private', 'group'), start=1):
                with self.subTest(room=room_id):
                    user_id, reply_id = f'user-{room_id}', f'reply-{room_id}'
                    user_text = '下周和我一起去看海。'
                    reply_text = '我会记住这个约定。'
                    content = f'我和知约好了一起去看海。知说：「{user_text}」我说：「{reply_text}」'
                    async with self.connect() as db:
                        await db.executemany("INSERT INTO chatroom_messages(id, room_id, sender, content, created_at) VALUES (?,?,?,?,?)", [
                            (user_id, room_id, 'user', user_text, 200 + 2 * offset),
                            (reply_id, room_id, 'connor', reply_text, 201 + 2 * offset),
                        ])
                        await db.commit()

                    visible, triggered = await chatroom_routes._process_chatroom_commands(
                        f'{reply_text} [MEMORY:长期重要|{content}]',
                        room_id, 'connor', reply_id, asyncio.Queue(), user_text=user_text,
                    )
                    self.assertEqual(visible, reply_text)
                    saved, = triggered['saved_memories']
                    item, = [item for item in self.client.get(pending).json()['items'] if item['id'] == saved['mem_id']]
                    self.assertEqual(item['content'], content)
                    self.assertEqual(item['scope'], 'connor')
                    self.assertEqual(json.loads(item['source_msg_id']), [f'chatroom:{user_id}', f'chatroom:{reply_id}'])
                    unread = self.client.get(unread_url).json()
                    self.assertEqual(unread['chatroom'], unread_before['chatroom'] + offset)
                    self.assertEqual(unread['main'], unread_before['main'])

    async def test_chat_sidebar_kind_changes_reopen_the_mailbox_review(self):
        from routes import chatroom, memories

        self.client.app.include_router(chatroom.router)
        self.client.app.include_router(memories.router)
        async with self.connect() as db:
            await library._ensure_review_columns(db)
            await db.execute("UPDATE chatroom_memories SET source_start_ts=100,source_end_ts=101 WHERE id='two'")
            await db.commit()

        with patch.object(memories, 'get_db', self.connect), \
             patch.object(memories, 'append_sync_event', AsyncMock(return_value=1)), \
             patch.object(memories.manager, 'broadcast', AsyncMock()), \
             patch.object(chatroom, 'get_db', self.connect):
            for store, method, url in (
                ('main', 'PATCH', '/api/memories/two/kind'),
                ('chatroom', 'PUT', '/api/chatroom/memories/two'),
            ):
                with self.subTest(store=store):
                    mb = f'/api/memory-library/{store}'
                    pending = f'{mb}/mailbox?status=pending&category=important'
                    result = self.client.request(method, url, json={'memory_kind': 'long_term'})
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual([item['id'] for item in self.client.get(pending).json()['items']], ['two'])
                    self.client.post(f'{mb}/two/mailbox-action', json={'action': 'downgrade_daily'})
                    self.assertEqual(self.client.get(pending).json()['total'], 0)
                    for _ in range(2):
                        result = self.client.request(method, url, json={'memory_kind': 'long_term'})
                        self.assertEqual(result.status_code, 200)
                    item, = self.client.get(pending).json()['items']
                    self.assertEqual((item['id'], item['review_state'], item['reviewed_at']), ('two', 'pending', None))

    async def test_downgrading_week_and_month_never_regresses_stage_into_weekly_recompression(self):
        old_when = 1_700_000_000.0
        async with self.connect() as db:
            for tbl in ('memories', 'chatroom_memories'):
                await db.execute(f'UPDATE {tbl} SET created_at=? WHERE created_at < 1000000', (old_when,))
            for col, spec in (('period_start_ts', 'REAL'), ('period_end_ts', 'REAL')):
                for tbl in ('memories', 'chatroom_memories'):
                    cols = {r[1] for r in await (await db.execute(f'PRAGMA table_info({tbl})')).fetchall()}
                    if col not in cols:
                        await db.execute(f'ALTER TABLE {tbl} ADD COLUMN {col} {spec}')
            await db.execute(
                "INSERT INTO memories (id,content,type,created_at,source_start_ts,source_end_ts,period_start_ts,period_end_ts,"
                "period_kind,compression_stage,archive_state) VALUES ('old-wk','周卡A','daily',?,?,?,?,?,'week',2,'active')",
                (old_when, old_when, old_when, old_when, old_when + 86400),
            )
            await db.execute(
                "INSERT INTO memories (id,content,type,created_at,source_start_ts,source_end_ts,period_start_ts,period_end_ts,"
                "period_kind,compression_stage,archive_state) VALUES ('old-mo','月卡B','daily',?,?,?,?,?,'month',3,'active')",
                (old_when, old_when, old_when, old_when, old_when + 86400),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id,content,scope,created_at,source_start_ts,source_end_ts,period_start_ts,period_end_ts,"
                "memory_kind,period_kind,compression_stage,archive_state) VALUES ('cr-mo','Lumi月卡','connor',?,?,?,?,?,'daily','month',3,'active')",
                (old_when, old_when, old_when, old_when, old_when + 86400),
            )
            await db.commit()

        # Ordinary PUT edits keeping memory_kind='daily' must preserve week/month period_kind & confirmed mailbox membership.
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO memories (id,content,type,created_at,source_start_ts,source_end_ts,period_start_ts,period_end_ts,"
                "period_kind,compression_stage,archive_state) VALUES ('edit-wk','周卡原正文','daily',?,?,?,?,?,'week',2,'active')",
                (old_when, old_when, old_when, old_when, old_when + 86400),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id,content,scope,created_at,source_start_ts,source_end_ts,period_start_ts,period_end_ts,"
                "memory_kind,period_kind,compression_stage,archive_state) VALUES ('cr-edit-wk','Lumi周卡原正文','connor',?,?,?,?,?,'daily','week',2,'active')",
                (old_when, old_when, old_when, old_when, old_when + 86400),
            )
            await db.commit()
        for store, mid in (('main', 'edit-wk'), ('chatroom', 'cr-edit-wk')):
            put_res = self.client.put(
                f'/api/memory-library/{store}/{mid}',
                json={'content': '编辑后的周卡', 'keywords': '新词', 'memory_kind': 'daily'},
            )
            self.assertEqual(put_res.status_code, 200)
            edited = self.client.get(f'/api/memory-library/{store}/{mid}').json()['item']
            self.assertEqual((edited['period_kind'], edited['compression_stage'], edited['review_state']), ('week', 2, 'confirmed'))
            confirmed_wk = self.client.get(f'/api/memory-library/{store}/mailbox?status=confirmed&category=week').json()
            self.assertIn(mid, [it['id'] for it in confirmed_wk['items']])
            self.assertGreaterEqual(confirmed_wk['counts']['week'], 1)

        wk_down = self.client.post('/api/memory-library/main/old-wk/mailbox-action', json={'action': 'downgrade_daily'}).json()['item']
        mo_down = self.client.post('/api/memory-library/main/old-mo/mailbox-action', json={'action': 'downgrade_daily'}).json()['item']
        cr_down = self.client.post('/api/memory-library/chatroom/cr-mo/mailbox-action', json={'action': 'downgrade_daily'}).json()['item']
        self.assertEqual((wk_down['compression_stage'], wk_down['period_kind']), (2, 'day'))
        self.assertEqual((mo_down['compression_stage'], mo_down['period_kind']), (3, 'day'))
        self.assertEqual((cr_down['compression_stage'], cr_down['period_kind']), (3, 'day'))

        future_now = old_when + 200 * 86400
        for store in ('main', 'chatroom'):
            for lvl in ('daily', 'weekly', 'monthly'):
                preview = await memory_compression.compression_preview(store, lvl, now_ts=future_now)
                all_ids = [mid for p in preview['periods'] for mid in p['memory_ids']]
                for downgraded_id in ('old-wk', 'old-mo', 'cr-mo'):
                    self.assertNotIn(downgraded_id, all_ids)

    async def test_passive_source_details_filter_and_label_legacy_approximate_batches(self):
        import memory as main_mem
        import chatroom as cr_mem

        async with self.connect() as db:
            await db.execute("ALTER TABLE chatroom_rooms ADD COLUMN updated_at REAL DEFAULT 0")
            await db.executemany(
                "INSERT INTO messages (id,conv_id,role,content,created_at) VALUES (?,?,?,?,?)",
                [
                    ('p-hit', 'c1', 'user', '一起喝了桂花乌龙茶', 100),
                    ('p-noise', 'c1', 'user', '今天路过菜市场买了个西瓜', 101),
                    ('p-unlinked', 'c1', 'user', '未关联窗口路人话题', 105),
                ],
            )
            await db.executemany(
                "INSERT INTO chatroom_messages (id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)",
                [
                    ('cm-hit', 'private', 'user', 'Lumi聊到桂花香很舒服', 100),
                    ('cm-noise', 'private', 'user', 'Lumi帮我看了天气预报', 101),
                    ('cm-unlinked', 'private', 'user', 'Lumi未关联窗口话题', 105),
                ],
            )
            await db.execute(
                "INSERT INTO memories (id,content,archive_state,source_msg_id) VALUES ('raw-hit','喝桂花茶','cold','[\"private:p-hit\"]')"
            )
            await db.execute(
                "INSERT INTO memories (id,content,archive_state,source_msg_id) VALUES ('raw-noise','买西瓜','cold','[\"private:p-noise\"]')"
            )
            await db.execute(
                "INSERT INTO memories (id,content,archive_state,compression_stage,compression_batch_id,source_memory_ids) "
                "VALUES ('legacy-main','喝了桂花茶','active',1,'legacy-b',NULL)"
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id,content,scope,archive_state,source_msg_id) VALUES ('cr-hit','闻到桂花','connor','cold','[\"chatroom:cm-hit\"]')"
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id,content,scope,archive_state,source_msg_id) VALUES ('cr-noise','看天气','connor','cold','[\"chatroom:cm-noise\"]')"
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id,content,scope,archive_state,compression_stage,compression_batch_id,source_memory_ids) "
                "VALUES ('legacy-cr','聊到桂花香','connor','active',1,'legacy-cr-b',NULL)"
            )
            await db.executemany(
                "INSERT INTO memory_compression_batch_inputs (batch_id,store,memory_id) VALUES (?,?,?)",
                [
                    ('legacy-b', 'main', 'raw-hit'),
                    ('legacy-b', 'main', 'raw-noise'),
                    ('legacy-cr-b', 'chatroom', 'cr-hit'),
                    ('legacy-cr-b', 'chatroom', 'cr-noise'),
                ],
            )
            await db.commit()

        with patch.object(main_mem, 'get_db', self.connect), patch.object(
            main_mem, 'load_worldbook', return_value={'user_name': '用户', 'ai_name': '岚'}
        ), patch.object(cr_mem, 'get_db', self.connect), patch.object(
            cr_mem, 'get_chatroom_names', return_value=('用户', '岚', 'Lumi')
        ):
            main_detail = await main_mem.fetch_source_details([{'id': 'legacy-main', 'content': '喝了桂花茶', 'created_at': 100}], ['桂花'])
            cr_detail = await cr_mem.fetch_chatroom_source_details([{'id': 'legacy-cr', 'content': '聊到桂花香', 'created_at': 100}], ['桂花'])
            # When batch inputs do not match query keywords, do NOT fall through to unlinked time-window messages.
            main_miss = await main_mem.fetch_source_details(
                [{'id': 'legacy-main', 'content': '喝了桂花茶', 'created_at': 100, 'source_start_ts': 90, 'source_end_ts': 110}],
                ['未关联窗口'],
            )
            cr_miss = await cr_mem.fetch_chatroom_source_details(
                [{'id': 'legacy-cr', 'content': '聊到桂花香', 'created_at': 100, 'source_start_ts': 90, 'source_end_ts': 110}],
                ['Lumi未关联窗口'],
            )
            # Pure time-window fallback (no source_msg_id and no batch lineage) must be labeled non-exact.
            main_win = await main_mem.fetch_source_details(
                [{'id': 'no-lineage-main', 'content': '老记忆', 'created_at': 100, 'source_start_ts': 90, 'source_end_ts': 110}],
                ['西瓜'],
            )
            cr_win = await cr_mem.fetch_chatroom_source_details(
                [{'id': 'no-lineage-cr', 'content': 'Lumi老记忆', 'created_at': 100, 'source_start_ts': 90, 'source_end_ts': 110}],
                ['天气预报'],
            )

        self.assertIn('非精确关联', main_detail)
        self.assertIn('桂花乌龙茶', main_detail)
        self.assertNotIn('西瓜', main_detail)
        self.assertIn('非精确关联', cr_detail)
        self.assertIn('桂花香很舒服', cr_detail)
        self.assertNotIn('天气预报', cr_detail)
        self.assertEqual(main_miss, '')
        self.assertEqual(cr_miss, '')
        self.assertIn('非精确关联', main_win)
        self.assertIn('西瓜', main_win)
        self.assertIn('非精确关联', cr_win)
        self.assertIn('天气预报', cr_win)
