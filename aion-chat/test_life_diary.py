import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite

from life_diary_format import merge_document, new_document, parse_body, parse_frontmatter


class DiaryFormatTests(unittest.TestCase):
    def test_new_document_keeps_minimal_frontmatter(self):
        content = new_document('2026-11-08', {}, [{'kind': '自由记录', 'text': '窗外又有小鸟来了'}])
        self.assertIn('date: 2026-11-08', content)
        self.assertIn('weekday: 周日', content)
        self.assertIn('type: daily', content)
        self.assertIn('tags: [一日一页]', content)
        self.assertIn('> [!note] 🔄 自由记录', content)
        self.assertIn('> 窗外又有小鸟来了', content)

    def test_merge_preserves_external_blocks_and_unknown_keys(self):
        existing = (
            '---\n'
            'date: 2026-11-08\n'
            'weekday: 周日\n'
            'type: daily\n'
            'lunar: 十月廿一\n'
            'tags: [一日一页]\n'
            '---\n'
            '\n'
            '> [!note] 🔄 自由记录\n'
            '>\n'
            '> 探索新技术和玩法\n'
            '\n'
            '## Calendar\n'
            '\n'
            '- 10:00 全家吃饭\n'
            '\n'
            '## 📷 今日图片\n'
            '\n'
            '![[IMG_0001.jpg]]\n'
        )
        merged = merge_document(existing, date='2026-11-08',
                                fields={'exercise_type': ['网球']},
                                blocks=[{'kind': '自由记录', 'text': '去打网球了'}])
        self.assertIn('lunar: 十月廿一', merged)
        self.assertIn('## Calendar', merged)
        self.assertIn('- 10:00 全家吃饭', merged)
        self.assertIn('## 📷 今日图片', merged)
        self.assertIn('![[IMG_0001.jpg]]', merged)
        self.assertIn('exercise_type: [网球]', merged)
        self.assertIn('> 探索新技术和玩法', merged)
        self.assertIn('> 去打网球了', merged)

    def test_merge_appends_numbered_items_compactly(self):
        existing = ('---\ndate: 2026-11-08\n---\n\n'
                    '> [!success] ✅ 完成\n'
                    '>\n'
                    '> 1. 取快递\n')
        merged = merge_document(existing, date='2026-11-08', fields={},
                                blocks=[{'kind': '完成', 'text': '交了电费'}])
        self.assertIn('> 1. 取快递', merged)
        self.assertIn('> 2. 交了电费', merged)
        # 同一条目块内保持紧凑，不额外插入段落分隔
        self.assertNotIn('> 1. 取快递\n>\n', merged)

    def test_merge_does_not_duplicate_the_same_fragment(self):
        existing = ('---\ndate: 2026-11-08\n---\n\n'
                    '> [!note] 🔄 自由记录\n>\n> 去打网球了\n')
        once = merge_document(existing, date='2026-11-08', fields={},
                              blocks=[{'kind': '自由记录', 'text': '去打网球了'}])
        twice = merge_document(once, date='2026-11-08', fields={},
                               blocks=[{'kind': '自由记录', 'text': '去打网球了'}])
        self.assertEqual(once.count('去打网球了'), 1)
        self.assertEqual(twice.count('去打网球了'), 1)

    def test_merge_keeps_baby_age_line_untouched(self):
        existing = ('---\ndate: 2026-11-03\n---\n\n'
                    '> [!quote] 👶 元宝记录\n'
                    '>\n'
                    '> **今天元宝2岁9个月**\n'
                    '>\n'
                    '> 能记住班上几个小朋友的名字了\n')
        merged = merge_document(existing, date='2026-11-03', fields={},
                                blocks=[{'kind': '元宝记录', 'text': '自己取了个小名叫小包子'}])
        self.assertIn('> **今天元宝2岁9个月**', merged)
        self.assertIn('> 自己取了个小名叫小包子', merged)
        self.assertIn('能记住班上几个小朋友的名字了', merged)

    def test_new_blocks_follow_the_app_callout_order(self):
        existing = ('---\ndate: 2026-11-03\n---\n\n'
                    '> [!quote] 👶 元宝记录\n>\n> **今天元宝2岁9个月**\n\n'
                    '> [!note] 🔄 自由记录\n>\n> 探索新技术和玩法\n')
        merged = merge_document(existing, date='2026-11-03', fields={},
                                blocks=[{'kind': '完成', 'text': '把窗帘装好了'},
                                        {'kind': '小开心', 'text': '窗外又有小鸟来了'}])
        order = [chunk[0] for chunk in parse_body(merged.split('---\n', 2)[-1].splitlines())
                 if chunk and chunk[0].startswith('> [!')]
        self.assertEqual(order, ['> [!success] ✅ 完成', '> [!example] 🎁 小开心',
                                  '> [!quote] 👶 元宝记录', '> [!note] 🔄 自由记录'])

    def test_frontmatter_parser_keeps_block_lists(self):
        entries = parse_frontmatter(['mode:', '  - 维护', '  - 恢复', 'tags: [一日一页]'])
        self.assertEqual(entries[0]['value']['type'], 'list')
        self.assertEqual(entries[0]['value']['items'], ['维护', '恢复'])
        self.assertEqual(entries[1]['value']['items'], ['一日一页'])

    def test_body_parser_splits_on_blank_lines_only(self):
        chunks = parse_body(['> [!note] 🔄 自由记录', '>', '> 一段', '', '## Calendar', '', '- 事件'])
        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[0][0], '> [!note] 🔄 自由记录')
        self.assertEqual(chunks[1][0], '## Calendar')
        self.assertEqual(chunks[2][0], '- 事件')


class LifeDiaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import life_diary as service
        self.service = service
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'DiaryInbox'
        self.db_path = Path(self.tmp.name) / 'chat.db'
        self.db_patch = patch.object(service, 'get_db', self.connect)
        self.enabled_patch = patch.object(service, 'enabled', return_value=True)
        self.root_patch = patch.object(service, 'diary_root', return_value=self.root)
        self.model_patch = patch.object(service, '_call_model', AsyncMock(return_value={'days': []}))
        self.db_patch.start()
        self.enabled_patch.start()
        self.root_patch.start()
        self.model_mock = self.model_patch.start()
        async with self.connect() as db:
            await db.execute('CREATE TABLE messages (id TEXT, conv_id TEXT, role TEXT, content TEXT, created_at REAL)')
            await db.execute('CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT, content TEXT, created_at REAL)')
            await db.commit()
        await service.ensure_schema()

    async def asyncTearDown(self):
        self.model_patch.stop()
        self.root_patch.stop()
        self.enabled_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()

    def connect(self):
        return aiosqlite.connect(self.db_path)

    async def message(self, msg_id='one', *, text='今天去打网球了', role='user', scope='private', ts=None):
        ts = ts or time.time()
        private = scope == 'private'
        async with self.connect() as db:
            await db.execute(f'INSERT INTO {"messages" if private else "chatroom_messages"} VALUES (?,?,?,?,?)',
                             (msg_id, 'room', role, text, ts))
            await db.commit()
        return {'type': 'msg_created' if private else 'chatroom_msg_created', 'data': {
            'id': msg_id, 'conv_id' if private else 'room_id': 'room',
            'role' if private else 'sender': role, 'content': text, 'created_at': ts,
        }}

    def set_model(self, payload):
        self.model_mock.return_value = payload

    def diary_path(self, date):
        year, month, _ = date.split('-')
        return self.root / f'{year}-{month}' / f'{date}.md'

    async def test_only_user_messages_are_queued(self):
        await self.service.enqueue_event(await self.message('a', role='user'))
        await self.service.enqueue_event(await self.message('b', role='assistant'))
        async with self.connect() as db:
            rows = await (await db.execute('SELECT source_id FROM life_diary_jobs')).fetchall()
        self.assertEqual([row[0] for row in rows], ['private:a'])

    async def test_disabled_capability_collects_nothing(self):
        with patch.object(self.service, 'enabled', return_value=False):
            queued = await self.service.enqueue_event(await self.message('a'))
            ran = await self.service.maybe_run_batch(force=True)
        self.assertFalse(queued)
        self.assertFalse(ran)
        async with self.connect() as db:
            count = (await (await db.execute('SELECT count(*) FROM life_diary_jobs')).fetchone())[0]
        self.assertEqual(count, 0)

    async def test_batch_files_the_event_date_not_the_message_date(self):
        yesterday = (datetime.now().date() - timedelta(days=1)).isoformat()
        await self.service.enqueue_event(await self.message('a', text='昨天去打网球了，回来有点累'))
        self.set_model({'days': [{
            'date': yesterday, 'date_inferred': True,
            'fields': {'exercise_type': ['网球']},
            'blocks': [{'kind': '自由记录', 'text': '去打网球了，回来有点累'}],
            'sources': ['U1'],
        }]})
        ran = await self.service.maybe_run_batch(force=True)
        self.assertTrue(ran)
        path = self.diary_path(yesterday)
        self.assertTrue(path.exists())
        content = path.read_text(encoding='utf-8')
        self.assertIn(f'date: {yesterday}', content)
        self.assertIn('exercise_type: [网球]', content)
        self.assertIn('去打网球了，回来有点累', content)
        self.assertNotIn('baby_age', content)

    async def test_day_without_valid_source_is_ignored(self):
        await self.service.enqueue_event(await self.message('a'))
        self.set_model({'days': [{'date': datetime.now().date().isoformat(),
                                  'blocks': [{'kind': '自由记录', 'text': '凭空多出来的一条'}],
                                  'sources': ['U9']}]})
        await self.service.maybe_run_batch(force=True)
        self.assertFalse(self.diary_path(datetime.now().date().isoformat()).exists())

    async def test_app_computed_fields_are_dropped(self):
        today = datetime.now().date().isoformat()
        await self.service.enqueue_event(await self.message('a'))
        self.set_model({'days': [{'date': today,
                                  'fields': {'baby_age_years': 2, 'period_phase': '黄体期', 'mood': 7, 'today_keywords': ['雨后']},
                                  'blocks': [], 'sources': ['U1']}]})
        await self.service.maybe_run_batch(force=True)
        content = self.diary_path(today).read_text(encoding='utf-8')
        self.assertNotIn('baby_age_years', content)
        self.assertNotIn('period_phase', content)
        self.assertNotIn('mood:', content)
        self.assertIn('today_keywords: [雨后]', content)

    async def test_writing_the_same_fragment_twice_does_not_duplicate(self):
        today = datetime.now().date().isoformat()
        await self.service.enqueue_event(await self.message('a'))
        self.set_model({'days': [{'date': today,
                                  'blocks': [{'kind': '自由记录', 'text': '窗外又有小鸟来了'}],
                                  'sources': ['U1']}]})
        await self.service.maybe_run_batch(force=True)
        day = {'date': today, 'fields': {}, 'blocks': [{'kind': '自由记录', 'text': '窗外又有小鸟来了'}],
               'sources': ['U1'], 'date_inferred': False}
        await self.service._write_diary(day, {'U1': 'private:a'}, {'U1': time.time()})
        content = self.diary_path(today).read_text(encoding='utf-8')
        self.assertEqual(content.count('窗外又有小鸟来了'), 1)

    async def test_fragments_are_indexed_for_later_withdrawal(self):
        today = datetime.now().date().isoformat()
        await self.service.enqueue_event(await self.message('a'))
        self.set_model({'days': [{'date': today,
                                  'blocks': [{'kind': '自由记录', 'text': '今天心情不错'}],
                                  'sources': ['U1']}]})
        await self.service.maybe_run_batch(force=True)
        async with self.connect() as db:
            rows = await (await db.execute(
                'SELECT diary_date, field_key, value, source_ids FROM life_diary_fragments')).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], today)
        self.assertEqual(rows[0][1], 'block:自由记录')
        self.assertIn('private:a', rows[0][3])

    async def test_daily_schedule_waits_for_2100_and_runs_once_per_day(self):
        # 老消息（即使超过 30 分钟）在 21:00 前也不会自动触发；手动 force 仍可立刻跑
        old_ts = datetime(2026, 11, 18, 0, 29).timestamp()
        await self.service.enqueue_event(await self.message('old', ts=old_ts))
        with patch.object(self.service.time, 'time', return_value=datetime(2026, 11, 18, 20, 59).timestamp()):
            self.assertFalse(await self.service.maybe_run_batch())
        self.assertTrue(await self.service.maybe_run_batch(force=True))

        # 当天 21:00 后自动跑一次，并记住当天已完成
        day1_msg_ts = datetime(2026, 11, 18, 20, 30).timestamp()
        await self.service.enqueue_event(await self.message('d1', ts=day1_msg_ts))
        with patch.object(self.service.time, 'time', return_value=datetime(2026, 11, 18, 21, 0).timestamp()):
            self.assertTrue(await self.service.maybe_run_batch())
        # 当天 21:00 跑完后新来的消息，当天不再重复跑，次日白天也不提前跑，次日 21:00 才一起跑
        late_ts = datetime(2026, 11, 18, 22, 0).timestamp()
        await self.service.enqueue_event(await self.message('late', ts=late_ts))
        with patch.object(self.service.time, 'time', return_value=datetime(2026, 11, 18, 23, 0).timestamp()):
            self.assertFalse(await self.service.maybe_run_batch())
        with patch.object(self.service.time, 'time', return_value=datetime(2026, 11, 19, 9, 0).timestamp()):
            self.assertFalse(await self.service.maybe_run_batch())
        with patch.object(self.service.time, 'time', return_value=datetime(2026, 11, 19, 21, 0).timestamp()):
            self.assertTrue(await self.service.maybe_run_batch())

    async def test_mixed_private_and_chatroom_messages_both_reach_model(self):
        t0 = datetime(2026, 11, 18, 10, 0).timestamp()
        await self.service.enqueue_event(await self.message('p1', text='上午去打网球了', scope='private', ts=t0))
        await self.service.enqueue_event(await self.message('c1', text='晚上煮了番茄汤', scope='chatroom', ts=t0 + 60))
        captured = {}

        async def capture(prompt):
            captured['prompt'] = prompt
            return {'days': []}

        with patch.object(self.service, '_call_model', capture):
            self.assertTrue(await self.service.maybe_run_batch(force=True))
        self.assertIn('上午去打网球了', captured['prompt'])
        self.assertIn('晚上煮了番茄汤', captured['prompt'])
        self.assertIn('未说地点的记 diet_note', captured['prompt'])
        self.assertIn('不等于实际装修', captured['prompt'])

    async def test_snapshot_reports_path_and_pending_count(self):
        await self.service.enqueue_event(await self.message('a'))
        data = await self.service.snapshot()
        self.assertTrue(data['enabled'])
        self.assertEqual(data['pending'], 1)
        self.assertIn('DiaryInbox', data['path'])
        self.assertEqual(data['daily_time'], '21:00')

    async def test_zero_timestamp_context_does_not_break_the_batch(self):
        # 导入的旧消息没有时间戳（created_at=0），取上下文时不能把整批带崩
        await self.service.enqueue_event(await self.message('a', text='今天心情不错'))
        async with self.connect() as db:
            await db.execute("INSERT INTO messages VALUES (?,?,?,?,?)",
                             ('legacy_1', 'room', 'user', '很久以前说过的一句话', 0))
            await db.commit()
        self.set_model({'days': [{'date': datetime.now().date().isoformat(),
                                  'blocks': [{'kind': '自由记录', 'text': '今天心情不错'}],
                                  'sources': ['U1']}]})
        ran = await self.service.maybe_run_batch(force=True)
        self.assertTrue(ran)
        self.assertTrue(self.diary_path(datetime.now().date().isoformat()).exists())

    async def test_message_without_timestamp_falls_back_to_job_time(self):
        # 消息行缺时间戳时退回任务记录的时间，批处理照常跑完
        await self.service.enqueue_event(await self.message('a', text='今天去公园了'))
        async with self.connect() as db:
            await db.execute("UPDATE messages SET created_at=0 WHERE id='a'")
            await db.commit()
        self.set_model({'days': [{'date': datetime.now().date().isoformat(),
                                  'blocks': [{'kind': '自由记录', 'text': '今天去公园了'}],
                                  'sources': ['U1']}]})
        ran = await self.service.maybe_run_batch(force=True)
        self.assertTrue(ran)
        self.assertTrue(self.diary_path(datetime.now().date().isoformat()).exists())

    async def test_load_failure_is_recorded_instead_of_crashing_the_worker(self):
        await self.service.enqueue_event(await self.message('a'))
        boom = AsyncMock(side_effect=OSError(22, 'Invalid argument'))
        with patch.object(self.service, '_load_messages', boom):
            ran = await self.service.maybe_run_batch(force=True)
        self.assertTrue(ran)
        async with self.connect() as db:
            row = await (await db.execute(
                'SELECT status,attempts,error FROM life_diary_jobs')).fetchone()
        self.assertEqual(row[0], 'pending')
        self.assertEqual(row[1], 1)
        self.assertIn('Invalid argument', row[2])
        # 连续失败到第三次就判失败，不再无限重试
        for _ in range(2):
            async with self.connect() as db:
                await db.execute('UPDATE life_diary_jobs SET next_attempt_at=0')
                await db.commit()
            with patch.object(self.service, '_load_messages', boom):
                await self.service.maybe_run_batch(force=True)
        async with self.connect() as db:
            row = await (await db.execute(
                'SELECT status,attempts FROM life_diary_jobs')).fetchone()
        self.assertEqual(row[0], 'failed')
        self.assertEqual(row[1], 3)



    async def test_interrupted_batch_reuses_plan_and_preserves_manual_values(self):
        from routes.life_diary import edit, Edit
        import daybook
        day = datetime.now().date()
        await edit(day, Edit(revision=daybook.revision(''), changes={'exercise_type': ['瑜伽']}))
        await self.service.enqueue_event(await self.message())
        self.set_model({'days': [dict(date=str(day), fields={'exercise_type': ['网球']},
                                     blocks=[dict(kind='完成', text='练球')], sources=['U1'])]})
        with patch.object(self.service, '_record_fragments', side_effect=OSError('中断')):
            await self.service.run_batch()
        async with self.connect() as db:
            await db.execute('UPDATE life_diary_jobs SET next_attempt_at=0')
            await db.commit()
        await self.service.run_batch()
        self.assertEqual(self.model_mock.await_count, 1)
        text = self.diary_path(str(day)).read_text('utf8')
        self.assertEqual(daybook.parse(text, str(day))['fields']['exercise_type'], ['瑜伽', '网球'])
        self.assertEqual(text.count('练球'), 1)

    async def test_daily_recovery_is_independent_and_bounded(self):
        from codex_app_server import CodexAppServerError
        now = datetime.now().replace(hour=21, minute=1, second=0)
        await self.service.enqueue_event(await self.message('old'))
        self.model_mock.side_effect = CodexAppServerError("You've hit your usage limit.")
        with patch.object(self.service.time, 'time', return_value=now.timestamp()):
            self.assertTrue(await self.service.maybe_run_batch())
            self.assertFalse(await self.service.maybe_run_batch(force=True))
        async with self.connect() as db:
            status, attempts, due = await (await db.execute(
                'SELECT status,attempts,next_attempt_at FROM life_diary_jobs')).fetchone()
        self.assertEqual((status, attempts), ('failed', 1))
        self.assertEqual(datetime.fromtimestamp(due).date(), now.date() + timedelta(days=1))
        await self.service.enqueue_event(await self.message('new', text='今天看花'))
        self.model_mock.side_effect = None
        for i in range(1, 6):
            with patch.object(self.service.time, 'time', return_value=(now+timedelta(days=i)).timestamp()):
                if i == 1:
                    self.assertTrue(await self.service.maybe_run_batch())
                    self.assertIn('今天看花', self.model_mock.call_args.args[0])
                self.model_mock.side_effect = OSError('暂时不可用')
                self.assertTrue(await self.service.maybe_run_batch())
                self.assertFalse(await self.service.maybe_run_batch(force=True))
        with patch.object(self.service.time, 'time', return_value=(now+timedelta(days=8)).timestamp()):
            self.assertFalse(await self.service.maybe_run_batch())
        async with self.connect() as db:
            rows = await (await db.execute('SELECT message_id,status,attempts FROM life_diary_jobs ORDER BY message_id')).fetchall()
        self.assertEqual(rows, [('new', 'done', 1), ('old', 'failed', 6)])

    async def test_mixed_recovery_skips_deleted_and_covered_sources(self):
        day = datetime.now().date().isoformat()
        for k in ('deleted','covered','old','young'):
            await self.service.enqueue_event(await self.message(k, text='原文'+k))
        async with self.connect() as db:
            await db.execute("DELETE FROM messages WHERE id='deleted'")
            await db.execute("UPDATE life_diary_jobs SET status='failed',attempts=3")
            await db.execute("UPDATE life_diary_jobs SET attempts=2 WHERE message_id='young'")
            await db.commit()
        path = self.diary_path(day)
        path.parent.mkdir(parents=True)
        path.write_text(new_document(day, {}, [{'kind':'自由记录','text':'原有内容'}]), 'utf8')
        await self.service._record_fragments(day,path,[dict(field_key='block:自由记录',value='原有内容',
            source_ids='["private:covered"]',source_ts=time.time())],False)
        await self.service._set_state('last_daily_run', day)
        self.set_model({'days':[dict(date=day, sources=['U1','U2'],blocks=[
            dict(kind='自由记录',text='原有内容'),dict(kind='自由记录',text='补录')])]})
        with patch.object(self.service,'_daily_moment',return_value=(0,0)):
            self.assertTrue(await self.service.maybe_run_batch())
            self.assertFalse(await self.service.maybe_run_batch())
        prompt = self.model_mock.call_args.args[0].split('【本次消息】')[-1]
        self.assertNotIn('原文deleted',prompt)
        self.assertNotIn('原文covered',prompt)
        self.assertIn('原文old',prompt)
        self.assertIn('原文young',prompt)
        async with self.connect() as db:
            rows = await (await db.execute('SELECT message_id,status,attempts FROM life_diary_jobs ORDER BY message_id')).fetchall()
        self.assertEqual(rows,[('covered','done',3),('deleted','skipped',3),('old','done',4),('young','done',3)])
        self.assertEqual(path.read_text('utf8').count('原有内容'),1)
        self.assertEqual(path.read_text('utf8').count('补录'),1)
        self.assertEqual(self.model_mock.await_count,1)

    async def test_retry_does_not_reinsert_manually_corrected_day(self):
        today = datetime.now().date()
        yesterday = today - timedelta(days=1)
        await self.service.enqueue_event(await self.message())
        self.set_model({'days':[dict(date=str(d), sources=['U1'], blocks=[dict(kind='完成',text='原始记录')])
                                for d in (yesterday, today)]})
        write = self.service._write_diary

        async def interrupt(day, *args):
            if day['date'] == str(today):
                raise OSError('第二日暂时不可写')
            return await write(day, *args)

        with patch.object(self.service, '_write_diary', interrupt):
            await self.service.run_batch()
        first = self.diary_path(str(yesterday))
        corrected = first.read_text('utf8').replace('原始记录', '人工修正')
        first.write_text(corrected, 'utf8')
        async with self.connect() as db:
            await db.execute("UPDATE life_diary_jobs SET next_attempt_at=0,status='failed',attempts=3")
            await db.commit()
        await self.service.run_batch()
        self.assertEqual(self.model_mock.await_count, 1)
        self.assertEqual(first.read_text('utf8'), corrected)
        self.assertIn('原始记录', self.diary_path(str(today)).read_text('utf8'))

    async def test_manual_conflict_and_readonly(self):
        from routes.life_diary import edit, Edit, HTTPException
        import daybook
        day = datetime.now().date()
        stale = Edit(revision=daybook.revision(''), changes={'自由记录': ['新的一页']})
        await edit(day, stale)
        with self.assertRaises(HTTPException) as error:
            await edit(day, stale)
        self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(HTTPException) as error:
            await edit(day, Edit(revision='', changes={'facts': ['禁止修改']}))
        self.assertEqual(error.exception.status_code, 422)

    async def test_period_corrected_across_new_year(self):
        import steward
        import daybook
        with patch.object(steward, 'actor', return_value='helper'):
            def job(day, previous=''):
                return dict(message_id=day, source_id=day, content='今天月经开始了',
                            result={'previous': previous}, source_ts=datetime.fromisoformat(day).timestamp())
            start = job('2025-12-31')
            await steward.write_fact(start, start['content'])
            end = {**job('2026-01-03'), 'content': '今天月经结束了'}
            await steward.write_fact(end, end['content'])
            def read():
                return daybook.read_range('2026-01-01', '2026-01-04', self.root, steward.transaction_root())
            self.assertEqual(read()['2026-01-02']['period'], 'steward')
            end.update(content='经期1月1日结束', result={'previous': end['content']})
            self.assertEqual(await steward.write_fact(end, end['content']), 'written')
            self.assertNotIn('2026-01-02', read())
            self.assertEqual(read()['2026-01-03']['facts'], ['经期1月1日结束'])
            path = steward.transaction_root()/'2026-01'/'2026-01-03.md'
            saved = path.read_bytes()
            end['result']['previous'] = end['content']
            path.write_bytes(saved + saved)
            self.assertEqual(await steward.write_fact(end, ''), 'manual')
            self.assertEqual(path.read_bytes(), saved + saved)
            path.write_bytes(saved)
            self.assertEqual(await steward.write_fact(end, ''), 'none')
            self.assertNotIn('2026-01-01', read())
            self.assertFalse(self.root.exists())
            self.assertFalse(daybook.period_mark('好像月经开始了', '2026-01-01'))

    def test_adjacent_sections_and_unquoted_text_survive(self):
        import daybook
        day = '2024-02-29'
        old = '> [!note] 🔄 自由记录\n> 旧事\n> [!example] 🎁 小开心\n> 晴天\n手写正文\n'
        new = daybook.update(old, day, {'自由记录':['新事'], 'today_keywords':['a,b', '春']})
        self.assertIn('手写正文', new)
        self.assertEqual(daybook.parse(new, day)['fields']['小开心'], ['晴天'])
        self.assertIn('start:2024-02-28', daybook.period_mark('昨天来月经了', day))

    def test_migrate_both_trees_and_restore(self):
        from scripts.migrate_daybook import stage, inventory
        import shutil
        import daybook
        path = self.diary_path('2024-02-29')
        path.parent.mkdir(parents=True)
        path.write_text('---\ndate: 2024-02-29\nmood: 5\nperiod_phase: 经期\nexercise_type: [网球, 瑜伽]\n'
                        'eat_out_note: [汤面]\n---\n\n> [!info] 🍽 外出就餐\n>\n> 汤面\n\n![[留存.png]]\n','utf8')
        path.write_bytes(b'\xef\xbb\xbf' + path.read_text('utf8').replace('mood: 5',
                         'mood: 5\nweight: 58\nsleep_start: 22:00\nunknown: 保留').replace('\n', '\r\n').encode())
        other = self.root.with_name(self.root.name+'-事务')
        other.mkdir()
        (other/'保留.md').write_text('原文','utf8')
        out = self.root.parent/'stage'
        self.assertEqual(stage(self.root, out), 1)
        copy = (out/'candidate'/path.relative_to(self.root.parent)).read_text('utf8')
        self.assertIn('![[留存.png]]', copy)
        self.assertIn('mood: 5', copy)
        for src in (self.root, other):
            self.assertEqual(inventory(src), inventory(out/'candidate'/src.name))
        record = daybook.parse(copy, path.stem)
        self.assertEqual(record['period'], 'legacy')
        self.assertTrue({'mood','weight','sleep_start','unknown'}.isdisjoint(record['fields']))
        edited = daybook.update(copy, path.stem, {'小开心':['花开了']})
        for line in ['mood: 5','weight: 58','sleep_start: 22:00','unknown: 保留']:
            self.assertIn(line, edited)
        self.assertEqual(record['fields']['外出就餐'], ['汤面'])
        restored = self.root.parent/'restored'
        shutil.copytree(out/'original', restored)
        for src in (self.root, other):
            self.assertEqual(inventory(src), inventory(restored/src.name))
        path.write_text('---\nmood: 5\n---\n', 'utf8')
        with self.assertRaisesRegex(ValueError, '缺少日期'):
            stage(self.root, self.root.parent/'missing')
        path.write_text('---\n损坏', 'utf8')
        with self.assertRaises(ValueError):
            stage(self.root, self.root.parent/'broken')
        self.assertFalse((self.root.parent/'broken/verified.json').exists())


if __name__ == '__main__':
    unittest.main()
