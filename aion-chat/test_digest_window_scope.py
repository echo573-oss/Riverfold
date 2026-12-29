"""Read real digest queries against isolated data, stopping before AI generation."""
import tempfile
import unittest
import scene_migration
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite


class MessagesCaptured(BaseException):
    pass


class DigestWindowScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "chat.db"
        async with self.connect() as db:
            await db.executescript("""
                CREATE TABLE messages (id TEXT, conv_id TEXT, role TEXT, content TEXT,
                                       attachments TEXT, created_at REAL);
                CREATE TABLE chatroom_rooms (id TEXT, type TEXT, updated_at REAL);
                CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT,
                                                content TEXT, created_at REAL);
                CREATE TABLE chatroom_digest_anchors (room_id TEXT, anchor_ts REAL);
                INSERT INTO chatroom_digest_anchors VALUES ('connor_unified', 20);
                INSERT INTO messages VALUES
                    ('p-old', 'old', 'user', 'old window new message', NULL, 11),
                    ('p-new', 'new', 'assistant', 'new window', NULL, 30),
                    ('p-boundary', 'old', 'user', 'already summarized', NULL, 10);
            """)
            await db.commit()
            # 与启动时相同：旧结构聊天室先迁移到成员表，再按成员判定读写。
            await scene_migration.migrate(db)
            for room, kind, updated in (
                ('g-old', 'group', 1), ('g-new', 'group', 100),
                ('c-old', 'connor_1v1', 1), ('c-new', 'connor_1v1', 100),
                ('excluded', 'other', 200),
            ):
                await db.execute("INSERT INTO chatroom_rooms(id, type, updated_at) VALUES (?,?,?)", (room, kind, updated))
                for ts, sender in ((10, 'user'), (15, 'user'), (20, 'user'), (25, 'connor'), (26, 'system')):
                    await db.execute("INSERT INTO chatroom_messages(id, room_id, sender, content, created_at) VALUES (?,?,?,?,?)",
                                     (f'{room}-{ts}', room, sender, 'message', ts))
            await db.commit()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def connect(self):
        return aiosqlite.connect(self.db_path)

    async def collect(self, filename, function_name):
        import chatroom
        import memory

        module = memory if filename == 'memory.py' else chatroom
        fn = getattr(module, function_name)
        captured = {}

        async def capture(db, target, messages):
            captured.update(target=target, messages=messages)
            raise MessagesCaptured()

        anchor_patch = (
            patch.object(memory, 'load_digest_anchor', return_value=10)
            if module is memory else patch.object(chatroom, 'simple_connor_cli_call', new_callable=AsyncMock)
        )
        with patch.object(module, 'get_db', self.connect), anchor_patch, patch(
            'homecoming.summary_coverage.filter_uncovered', side_effect=capture
        ), patch('ai_providers.simple_ai_call', new_callable=AsyncMock) as model:
            with self.assertRaises(MessagesCaptured):
                await fn()
            model.assert_not_awaited()
        return captured

    async def test_main_includes_all_private_and_group_windows_after_its_anchor(self):
        result = await self.collect('memory.py', '_do_digest')
        self.assertEqual(result['target'], 'main')
        messages = result['messages']
        self.assertEqual({m['_source_id'] for m in messages}, {
            'private:p-old', 'private:p-new',
            *(f'chatroom:{room}-{ts}' for room in ('g-old', 'g-new') for ts in (15, 20, 25)),
        })
        self.assertEqual([m['created_at'] for m in messages], sorted(m['created_at'] for m in messages))

    async def test_second_uses_its_own_anchor_across_all_private_and_group_windows(self):
        result = await self.collect('chatroom.py', 'digest_chatroom')
        self.assertEqual(result['target'], 'second')
        self.assertEqual({m['_source_id'] for m in result['messages']}, {
            f'chatroom:{room}-25' for room in ('g-old', 'g-new', 'c-old', 'c-new')
        })
        self.assertEqual({m['_source'] for m in result['messages']}, {'private', 'group'})

    async def capture_full_text_prompt(self, target, complete=False):
        import chatroom
        import memory

        # The meaningful details occur well beyond the old 300-character cutoff.
        user_text = '长消息背景。' * 100 + '\n最后一条告别视频达到37万播放。'
        assistant_text = '长回复背景。' * 100 + '\n这是创作阶段结束的重要告别。'
        async with self.connect() as db:
            await db.executemany('INSERT INTO messages VALUES (?,?,?,?,?,?)', [
                ('long-user', 'new', 'user', user_text, None, 40),
                ('long-ai', 'new', 'assistant', assistant_text, None, 41),
            ])
            await db.executemany('INSERT INTO chatroom_messages(id, room_id, sender, content, created_at) VALUES (?,?,?,?,?)', [
                ('long-c-user', 'c-new', 'user', user_text, 40),
                ('long-c-ai', 'c-new', 'connor', assistant_text, 41),
                ('long-g-user', 'g-new', 'user', user_text, 42),
                ('long-g-ai', 'g-new', 'aion', assistant_text, 43),
                *((f'fill-{i}', 'g-new', 'user', '短消息', 50 + i) for i in range(36)),
            ])
            await db.commit()

        captured = []

        async def capture(value, *args, **kwargs):
            captured.append(value[0]['content'] if isinstance(value, list) else value)
            if complete:
                return '{"memories":[],"profile_updates":[]}'
            # Stop at the external model boundary, before writing memories or anchors.
            raise MessagesCaptured()

        async def persist(context, result):
            self.assertEqual(context['prompt'], '\n伴侣画像维护测试材料')
            self.assertEqual(result['profile_updates'], [])
            raise MessagesCaptured()

        async def uncovered(db, scope, messages):
            return messages, set()

        module = memory if target == 'main' else chatroom
        with patch.object(module, 'get_db', self.connect), patch.object(
            module, 'load_worldbook', return_value={'user_name': 'Mira', 'ai_name': 'Sol'}
        ), patch('homecoming.summary_coverage.filter_uncovered', side_effect=uncovered), patch(
            'profile_digest.prepare', AsyncMock(return_value={'prompt': '\n伴侣画像维护测试材料'} if complete else None)
        ), patch('profile_digest.store_result', side_effect=persist):
            with self.assertRaises(MessagesCaptured):
                if target == 'main':
                    with patch.object(memory, 'load_digest_anchor', return_value=10), patch.object(
                        memory, '_get_active_model_and_conv', AsyncMock(return_value=('test', 'new'))
                    ), patch('ai_providers.simple_ai_call', side_effect=capture):
                        await memory._do_digest()
                else:
                    with patch.object(chatroom, 'get_chatroom_names', return_value=('Mira', 'Sol', 'Nova')), patch.object(
                        chatroom, '_read_connor_persona', return_value=''
                    ), patch.object(chatroom, 'simple_connor_cli_call', side_effect=capture):
                        await chatroom.digest_chatroom(model_key='test')
        return captured[0], user_text, assistant_text

    async def test_restored_digest_uses_only_bundle_progress_and_real_message_coverage(self):
        import backup_service
        import config
        import memory
        from memory_coverage import mark_covered, OWNER_MAIN
        from scripts import restore_backup

        async with self.connect() as db:
            await mark_covered(db, OWNER_MAIN, ["private:p-old", "chatroom:g-old-25"])
            await db.commit()
        root = Path(self.tmp.name)
        for legacy in (True, False):
            target = root / ("empty" if legacy else "overwrite")
            if not legacy:
                (root / "digest_anchor.json.bak").write_text('{"last_digest_ts":10}', encoding="utf-8")
                target.mkdir()
                (target / "digest_anchor.json").write_text('{"last_digest_ts":9999999999}', encoding="utf-8")
            with patch.object(backup_service, "DATA_DIR", root):
                result = backup_service.create_snapshot(source_db=self.db_path, backup_dir=root / "bundles")
            self.assertTrue(result.ok, result.error)
            self.assertEqual(restore_backup.restore(result.path, target), 0)
            with (
                patch.multiple(config, DIGEST_ANCHOR_PATH=target / "digest_anchor.json",
                               DIGEST_ANCHOR_BACKUP_PATH=target / "digest_anchor.json.bak"),
                patch.object(memory, "get_db", lambda: aiosqlite.connect(target / "chat.db")),
                patch.object(memory, "_get_active_model_and_conv", AsyncMock(return_value=("test", "new"))),
                patch("profile_digest.prepare", AsyncMock(return_value=None)),
                patch("recent_thoughts.prepare_thought_review", AsyncMock(return_value=None)),
                patch("ai_providers.simple_ai_call", side_effect=MessagesCaptured) as model,
            ):
                self.assertEqual(config.load_digest_anchor(), 0 if legacy else 10)
                with self.assertRaises(MessagesCaptured):
                    await memory._do_digest()
                prompt = model.await_args.args[0][0]["content"]
                self.assertIn("[id=private:p-new]", prompt)
                self.assertIn("[id=chatroom:g-new-25]", prompt)
                self.assertNotIn("[id=private:p-old]", prompt)
                self.assertNotIn("[id=chatroom:g-old-25]", prompt)
                self.assertEqual("[id=private:p-boundary]" in prompt, legacy)

    async def test_main_sends_complete_long_user_and_assistant_messages(self):
        prompt, user_text, assistant_text = await self.capture_full_text_prompt('main')
        self.assertEqual(prompt.count(user_text), 2)  # Private and group messages.
        self.assertEqual(prompt.count(assistant_text), 2)

    async def test_second_sends_complete_long_user_and_assistant_messages(self):
        prompt, user_text, assistant_text = await self.capture_full_text_prompt('second')
        self.assertEqual(prompt.count(user_text), 2)  # Companion private and group messages.
        self.assertEqual(prompt.count(assistant_text), 2)

    async def test_both_digest_paths_pass_profile_material_and_persist_returned_updates(self):
        for target in ('main', 'second'):
            with self.subTest(target=target):
                prompt, _, _ = await self.capture_full_text_prompt(target, complete=True)
                self.assertIn('伴侣画像维护测试材料', prompt)


if __name__ == '__main__':
    unittest.main()
