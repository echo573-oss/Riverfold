import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from PIL import Image

import antigravity_cli as agy
import antigravity_image_hook


def make_image(path):
    Image.new('RGB', (64, 48), (200, 40, 60)).save(path)
    return path.read_bytes()


class AntigravityProfileTests(unittest.TestCase):
    def test_image_hook_reads_utf8_events_even_with_windows_gbk_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            image = str(Path(directory) / '图片.png')
            manifest = Path(directory) / 'allowed.json'
            manifest.write_text(json.dumps([image], ensure_ascii=False), encoding='utf-8')
            for path, expected in ((image, 'allow'), (str(Path(directory) / 'other.png'), 'deny')):
                event = {'toolCall': {'name': 'view_file', 'args': {'AbsolutePath': path}},
                         'lastUserInput': '请查看这张图片🌙'}
                result = subprocess.run(
                    [sys.executable, str(Path(antigravity_image_hook.__file__)), str(manifest)],
                    input=json.dumps(event, ensure_ascii=False).encode('utf-8'),
                    capture_output=True, timeout=10,
                    env={**os.environ, 'PYTHONIOENCODING': 'gbk', 'PYTHONUTF8': '0'},
                )
                with self.subTest(expected=expected):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)['decision'], expected)

    def test_staging_recovers_cmyk_jpeg_as_readable_rgb_png(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'upload.jpg'
            Image.new('CMYK', (64, 48), (0, 200, 180, 0)).save(source)
            source.write_bytes(source.read_bytes()[:-2])
            staged = agy._stage_image(source, Path(directory) / 'image.jpg')
            with Image.open(staged) as image:
                image.load()
                self.assertEqual(image.mode, 'RGB')

    def test_staging_repairs_truncated_jpeg_without_changing_original(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'upload.jpg'
            original = make_image(source)[:-2]  # Missing JPEG EOI marker.
            source.write_bytes(original)
            with Image.open(source) as damaged:
                with self.assertRaises(OSError):
                    damaged.load()
            staged = agy._stage_image(source, Path(directory) / 'image-1.jpg')
            with Image.open(staged) as repaired:
                repaired.load()
                self.assertEqual(repaired.format, 'PNG')
                self.assertEqual(repaired.size, (64, 48))
                self.assertGreater(repaired.getpixel((6, 4))[0], 190)
            self.assertEqual(staged.suffix, '.png')
            self.assertEqual(source.read_bytes(), original)

    def test_staging_preserves_valid_images_and_rejects_unrecoverable_data(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'upload.jpg'
            original = make_image(source)
            target = Path(directory) / 'image-1.jpg'
            self.assertEqual(agy._stage_image(source, target).read_bytes(), original)
            source.write_bytes(b'not an image')
            with self.assertRaisesRegex(agy.AntigravityError, '图片'):
                agy._stage_image(source, Path(directory) / 'image-2.jpg')

    def test_image_hook_only_grants_the_current_image_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            image = str(Path(directory) / 'image.png')
            call = {'toolCall': {'name': 'view_file', 'args': {'AbsolutePath': image}}}
            result = antigravity_image_hook.image_permission_decision(call, [image])
            self.assertEqual(result['decision'], 'allow')
            self.assertTrue(result['allowTool'])
            self.assertEqual(antigravity_image_hook.image_permission_decision(call, [])['decision'], 'deny')
            call_read = {'toolCall': {'name': 'read_file', 'args': {'Path': image}}}
            result_read = antigravity_image_hook.image_permission_decision(call_read, [image])
            self.assertEqual(result_read['decision'], 'allow')
            self.assertTrue(result_read['allowTool'])
            self.assertEqual(antigravity_image_hook.image_permission_decision(call_read, [])['decision'], 'deny')
            call['toolCall']['name'] = 'run_command'
            self.assertEqual(antigravity_image_hook.image_permission_decision(call, [image])['decision'], 'deny')

    def test_chat_requires_explicit_denials_before_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / 'settings.json'
            for value in (None, {}, {'toolPermission': 'strict'}):
                if value is not None:
                    settings.write_text(json.dumps(value), encoding='utf-8')
                with self.assertRaises(agy.AntigravityError):
                    agy.require_chat_permissions(settings)
            settings.write_text(json.dumps({
                'toolPermission': 'strict',
                'permissions': {'deny': ['write_file(*)', 'command(*)', 'unsandboxed(*)',
                                        'mcp(*)', 'execute_url(*)']},
            }), encoding='utf-8')
            agy.require_chat_permissions(settings)
            value = json.loads(settings.read_text(encoding='utf-8'))
            value['toolPermission'] = 'request-review'
            settings.write_text(json.dumps(value), encoding='utf-8')
            agy.require_chat_permissions(settings)
            value.pop('toolPermission')
            settings.write_text(json.dumps(value), encoding='utf-8')
            agy.require_chat_permissions(settings)
            value['toolPermission'] = 'always-proceed'
            settings.write_text(json.dumps(value), encoding='utf-8')
            with self.assertRaises(agy.AntigravityError):
                agy.require_chat_permissions(settings)
            settings.write_text('{bad json', encoding='utf-8')
            with self.assertRaises(agy.AntigravityError):
                agy.require_chat_permissions(settings)

    def test_companion_profile_excludes_tools_and_inherited_coding_context(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = agy.prepare_chat_workspace(Path(directory))
            text = (workspace / '.agents/agents/home-companion.md').read_text(encoding='utf-8')
        for option in ('excludeDefaultComponents: true', 'inheritCustomizations: false',
                       'tools: []', 'inheritMcp: false', 'commandExecutionPolicy: off'):
            self.assertIn(option, text)
        self.assertLess(len(text), 1600)
        for identity in ('Ithil', 'Connor'):
            self.assertNotIn(identity, text)

    def test_command_pins_model_and_uses_official_stdin_stream_without_permission_bypass(self):
        command = agy.build_chat_command('agy.exe', 'gemini-3.1-pro-high', '90s')
        self.assertEqual(command[command.index('--model') + 1], 'gemini-3.1-pro-high')
        self.assertEqual(command[command.index('--agent') + 1], 'home-companion')
        self.assertEqual(command[command.index('--input-format') + 1], 'stream-json')
        self.assertEqual(command[command.index('--output-format') + 1], 'stream-json')
        self.assertNotIn('--dangerously-skip-permissions', command)
        self.assertNotIn('--continue', command)

    def test_command_passes_optional_effort_flag(self):
        cmd = agy.build_chat_command('agy.exe', 'gemini-3.1-pro', '90s', effort='medium')
        self.assertIn('--effort', cmd)
        self.assertEqual(cmd[cmd.index('--effort') + 1], 'medium')

        cmd_suffix = agy.build_chat_command('agy.exe', 'gemini-3.1-pro-high', '90s', effort='medium')
        self.assertNotIn('--effort', cmd_suffix)

        cmd_none = agy.build_chat_command('agy.exe', 'gemini-3.1-pro', '90s', effort=None)
        self.assertNotIn('--effort', cmd_none)

    def test_catalog_uses_cli_model_slugs_and_skips_unavailable_models(self):
        catalog = agy.parse_model_catalog(json.dumps({'models': [
            {'slug': 'gemini-3.1-pro-high', 'name': 'Gemini 3.1 Pro (High)'},
            {'slug': 'claude-opus', 'name': 'Claude Opus', 'available': False},
        ]}))
        self.assertEqual(catalog, [{'model': 'gemini-3.1-pro-high', 'name': 'Gemini 3.1 Pro (High)'}])

    def test_official_text_catalog_keeps_distinct_effort_variants(self):
        self.assertEqual(agy.parse_model_catalog(
            'gemini-3.1-pro-high     Gemini 3.1 Pro (High)\n'
            'gemini-3.1-pro-low      Gemini 3.1 Pro (Low)\n'
        ), [
            {'model': 'gemini-3.1-pro-high', 'name': 'Gemini 3.1 Pro (High)'},
            {'model': 'gemini-3.1-pro-low', 'name': 'Gemini 3.1 Pro (Low)'},
        ])


class FakeProcess:
    def __init__(self, events):
        self.stdin = unittest.mock.Mock()
        self.stdin.drain = AsyncMock()
        self.stdin.wait_closed = AsyncMock()
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(''.join(json.dumps(event) + '\n' for event in events).encode())
        self.stdout.feed_eof()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.returncode = 0
        self.pid = None
        self.wait = AsyncMock(return_value=0)


class AntigravityStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.permission_patch = patch.object(agy, 'require_chat_permissions', create=True)
        self.permission_patch.start()
        self.addCleanup(self.permission_patch.stop)

    async def test_response_progress_without_text_is_forwarded(self):
        process = FakeProcess([
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
            {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': ''}},
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}},
        ])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
        ):
            events = [event async for event in agy.stream_chat('fake', 'hello', '', Path(directory))]
        self.assertEqual([e['kind'] for e in events], ['activity', 'activity', 'text', 'completed'])

    async def test_session_start_failure_is_retried_once(self):
        # AGY 新建会话时若本地 trajectory 库被另一个 opener 占用，会返回空
        # conversation id。这种失败发生在生成之前，重试一次即可恢复。
        failed = FakeProcess([
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
            {'event': 'result', 'result': {
                'status': 'ERROR',
                'error': 'error: failed to start conversation: backend returned an empty conversation id',
            }},
        ])
        succeeded = FakeProcess([
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '好了'}},
        ])
        calls = []

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return failed if len(calls) == 1 else succeeded

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', fake_exec
        ), patch.object(agy.asyncio, 'sleep', AsyncMock()):
            events = [event async for event in agy.stream_chat('fake', 'hello', '', Path(directory))]
        self.assertEqual(len(calls), 2)
        self.assertEqual([e['kind'] for e in events], ['activity', 'activity', 'text', 'completed'])

    async def test_non_transient_failure_is_not_retried(self):
        process = FakeProcess([
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
            {'event': 'result', 'result': {'status': 'ERROR', 'error': 'quota exceeded'}},
        ])
        calls = []

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return process

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', fake_exec
        ), patch.object(agy.asyncio, 'sleep', AsyncMock()):
            with self.assertRaises(agy.AntigravityError):
                [event async for event in agy.stream_chat('fake', 'hello', '', Path(directory))]
        self.assertEqual(len(calls), 1)

    async def test_repeated_session_start_failure_gives_up_after_retries(self):
        process = FakeProcess([
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
            {'event': 'result', 'result': {
                'status': 'ERROR',
                'error': 'error: failed to start conversation: backend returned an empty conversation id',
            }},
        ])
        calls = []

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return process

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', fake_exec
        ), patch.object(agy.asyncio, 'sleep', AsyncMock()):
            with self.assertRaises(agy.AntigravityError):
                [event async for event in agy.stream_chat('fake', 'hello', '', Path(directory))]
        self.assertEqual(len(calls), 2)

    async def test_chat_waits_for_agy_retry_in_both_stream_modes_only(self):
        import ai_providers
        from dataclasses import replace
        from routes import chat, chatroom
        import safe_live_stream
        from stream_safety import StreamActivity

        # Scale the 300s upstream silence + retry to milliseconds. A default
        # 30ms app idle deadline interrupts before the retry at 60ms.
        async def source():
            yield StreamActivity()
            await asyncio.sleep(.06)
            yield StreamActivity()
            await asyncio.sleep(.01)
            yield 'reply'

        async def consume(surface, mode, model_key):
            if surface == 'private':
                if mode == 'legacy':
                    result = await chat._consume_chat_stream(source(), asyncio.Queue(), model_key=model_key)
                    return result[0]
                result = await chat._consume_chat_realtime_stream(
                    source, asyncio.Queue(), model_key=model_key, transport_mode=mode)
                return result[0]
            if mode == 'legacy':
                return await chatroom._consume_chatroom_stream(
                    source(), asyncio.Queue(), chunk_type='aion_chunk', model_key=model_key)
            result = await chatroom._consume_chatroom_realtime_stream(
                source, asyncio.Queue(), chunk_type='aion_chunk', model_key=model_key, transport_mode=mode)
            return result.result

        policy = replace(chat.CHAT_STREAM_POLICY, idle_timeout=.03, total_timeout=.4)
        with patch.dict(ai_providers.MODELS, {
            'test-agy': {'provider': 'antigravity_cli', 'model': 'fake'},
            'test-relay': {'provider': 'custom_openai', 'model': 'fake'},
        }), patch.object(ai_providers, '_ANTIGRAVITY_CHAT_IDLE_TIMEOUT', .15, create=True), patch.object(
            chat, 'CHAT_STREAM_POLICY', policy
        ), patch.object(chatroom, 'CHAT_STREAM_POLICY', policy), patch.object(
            safe_live_stream, 'SAFE_LIVE_IDLE_TIMEOUT', .03
        ), patch.object(safe_live_stream, 'SAFE_LIVE_TOTAL_TIMEOUT', .4):
            for surface in ('private', 'group'):
                for mode in ('legacy', 'safe_live'):
                    with self.subTest(surface=surface, mode=mode):
                        result = await consume(surface, mode, 'test-agy')
                        self.assertIsNone(result.stop_reason)
                        self.assertEqual(result.committed_text, 'reply')
            # Other providers keep their existing idle limit.
            result = await consume('private', 'safe_live', 'test-relay')
            self.assertEqual(result.stop_reason, 'idle_timeout')
            # Longer AGY idle allowance never removes the overall budget.
            with patch.object(safe_live_stream, 'SAFE_LIVE_TOTAL_TIMEOUT', .02):
                result = await consume('private', 'safe_live', 'test-agy')
                self.assertIsNotNone(result.stop_reason)
                self.assertEqual(result.committed_text, '')

    async def test_cancel_during_silent_agy_wait_still_cleans_up(self):
        process = FakeProcess([])
        process.stdout = asyncio.StreamReader()
        process.stderr = asyncio.StreamReader()
        process.returncode = None
        started = asyncio.Event()
        async def spawn(*args, **kwargs):
            started.set()
            return process
        async def collect(directory):
            return [e async for e in agy.stream_chat('fake', 'hello', '', Path(directory))]
        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn
        ), patch('generation_control.terminate_process_tree', new_callable=AsyncMock) as cleanup:
            task = asyncio.create_task(collect(directory))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        cleanup.assert_awaited_once_with(process)

    async def test_success_finishes_without_waiting_for_pipe_eof_and_cleans_up(self):
        process = FakeProcess([])
        process.stdout = asyncio.StreamReader()
        for event in [
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done', 'usage': {'output_tokens': 4}}},
        ]:
            process.stdout.feed_data((json.dumps(event) + '\n').encode())
        process.stderr = asyncio.StreamReader()  # Neither pipe closes after result.
        process.returncode = None
        events = []
        async def collect(directory):
            async for event in agy.stream_chat('fake', 'hello', '', Path(directory)):
                events.append(event)
        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
        ), patch('generation_control.terminate_process_tree', new_callable=AsyncMock) as cleanup:
            try:
                await asyncio.wait_for(collect(directory), .3)
            except TimeoutError:
                self.fail('SUCCESS must finish without waiting for stdout/stderr EOF')
        self.assertEqual(events[-1]['kind'], 'completed')
        self.assertEqual(events[-1]['usage']['output_tokens'], 4)
        cleanup.assert_awaited_once_with(process)

    async def test_discovery_uses_supported_tab_separated_models_command(self):
        process = unittest.mock.Mock(returncode=0)
        process.communicate = AsyncMock(return_value=(
            b'Fetching available models...\ngemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n', b''))
        with patch.object(agy, 'find_binary', return_value='agy.exe'), patch.object(
            agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
        ) as spawn:
            rows = await agy.discover_models(force=True)
        self.assertEqual(rows, [{'model': 'gemini-3.8-flash-low', 'name': 'Gemini 3.8 Flash (Low)'}])
        self.assertEqual(spawn.call_args.args, ('agy.exe', 'models'))

    async def test_existing_provider_forwards_model_and_usage_to_home(self):
        import ai_providers
        from stream_safety import StreamActivity

        async def stream(*args, **kwargs):
            self.assertEqual(args[2], 'gemini-3.1-pro-high')
            self.assertIn('[User]\n你好', args[1])
            yield {'kind': 'text', 'text': '自然回复'}
            yield {'kind': 'completed', 'usage': {'input_tokens': 20, 'output_tokens': 4, 'cache_read_tokens': 10}}

        meta = {}
        with patch.object(ai_providers, '_find_antigravity_binary', return_value='agy.exe'), patch.object(
            agy, 'stream_chat', stream
        ):
            chunks = [chunk async for chunk in ai_providers.call_antigravity_cli(
                [{'role': 'user', 'content': '你好'}], 'gemini-3.1-pro-high', meta
            )]
        self.assertEqual([chunk for chunk in chunks if chunk and not chunk.startswith(ai_providers.CLI_STATUS_PREFIX)], ['自然回复'])
        self.assertEqual(meta['prompt_tokens'], 20)
        self.assertEqual(meta['completion_tokens'], 4)
        self.assertTrue(any(isinstance(chunk, StreamActivity) for chunk in chunks))

    async def test_model_selection_refreshes_runtime_catalog_and_stays_visible(self):
        import config
        from routes import settings

        before = dict(config.ANTIGRAVITY_MODELS) if hasattr(config, 'ANTIGRAVITY_MODELS') else {}
        try:
            with tempfile.TemporaryDirectory() as directory, patch.object(
                config, 'ANTIGRAVITY_MODELS_PATH', Path(directory) / 'models.json'
            ), patch.object(agy, 'discover_models', AsyncMock(return_value=[
                {'model': 'gemini-4-hydrogen-high', 'name': 'Gemini 4 Hydrogen (High)'},
                {'model': 'gemini-4-hydrogen-low', 'name': 'Gemini 4 Hydrogen (Low)'},
                {'model': 'gemini-3.8-flash-high', 'name': 'Gemini 3.8 Flash (High)'},
                {'model': 'claude-opus-5-5-medium', 'name': 'Claude Opus 5.5 (Medium)'},
                {'model': 'gemini-3.1-pro-high', 'name': 'Gemini 3.1 Pro (High)'}
            ])):
                rows = await settings.list_models()
                self.assertEqual(len(config._read_antigravity_models()), 3)
            self.assertEqual([row['key'] for row in rows if row['provider'] == 'antigravity_cli'], [])
            self.assertIn('AGY ACP · Claude Opus 5.5', {row['key'] for row in rows})
            self.assertEqual(list(config.ANTIGRAVITY_MODELS.keys()),
                             ['AGY · Gemini 4 Hydrogen', 'AGY · Gemini 3.8 Flash', 'AGY · Claude Opus 5.5'])
            key = 'AGY · Gemini 3.8 Flash'
            self.assertEqual(config.MODELS[key]['provider'], 'antigravity_cli')
            self.assertEqual(config.resolve_model_key(key), key)
            self.assertEqual(config.resolve_model_key('AGY · Claude Opus 5.5 (Medium)'), 'AGY · Claude Opus 5.5')
            config.refresh_custom_models()
            self.assertEqual(config.MODELS[key]['model'], 'gemini-3.8-flash')
            self.assertEqual(config.MODELS['AGY · Gemini 4 Hydrogen']['model'], 'gemini-4-hydrogen')
            self.assertFalse(config.is_model_deprecated(key))
            self.assertNotIn('AGY · Gemini 3.1 Pro', config.MODELS)
            self.assertTrue(config.MODELS[key]['vision'])
            self.assertTrue(all(value['vision'] for value in config.ANTIGRAVITY_MODELS.values()))
            self.assertTrue(config.MODELS[key]['audio'])
            self.assertFalse(config.MODELS['AGY · Claude Opus 5.5']['audio'])
            with tempfile.TemporaryDirectory() as directory, patch.object(
                config, 'ANTIGRAVITY_MODELS_PATH', Path(directory) / 'old-cache.json'
            ):
                config.ANTIGRAVITY_MODELS_PATH.write_text(json.dumps({
                    key: {**config.MODELS[key], 'audio': False},
                    'AGY · Claude Opus 5.5 (Medium)': {
                        'provider': 'antigravity_cli', 'model': 'claude-opus-5-5-medium', 'audio': True},
                }), encoding='utf-8')
                restored = config._read_antigravity_models()
                self.assertTrue(restored[key]['audio'])
                self.assertFalse(restored['AGY · Claude Opus 5.5']['audio'])
            self.assertTrue(config.is_model_deprecated('AGY-3.1pro'))
        finally:
            if hasattr(config, 'replace_antigravity_models'):
                config.replace_antigravity_models(before)

    async def test_neon_and_carbon_models_enabled_and_mapped_with_effort(self):
        import ai_providers
        import config
        from routes import settings

        self.assertIn('gemini-4-neon', config.ANTIGRAVITY_ENABLED_MODELS)
        self.assertIn('gemini-4-carbon', config.ANTIGRAVITY_ENABLED_MODELS)

        catalog = [
            {'model': 'gemini-4-neon-high', 'name': 'Gemini 4 Neon (High)'},
            {'model': 'gemini-4-neon-xhigh', 'name': 'Gemini 4 Neon (XHigh)'},
            {'model': 'gemini-4-neon-medium', 'name': 'Gemini 4 Neon (Medium)'},
            {'model': 'gemini-4-neon-low', 'name': 'Gemini 4 Neon (Low)'},
            {'model': 'gemini-4-carbon-medium', 'name': 'Gemini 4 Carbon (Medium)'},
            {'model': 'gemini-4-carbon-high', 'name': 'Gemini 4 Carbon (High)'},
            {'model': 'gemini-4-carbon-low', 'name': 'Gemini 4 Carbon (Low)'},
            {'model': 'gemini-pro-orchestrator-neon', 'name': 'Orchestrator (Neon)'},
            {'model': 'gemini-pro-orchestrator', 'name': 'Orchestrator (Carbon)'},
        ]

        before = dict(config.ANTIGRAVITY_MODELS)
        try:
            with tempfile.TemporaryDirectory() as directory, patch.object(
                config, 'ANTIGRAVITY_MODELS_PATH', Path(directory) / 'models.json'
            ), patch.object(agy, 'discover_models', AsyncMock(return_value=catalog)):
                rows = await settings.list_models(refresh=True)
            acp_keys = [row['key'] for row in rows if row['provider'] == 'antigravity_acp']
            self.assertEqual(acp_keys, ['AGY ACP · Gemini Neon', 'AGY ACP · Gemini Carbon'])
            self.assertEqual(list(config.ANTIGRAVITY_MODELS.keys()), ['AGY · Gemini 4 Neon', 'AGY · Gemini 4 Carbon'])
            self.assertEqual(config.MODELS['AGY · Gemini 4 Neon']['model'], 'gemini-4-neon')
            self.assertEqual(config.MODELS['AGY · Gemini 4 Carbon']['model'], 'gemini-4-carbon')
            self.assertTrue(config.MODELS['AGY · Gemini 4 Neon']['vision'])
            self.assertTrue(config.MODELS['AGY · Gemini 4 Neon']['audio'])
            self.assertTrue(config.MODELS['AGY · Gemini 4 Carbon']['vision'])
            self.assertTrue(config.MODELS['AGY · Gemini 4 Carbon']['audio'])
            self.assertEqual(
                ai_providers._resolve_antigravity_cli_target('gemini-4-neon', 'xhigh', catalog),
                ('gemini-4-neon-xhigh', None),
            )
            # 目录无 gemini-4-carbon-xhigh 时不再静默替换为 high，原样透传交由上游校验
            self.assertEqual(
                ai_providers._resolve_antigravity_cli_target('gemini-4-carbon', 'xhigh', catalog),
                ('gemini-4-carbon', 'xhigh'),
            )
        finally:
            config.replace_antigravity_models(before)

    async def test_stream_preserves_chinese_deltas_without_repeating_final_response(self):
        process = FakeProcess([
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME, 'tools': ['run_command', 'manage_task']}},
            {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': '你'}},
            {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': '好🌙'}},
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '你好🌙', 'usage': {'input_tokens': 12}}},
        ])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
        ) as spawn:
            events = [event async for event in agy.stream_chat('agy.exe', '你好', 'test-model', Path(directory))]
        deltas = [event['text'] for event in events if event['kind'] == 'text']
        # 正文会先在判定窗口里攒一攒，确认没有工具旁白再发出去，所以片段会合并
        self.assertEqual(''.join(deltas), '你好🌙')
        self.assertEqual(events[-1]['usage']['input_tokens'], 12)
        payload = json.loads(process.stdin.write.call_args.args[0])
        self.assertEqual(payload['message']['content'], '你好')
        self.assertEqual(spawn.call_args.kwargs['cwd'], str(Path(directory)))

    async def test_provider_keeps_image_association_and_forwards_local_files(self):
        import ai_providers

        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / 'photo.png'
            image.write_bytes(b'image data')

            async def stream(*args, **kwargs):
                self.assertEqual(kwargs['image_paths'], (str(image.resolve()),))
                self.assertIn('第一张\n（图片附件：图片1）', args[1])
                self.assertNotIn('@' + str(image), args[1])
                yield {'kind': 'text', 'text': '看到了'}

            with patch.object(ai_providers, 'UPLOADS_DIR', Path(directory)), patch.object(
                ai_providers, '_find_antigravity_binary', return_value='agy.exe'
            ), patch.object(agy, 'stream_chat', stream):
                chunks = [chunk async for chunk in ai_providers.call_antigravity_cli([
                    {'role': 'user', 'content': '第一张', 'attachments': '["/uploads/photo.png"]'},
                    {'role': 'user', 'content': '还是这张', 'attachments': ['/uploads/photo.png']},
                ], 'gemini-3.8-flash-high')]
        self.assertIn('看到了', chunks)

    async def test_image_turn_stages_files_allows_view_file_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            source = Path(directory) / '原图.png'
            original = make_image(source)

            async def spawn(*command, **kwargs):
                staged = next((workspace / 'images').rglob('*.png'))
                self.assertEqual(staged.read_bytes(), original)
                self.assertEqual(command[command.index('--agent') + 1], 'home-companion-vision')
                profile = workspace / '.agents/agents/home-companion-vision.md'
                self.assertIn('tools: [view_file]', profile.read_text(encoding='utf-8'))
                self.assertEqual(json.loads((workspace / '.agents/image-input.json').read_text(encoding='utf-8')), [str(staged)])
                process = FakeProcess([
                    {'event': 'init', 'init': {'agent': 'home-companion-vision'}},
                    {'event': 'step_update', 'step_update': {'step_type': 'tool', 'tool_name': 'view_file',
                        'tool_info': {'name': 'view_file', 'parameters': {'AbsolutePath': str(staged)}, 'output': 'image'}}},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '红色圆形'}},
                ])
                processes.append((process, staged))
                return process

            processes = []
            with patch.object(agy.asyncio, 'create_subprocess_exec', spawn):
                events = [event async for event in agy.stream_chat(
                    'agy.exe', '这张是什么？', 'test-model', workspace, image_paths=(str(source),))]
            process, staged = processes[0]
            payload = json.loads(process.stdin.write.call_args.args[0])
            self.assertIn('图片1：' + str(staged), payload['message']['content'])
            self.assertEqual(events[-2]['text'], '红色圆形')
            self.assertFalse(staged.exists())
            self.assertFalse((workspace / '.agents/image-input.json').exists())
            self.assertTrue(source.exists())

    async def test_image_turn_accepts_workspace_relative_read_file_path(self):
        # AGY 进程的工作目录是 AGY 工作区，它可能用相对路径回报读图动作；
        # 守卫必须按工作区解析，否则永远判成"未授权"并中止整轮。
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            source = Path(directory) / '原图.png'
            original = make_image(source)

            async def spawn(*command, **kwargs):
                staged = next((workspace / 'images').rglob('*.png'))
                relative = staged.relative_to(workspace).as_posix()
                process = FakeProcess([
                    {'event': 'init', 'init': {'agent': 'home-companion-vision'}},
                    {'event': 'step_update', 'step_update': {'step_type': 'tool', 'tool_name': 'read_file',
                        'tool_info': {'name': 'read_file', 'parameters': {'Path': relative}, 'output': 'image'}}},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '红色圆形'}},
                ])
                processes.append((process, staged))
                return process

            processes = []
            with patch.object(agy.asyncio, 'create_subprocess_exec', spawn):
                events = [event async for event in agy.stream_chat(
                    'agy.exe', '这张是什么？', 'test-model', workspace, image_paths=(str(source),))]
            self.assertEqual(events[-2]['text'], '红色圆形')

    async def test_image_turn_still_rejects_paths_outside_staged_attachments(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            source = Path(directory) / '原图.png'
            make_image(source)
            outside = Path(directory) / '别的文件.txt'
            outside.write_text('x', encoding='utf-8')

            async def spawn(*command, **kwargs):
                process = FakeProcess([
                    {'event': 'init', 'init': {'agent': 'home-companion-vision'}},
                    {'event': 'step_update', 'step_update': {'step_type': 'tool', 'tool_name': 'read_file',
                        'tool_info': {'name': 'read_file', 'parameters': {'Path': str(outside)}, 'output': 'x'}}},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '不该到这里'}},
                ])
                processes.append(process)
                return process

            processes = []
            with patch.object(agy.asyncio, 'create_subprocess_exec', spawn):
                with self.assertRaises(agy.AntigravityError) as caught:
                    [event async for event in agy.stream_chat(
                        'agy.exe', '这张是什么？', 'test-model', workspace, image_paths=(str(source),))]
            self.assertIn('未授权的原生工具调用', str(caught.exception))

    async def test_voice_files_reach_only_gemini_with_message_association(self):
        import ai_providers

        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / 'voice.wav'
            audio.write_bytes(b'RIFF-test-audio')
            for model, expected in [('gemini-3.8-flash-high', (str(audio.resolve()),)),
                                    ('claude-opus-5-5-medium', ())]:
                async def stream(*args, **kwargs):
                    self.assertEqual(kwargs.get('audio_paths', ()), expected)
                    self.assertNotIn('@' + str(audio).replace('\\', '/'), args[1])
                    self.assertIn('转写内容', args[1])
                    if expected:
                        self.assertIn('语音附件：音频1', args[1])
                        self.assertIn('再听一次\n（语音附件：音频1）', args[1])
                    yield {'kind': 'text', 'text': '收到'}

                with self.subTest(model=model), patch.object(ai_providers, 'UPLOADS_DIR', Path(directory)), patch.object(
                    ai_providers, '_find_antigravity_binary', return_value='agy.exe'
                ), patch.object(agy, 'stream_chat', stream):
                    chunks = [chunk async for chunk in ai_providers.call_antigravity_cli([
                        {'role': 'user', 'content': '转写内容', 'attachments': [
                            {'type': 'voice', 'url': '/uploads/voice.wav', 'transcript': '转写内容'}]},
                        {'role': 'user', 'content': '再听一次', 'attachments': '["/uploads/voice.wav"]'},
                    ], model)]
                    self.assertIn('收到', chunks)

    async def test_audio_and_image_share_exact_read_allowlist_and_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            source = Path(directory) / 'voice.wav'
            source.write_bytes(b'RIFF-test-audio')
            photo = Path(directory) / 'photo.png'
            make_image(photo)
            staged_paths = []

            async def spawn(*command, **kwargs):
                paths = json.loads((workspace / '.agents/image-input.json').read_text(encoding='utf-8'))
                self.assertEqual(len(paths), 2)
                staged_paths.extend(map(Path, paths))
                audio = next(path for path in staged_paths if path.suffix == '.wav')
                self.assertEqual(audio.read_bytes(), source.read_bytes())
                for path, expected in [(str(audio), 'allow'), (str(source), 'deny')]:
                    call = {'toolCall': {'name': 'view_file', 'args': {'AbsolutePath': path}}}
                    self.assertEqual(antigravity_image_hook.image_permission_decision(call, paths)['decision'], expected)
                return FakeProcess([
                    {'event': 'init', 'init': {'agent': agy.VISION_AGENT_NAME}},
                    {'event': 'step_update', 'step_update': {'step_type': 'tool', 'tool_name': 'view_file',
                        'tool_info': {'parameters': {'AbsolutePath': str(audio)}, 'output': 'audio'}}},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '听到了'}},
                ])

            with patch.object(agy.asyncio, 'create_subprocess_exec', spawn):
                events = [event async for event in agy.stream_chat(
                    'agy.exe', '听音看图', 'gemini-3.8-flash-high', workspace,
                    image_paths=(str(photo),), audio_paths=(str(source),))]
            self.assertEqual(events[-2]['text'], '听到了')
            self.assertTrue(all(not path.exists() for path in staged_paths))
            self.assertFalse((workspace / '.agents/image-input.json').exists())
            self.assertTrue(source.exists())

    async def test_browser_voice_survives_history_and_model_dispatch(self):
        import ai_providers
        from routes.chat import _process_voice_attachments_in_history
        from routes.chatroom import _process_voice_attachments

        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / 'voice.webm'
            audio.write_bytes(b'webm-audio')
            for processor in (_process_voice_attachments_in_history, _process_voice_attachments):
                for model, enabled in [('gemini-3.8-flash-high', True), ('claude-opus-5-5-medium', False)]:
                    history = [{'role': 'user', 'content': '', 'attachments': [
                        {'type': 'voice', 'url': '/uploads/voice.webm', 'transcript': '浏览器录音'}]}]
                    processor(history)

                    async def stream(*args, **kwargs):
                        self.assertEqual(kwargs['audio_paths'], (str(audio.resolve()),) if enabled else ())
                        self.assertIn('浏览器录音', args[1])
                        yield {'kind': 'text', 'text': '收到'}

                    with self.subTest(processor=processor.__name__, model=model), patch.dict(ai_providers.MODELS, {
                        'audio-test': {'provider': 'antigravity_cli', 'model': model, 'audio': enabled}
                    }), patch.object(ai_providers, 'UPLOADS_DIR', Path(directory)), patch.object(
                        ai_providers, '_find_antigravity_binary', return_value='agy.exe'
                    ), patch.object(agy, 'stream_chat', stream):
                        chunks = [chunk async for chunk in ai_providers.stream_ai(
                            history, 'audio-test', include_device_context=False)]
                        self.assertIn('收到', chunks)

    async def test_vision_model_moments_keep_images_for_native_reading(self):
        import config
        from routes import moments

        messages = [{'role': 'user', 'content': '看图', 'attachments': ['/uploads/photo.png']}]
        with patch.dict(config.MODELS, {'vision-test': {'provider': 'antigravity_cli', 'vision': True}}), patch.object(
            moments, '_sentinel_describe_images', AsyncMock(return_value=[])
        ) as sentinel, patch.object(moments, '_messages_have_images', return_value=True):
            self.assertEqual(await moments._prepare_moment_messages_for_model(messages, 'vision-test'), messages)
        sentinel.assert_not_awaited()

    async def test_image_launch_failure_cleans_manifest_and_staged_files(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            image = Path(directory) / 'source.png'
            make_image(image)
            for error in (OSError('launch failed'), asyncio.CancelledError()):
                with self.subTest(error=type(error).__name__), patch.object(
                    agy.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=error)
                ):
                    with self.assertRaises(type(error)):
                        _ = [event async for event in agy.stream_chat(
                            'agy.exe', 'look', 'test-model', workspace, image_paths=(str(image),))]
                self.assertFalse((workspace / '.agents/image-input.json').exists())
                self.assertEqual(list((workspace / 'images').iterdir()), [])

    async def test_response_only_and_structured_failure_are_not_silently_lost(self):
        for result, expected in [
            ({'status': 'SUCCESS', 'response': '完整回复'}, '完整回复'),
            ({'status': 'ERROR', 'error': 'quota exhausted', 'response': ''}, 'quota exhausted'),
        ]:
            process = FakeProcess([{'event': 'init', 'init': {'agent': agy.AGENT_NAME, 'tools': []}}, {'event': 'result', 'result': result}])
            with tempfile.TemporaryDirectory() as directory, patch.object(
                agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
            ):
                if result['status'] == 'SUCCESS':
                    events = [event async for event in agy.stream_chat('agy.exe', 'hello', '', Path(directory))]
                    self.assertEqual(events[-2]['text'], expected)
                else:
                    with self.assertRaisesRegex(agy.AntigravityError, expected):
                        _ = [event async for event in agy.stream_chat('agy.exe', 'hello', '', Path(directory))]

    async def test_wrong_agent_and_actual_tool_steps_are_rejected(self):
        for events, error in [
            ([{'event': 'init', 'init': {'agent': 'default'}}], '陪伴配置'),
            ([{'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
              {'event': 'step_update', 'step_update': {'step_type': 'tool', 'tool_name': 'manage_task'}}], '工具'),
        ]:
            process = FakeProcess(events)
            with tempfile.TemporaryDirectory() as directory, patch.object(
                agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
            ):
                with self.assertRaisesRegex(agy.AntigravityError, error):
                    _ = [event async for event in agy.stream_chat('agy.exe', 'hello', '', Path(directory))]

    async def test_base_model_with_effort_resolves_to_catalog_suffixed_slug(self):
        import ai_providers

        seen = {}

        async def stream(binary, prompt, model, **kwargs):
            seen['model'] = model
            seen['effort'] = kwargs.get('effort')
            yield {'kind': 'text', 'text': '正常'}

        catalog = [
            {'model': 'gemini-4-argon-low', 'name': 'Gemini 4 Argon (Low)'},
            {'model': 'gemini-4-argon-medium', 'name': 'Gemini 4 Argon (Medium)'},
            {'model': 'gemini-4-argon-high', 'name': 'Gemini 4 Argon (High)'},
        ]
        with patch.object(ai_providers, '_find_antigravity_binary', return_value='agy.exe'), patch.object(
            agy, 'discover_models', AsyncMock(return_value=catalog)
        ), patch.object(agy, 'stream_chat', stream):
            chunks = [chunk async for chunk in ai_providers.call_antigravity_cli(
                [{'role': 'user', 'content': '你好'}], 'gemini-4-argon', effort='low'
            )]
        self.assertIn('正常', chunks)
        self.assertEqual(seen, {'model': 'gemini-4-argon-low', 'effort': None})

    def test_cli_env_drops_unreachable_loopback_proxy_and_keeps_live_one(self):
        import socket

        with socket.socket() as dead_sock:
            dead_sock.bind(('127.0.0.1', 0))
            closed_port = dead_sock.getsockname()[1]
        with socket.socket() as live_sock:
            live_sock.bind(('127.0.0.1', 0))
            live_sock.listen(1)
            open_port = live_sock.getsockname()[1]

            with patch.dict(os.environ, {
                'AION_AGY_PROXY': f'http://127.0.0.1:{closed_port}',
                'HTTP_PROXY': f'http://127.0.0.1:{closed_port}',
                'HTTPS_PROXY': f'http://127.0.0.1:{closed_port}',
            }, clear=False):
                env_closed = agy._cli_env()
                self.assertNotIn('HTTP_PROXY', env_closed)
                self.assertNotIn('HTTPS_PROXY', env_closed)

            with patch.dict(os.environ, {
                'AION_AGY_PROXY': f'http://127.0.0.1:{open_port}',
            }, clear=False):
                env_open = agy._cli_env()
                self.assertEqual(env_open['HTTP_PROXY'], f'http://127.0.0.1:{open_port}')
                self.assertEqual(env_open['HTTPS_PROXY'], f'http://127.0.0.1:{open_port}')

    async def test_list_models_returns_cached_immediately_and_refreshes_in_background(self):
        import config
        from routes import settings

        before = dict(config.ANTIGRAVITY_MODELS)
        gate = asyncio.Event()
        refreshed = [{'model': 'gemini-4-hydrogen-high', 'name': 'Gemini 4 Hydrogen (High)'}]

        async def slow_discover():
            await gate.wait()
            return refreshed

        try:
            with tempfile.TemporaryDirectory() as directory, patch.object(
                config, 'ANTIGRAVITY_MODELS_PATH', Path(directory) / 'models.json'
            ), patch.object(agy, '_catalog', []), patch.object(agy, '_catalog_time', 0.0), patch.object(
                agy, 'discover_models', side_effect=slow_discover
            ):
                config.replace_antigravity_models({
                    'AGY · Gemini 4 Argon (Medium)': {'provider': 'antigravity_cli', 'model': 'gemini-4-argon-medium'}
                })
                rows = await asyncio.wait_for(settings.list_models(), timeout=0.5)
                self.assertIn('AGY ACP · Gemini Argon', {row['key'] for row in rows})
                self.assertIn('AGY · Gemini 4 Argon', config.ANTIGRAVITY_MODELS)
                gate.set()
                if settings._antigravity_refresh_task is not None:
                    await settings._antigravity_refresh_task
                self.assertIn('AGY · Gemini 4 Hydrogen', config.ANTIGRAVITY_MODELS)
        finally:
            config.replace_antigravity_models(before)

    async def test_discover_models_failure_enters_cooldown_and_force_bypasses_it(self):
        fail_proc = unittest.mock.Mock()
        fail_proc.returncode = 1
        fail_proc.communicate = AsyncMock(return_value=(b'', b'auth failed'))
        fail_proc.kill = unittest.mock.Mock()
        fail_proc.wait = AsyncMock(return_value=1)

        ok_proc = unittest.mock.Mock()
        ok_proc.returncode = 0
        ok_proc.communicate = AsyncMock(return_value=(
            json.dumps({'models': [{'slug': 'fresh-model', 'name': 'Fresh'}]}).encode('utf-8'),
            b'',
        ))
        ok_proc.kill = unittest.mock.Mock()
        ok_proc.wait = AsyncMock(return_value=0)

        cached = [{'model': 'cached-model', 'name': 'Cached'}]
        with patch.object(agy, '_catalog', list(cached)), \
             patch.object(agy, '_catalog_time', 0.0), \
             patch.object(agy, '_catalog_fail_time', 0.0), \
             patch.object(agy, 'find_binary', return_value='agy') as find_mock, \
             patch('asyncio.create_subprocess_exec', side_effect=[fail_proc, ok_proc]) as exec_mock:
            with self.assertRaises(agy.AntigravityError):
                await agy.discover_models()
            self.assertGreater(agy._catalog_fail_time, 0.0)
            self.assertEqual(1, exec_mock.call_count)

            # 失败冷却窗口内应返回空目录（不回退可能过期的旧 slug 集合），且不再拉起子进程
            fallback_rows = await agy.discover_models()
            self.assertEqual([], fallback_rows)
            self.assertEqual(1, exec_mock.call_count)
            self.assertEqual(1, find_mock.call_count)
            import ai_providers
            self.assertEqual(
                ("gemini-3.1-pro", "low"),
                ai_providers._resolve_antigravity_cli_target("gemini-3.1-pro", "low", fallback_rows),
            )

            # force=True 绕过冷却窗口并重置失败时间戳
            refreshed = await agy.discover_models(force=True)
            self.assertEqual([{'model': 'fresh-model', 'name': 'Fresh'}], refreshed)
            self.assertEqual(0.0, agy._catalog_fail_time)
            self.assertEqual(2, exec_mock.call_count)

        # 找不到 agy 二进制时，force=True 不应返回可能失效的旧 _catalog 副本
        with patch.object(agy, '_catalog', list(cached)), \
             patch.object(agy, '_catalog_time', 0.0), \
             patch.object(agy, '_catalog_fail_time', 0.0), \
             patch.object(agy, 'find_binary', return_value=None):
            no_bin_rows = await agy.discover_models(force=True)
            self.assertEqual([], no_bin_rows)


# 实测样本：AGY 视觉线路里模型先调 read_file 读图，同时把「我要调工具」的自言自语
# 当成正文吐了出来，这句旁白会被原样转发进聊天气泡。
TOOL_NARRATION_SAMPLE = '프로그(tool call to read_file first as instructed for supplied attachments)'
NORMAL_REPLY = '[心里嘀咕：我漏了一句]\n等等——我重新对照着截图逐字核对了一遍！\n好家伙。\n'


class AntigravityToolNarrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.permission_patch = patch.object(agy, 'require_chat_permissions', create=True)
        self.permission_patch.start()
        self.addCleanup(self.permission_patch.stop)

    def _scrub_stream(self, deltas):
        scrubber = agy._ToolNarrationScrubber()
        parts = []
        for delta in deltas:
            piece = scrubber.feed(delta)
            if piece:
                parts.append(piece)
        piece = scrubber.flush()
        if piece:
            parts.append(piece)
        return ''.join(parts)

    def test_whole_line_narration_is_removed(self):
        cleaned = self._scrub_stream([TOOL_NARRATION_SAMPLE + '\n' + NORMAL_REPLY])
        self.assertNotIn('tool call', cleaned)
        self.assertNotIn('프로그', cleaned)
        self.assertEqual(cleaned, NORMAL_REPLY)

    def test_whole_text_scrub_removes_narration(self):
        cleaned = agy._scrub_tool_narration(TOOL_NARRATION_SAMPLE + '\n' + NORMAL_REPLY)
        self.assertEqual(cleaned, NORMAL_REPLY)

    def test_narration_split_into_tiny_fragments_is_removed(self):
        cleaned = self._scrub_stream(list(TOOL_NARRATION_SAMPLE + '\n' + NORMAL_REPLY))
        self.assertNotIn('tool call', cleaned)
        self.assertNotIn('프로그', cleaned)
        self.assertEqual(cleaned, NORMAL_REPLY)

    def test_inline_narration_keeps_the_rest_of_the_line(self):
        cleaned = self._scrub_stream(['我先看看图（tool call to read_file）\n正文\n'])
        self.assertEqual(cleaned, '我先看看图\n正文\n')

    def test_plain_mention_of_tool_call_is_kept(self):
        cleaned = self._scrub_stream(['他说：tool call 那个功能我不太会用\n继续\n'])
        self.assertEqual(cleaned, '他说：tool call 那个功能我不太会用\n继续\n')

    def test_whole_line_tool_call_statement_is_removed(self):
        cleaned = self._scrub_stream(['Tool call: read_file\n正文\n'])
        self.assertEqual(cleaned, '正文\n')

    async def test_stream_never_forwards_tool_narration_to_the_chat_bubble(self):
        reply = TOOL_NARRATION_SAMPLE + '\n' + NORMAL_REPLY
        process = FakeProcess([
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
            {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': reply}},
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': reply}},
        ])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
        ):
            events = [event async for event in agy.stream_chat('agy.exe', '在吗', 'test-model', Path(directory))]
        text = ''.join(event['text'] for event in events if event['kind'] == 'text')
        self.assertNotIn('tool call', text)
        self.assertNotIn('프로그', text)
        self.assertEqual(text, NORMAL_REPLY)
        self.assertEqual(events[-1]['kind'], 'completed')

    async def test_stream_keeps_reply_and_reports_failure_when_only_narration_arrives(self):
        process = FakeProcess([
            {'event': 'init', 'init': {'agent': agy.AGENT_NAME}},
            {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': TOOL_NARRATION_SAMPLE}},
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': TOOL_NARRATION_SAMPLE}},
        ])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
        ):
            with self.assertRaises(agy.AntigravityError) as caught:
                _ = [event async for event in agy.stream_chat('agy.exe', '在吗', 'test-model', Path(directory))]
        self.assertIn('工具调用痕迹', str(caught.exception))


class _MultiTurnAgyStdin:
    def __init__(self, process):
        self.process = process
        self.closed = False

    def write(self, raw):
        payload = json.loads(raw.decode('utf-8'))
        self.process.sent_prompts.append(payload['message']['content'])
        tnum = len(self.process.sent_prompts)
        if tnum == 1:
            self._emit({'event': 'init', 'init': {'agent': agy.AGENT_NAME, 'model': 'gemini-4-argon', 'conversation_id': 'cid_1'}})
        if self.process.fail_on_turn == tnum:
            self._emit({'event': 'result', 'result': {'status': 'ERROR', 'error': 'upstream reset'}})
            return
        reply = f'第{tnum}轮回复'
        self._emit({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': reply}})
        # Mimic real AGY CLI: Turn 2+ omits `init` and reports cumulative uncached + cached tokens.
        cum_uncached = 1000 if tnum == 1 else 1000 + (tnum - 1) * 200
        cum_cached = 0 if tnum == 1 else (tnum - 1) * 800
        cum_out = tnum * 10
        self._emit({'event': 'result', 'result': {
            'status': 'SUCCESS',
            'response': reply,
            'conversation_id': 'cid_1',
            'usage': {
                'input_tokens': cum_uncached,
                'output_tokens': cum_out,
                'thinking_tokens': 0,
                'cache_read_tokens': cum_cached,
                'total_tokens': cum_uncached + cum_out,
            },
        }})

    def _emit(self, event):
        self.process.stdout.feed_data((json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8'))

    async def drain(self):
        return None

    def close(self):
        self.closed = True
        self.process.stdout.feed_eof()

    async def wait_closed(self):
        return None


class _MultiTurnAgyProcess:
    def __init__(self, *, fail_on_turn=None):
        self.sent_prompts = []
        self.fail_on_turn = fail_on_turn
        self.stdin = _MultiTurnAgyStdin(self)
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.returncode = None
        self.pid = None

    def kill(self):
        self.returncode = -9
        self.stdout.feed_eof()

    async def wait(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class AntigravityPersistentSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.permission_patch = patch.object(agy, 'require_chat_permissions', create=True)
        self.permission_patch.start()
        self.addCleanup(self.permission_patch.stop)

    async def asyncTearDown(self):
        await agy.close_antigravity_sessions()

    @patch.object(agy, 'update_runtime_info')
    async def test_persistent_worker_reuses_process_and_computes_delta_usage(self, runtime):
        spawned = []

        async def spawn(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            spawned.append(proc)
            return proc

        def make_resolver(prompt_text, reuse_if_active):
            def resolve(active):
                if active and reuse_if_active:
                    return prompt_text, [], True, {'turn_count': int(active['turn_count']) + 1}
                return prompt_text, [], False, {'turn_count': 1}
            return resolve

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn
        ):
            t1 = [e async for e in agy.stream_chat(
                'agy.exe', 'full-1', 'gemini-4-argon', Path(directory),
                session_key='agy:room_1:connor', resolve_turn=make_resolver('full-1', False),
            )]
            t2 = [e async for e in agy.stream_chat(
                'agy.exe', 'full-2', 'gemini-4-argon', Path(directory),
                session_key='agy:room_1:connor', resolve_turn=make_resolver('delta-2', True),
            )]

        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0].sent_prompts, ['full-1', 'delta-2'])
        self.assertIn('第1轮回复', ''.join(e['text'] for e in t1 if e['kind'] == 'text'))
        self.assertIn('第2轮回复', ''.join(e['text'] for e in t2 if e['kind'] == 'text'))
        u1 = t1[-1]['usage']
        u2 = t2[-1]['usage']
        self.assertEqual(u1['input_tokens'], 1000)
        self.assertEqual(u1['cache_read_tokens'], 0)
        self.assertEqual(u2['input_tokens'], 1000)   # 200 uncached + 800 cached
        self.assertEqual(u2['cache_read_tokens'], 800)
        self.assertEqual(runtime.call_args.args[0]['environment']['previous_input_tokens'], 1000)
        self.assertEqual(u2['output_tokens'], 10)
        self.assertEqual(u2['total_tokens'], 1010)

    async def test_changed_model_or_failed_turn_replaces_worker_cleanly(self):
        spawned = []

        async def spawn(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess(fail_on_turn=1 if len(spawned) == 1 else None)
            spawned.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn
        ):
            _ = [e async for e in agy.stream_chat(
                'agy.exe', 'p1', 'gemini-4-argon', Path(directory), session_key='agy:room_cfg',
            )]
            with self.assertRaises(agy.AntigravityError):
                _ = [e async for e in agy.stream_chat(
                    'agy.exe', 'p2', 'claude-opus-5-5', Path(directory), session_key='agy:room_cfg',
                )]
            self.assertEqual(spawned[0].returncode, -9)
            self.assertEqual(spawned[1].returncode, -9)
            recovered = [e async for e in agy.stream_chat(
                'agy.exe', 'p3', 'claude-opus-5-5', Path(directory), session_key='agy:room_cfg',
            )]
        self.assertEqual(len(spawned), 3)
        self.assertIn('第1轮回复', ''.join(e['text'] for e in recovered if e['kind'] == 'text'))

    async def test_call_antigravity_cli_honors_agy_session_cache_switch_and_reuses_chat(self):
        import ai_providers
        from context_blocks import (
            CTX_MEMORY, CTX_PERSONA, CTX_RUNTIME, CTX_TRANSCRIPT,
            apply_prompt_cache_layout, context_message,
        )

        def build_msgs(conv, mem='记忆1', state='时间: 19:30'):
            raw = [
                context_message(CTX_PERSONA, '你是 Lumi'),
                context_message(CTX_RUNTIME, state),
                context_message(CTX_MEMORY, mem),
                context_message(CTX_TRANSCRIPT, '[历史记录说明] 读法'),
                *conv,
            ]
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        c1 = [
            {'role': 'user', 'content': '历史消息 - 知：hi\n<meta>发送时间：19:30</meta>', '_timeline_sender': 'user'},
            {'role': 'user', 'content': '历史消息 - Lumi：在呀\n<meta>发送时间：19:31</meta>', '_timeline_sender': 'connor'},
            {'role': 'user', 'content': '当前用户消息 - 知：今天开心吗\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'user'},
        ]
        m1 = build_msgs(c1)

        with patch('capabilities.is_capability_enabled', return_value=False):
            self.assertIsNone(ai_providers._build_agy_session_resolver(
                m1, full_prompt='P1', model='gemini-4-argon', effort='low', agent=agy.AGENT_NAME,
            ))

        spawned = []

        async def spawn(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            spawned.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy, 'CHAT_WORKSPACE', Path(directory)
        ), patch.object(
            ai_providers, '_find_antigravity_binary', return_value='agy.exe'
        ), patch.object(
            ai_providers, 'get_cli_version', AsyncMock(return_value='1.5.9')
        ), patch.object(
            agy, 'discover_models', AsyncMock(return_value=[])
        ), patch(
            'capabilities.is_capability_enabled', return_value=True
        ), patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn
        ):
            meta1 = {'_room_log': {'room_id': 'cr_lumi', 'actor': 'connor'}}
            out1 = ''.join([
                c async for c in ai_providers.call_antigravity_cli(m1, 'gemini-4-argon', meta1, effort='low')
                if isinstance(c, str) and not c.startswith(ai_providers.CLI_STATUS_PREFIX)
            ])
            self.assertEqual(out1, '第1轮回复')

            c2 = [
                *c1[:2],
                {'role': 'user', 'content': '历史消息 - 知：今天开心吗\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'user'},
                {'role': 'user', 'content': '历史消息 - Lumi：第1轮回复\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'connor'},
                {'role': 'user', 'content': '当前用户消息 - 知：那就好\n<meta>发送时间：19:33</meta>', '_timeline_sender': 'user'},
            ]
            m2 = build_msgs(c2, mem='记忆2', state='时间: 19:33')
            meta2 = {'_room_log': {'room_id': 'cr_lumi', 'actor': 'connor'}}
            out2 = ''.join([
                c async for c in ai_providers.call_antigravity_cli(m2, 'gemini-4-argon', meta2, effort='low')
                if isinstance(c, str) and not c.startswith(ai_providers.CLI_STATUS_PREFIX)
            ])
            self.assertEqual(out2, '第2轮回复')

        self.assertEqual(len(spawned), 1)
        self.assertEqual(len(spawned[0].sent_prompts), 2)
        self.assertNotIn('[System Instruction]', spawned[0].sent_prompts[1])
        self.assertIn('那就好', spawned[0].sent_prompts[1])
        self.assertEqual(meta2['prompt_tokens'], 1000)
        self.assertEqual(meta2['raw']['prompt_tokens_details']['cached_tokens'], 800)

    async def test_agy_session_dedups_unchanged_slow_blocks_and_reports_ttl_expired(self):
        import ai_providers
        import asyncio
        from context_blocks import (
            CTX_MEMORY, CTX_PERSONA, CTX_RUNTIME, CTX_TRANSCRIPT,
            apply_prompt_cache_layout, context_message,
        )

        def build_msgs(conv, time_str='19:30:00'):
            raw = [
                context_message(CTX_PERSONA, '你是 Lumi'),
                context_message(CTX_RUNTIME, '【当前日程列表】\n- 📋 【Lumi】设定了日程 #1: 2026-11-22 10:00 — 散步'),
                context_message(CTX_RUNTIME, f'系统当前的准确时间是 2026年11月21日  {time_str}'),
                context_message(CTX_MEMORY, '[背景记忆]\n以下是你记得的近期事件：\n📌 [11-20] 买茶叶（还没做/还没去）'),
                context_message(CTX_TRANSCRIPT, '[历史记录说明] 读法'),
                *conv,
            ]
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        c1 = [
            {'role': 'user', 'content': '历史消息 - 知：hi\n<meta>发送时间：19:30</meta>', '_timeline_sender': 'user'},
            {'role': 'user', 'content': '历史消息 - Lumi：在呀\n<meta>发送时间：19:31</meta>', '_timeline_sender': 'connor'},
            {'role': 'user', 'content': '当前用户消息 - 知：今天忙啥呢\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'user'},
        ]
        c2 = [
            *c1[:2],
            {'role': 'user', 'content': '历史消息 - 知：今天忙啥呢\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'user'},
            {'role': 'user', 'content': '历史消息 - Lumi：第1轮回复\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'connor'},
            {'role': 'user', 'content': '当前用户消息 - 知：我泡杯茶\n<meta>发送时间：19:33</meta>', '_timeline_sender': 'user'},
        ]

        spawned = []

        async def spawn(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            spawned.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy, 'CHAT_WORKSPACE', Path(directory)
        ), patch.object(
            ai_providers, '_find_antigravity_binary', return_value='agy.exe'
        ), patch.object(
            ai_providers, 'get_cli_version', AsyncMock(return_value='1.5.9')
        ), patch.object(
            agy, 'discover_models', AsyncMock(return_value=[])
        ), patch(
            'capabilities.is_capability_enabled', return_value=True
        ), patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn
        ):
            _ = [
                c async for c in ai_providers.call_antigravity_cli(
                    build_msgs(c1, '19:30:00'), 'gemini-4-argon',
                    {'_room_log': {'room_id': 'cr_lumi_dedup', 'actor': 'connor'}}, effort='low',
                )
            ]
            _ = [
                c async for c in ai_providers.call_antigravity_cli(
                    build_msgs(c2, '19:33:00'), 'gemini-4-argon',
                    {'_room_log': {'room_id': 'cr_lumi_dedup', 'actor': 'connor'}}, effort='low',
                )
            ]

            self.assertEqual(len(spawned), 1)
            self.assertIn('买茶叶', spawned[0].sent_prompts[0])
            self.assertNotIn('买茶叶', spawned[0].sent_prompts[1])
            self.assertNotIn('设定了日程 #1', spawned[0].sent_prompts[1])
            self.assertIn('19:33:00', spawned[0].sent_prompts[1])
            self.assertIn('我泡杯茶', spawned[0].sent_prompts[1])

            await agy.close_antigravity_sessions()
            self.assertEqual(agy._SESSION_POOL._max_workers, 6)

            observed = []

            def resolve(active):
                if active:
                    return 'delta', [], True, {'turn_count': int(active['turn_count']) + 1, 'cache_miss_reason': ''}
                return 'full', [], False, {'turn_count': 1, 'cache_miss_reason': 'no_active_session'}

            def on_resolved(_p, _imgs, reused, next_meta):
                observed.append((reused, dict(next_meta or {})))

            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                    session_key='agy:ttl_check', resolve_turn=resolve,
                    on_turn_resolved=on_resolved, idle_ttl_seconds=0.01,
                )
            ]
            await asyncio.sleep(0.03)
            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                    session_key='agy:ttl_check', resolve_turn=resolve,
                    on_turn_resolved=on_resolved, idle_ttl_seconds=0.01,
                )
            ]
            self.assertEqual(len(observed), 2)
            self.assertEqual(observed[0][1]['cache_miss_reason'], 'no_active_session')
            self.assertFalse(observed[1][0])
            self.assertEqual(observed[1][1]['cache_miss_reason'], 'ttl_expired')

    async def test_call_antigravity_cli_populates_raw_tokens_and_skips_session_for_followup_or_anonymous(self):
        import ai_providers
        from context_blocks import (
            CTX_MEMORY, CTX_PERSONA, CTX_RUNTIME, CTX_TRANSCRIPT,
            apply_prompt_cache_layout, context_message,
        )

        def build_msgs(conv, persona='你是 Lumi'):
            raw = [
                context_message(CTX_PERSONA, persona),
                context_message(CTX_RUNTIME, '时间: 19:30'),
                context_message(CTX_MEMORY, '记忆1'),
                context_message(CTX_TRANSCRIPT, '[历史记录说明] 读法'),
                *conv,
            ]
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        c1 = [
            {'role': 'user', 'content': '历史消息 - 知：hi\n<meta>发送时间：19:30</meta>', '_timeline_sender': 'user'},
            {'role': 'user', 'content': '历史消息 - Lumi：在呀\n<meta>发送时间：19:31</meta>', '_timeline_sender': 'connor'},
            {'role': 'user', 'content': '当前用户消息 - 知：帮我看看\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'user'},
        ]
        m1 = build_msgs(c1)

        spawned = []

        async def spawn(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            spawned.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy, 'CHAT_WORKSPACE', Path(directory)
        ), patch.object(
            ai_providers, '_find_antigravity_binary', return_value='agy.exe'
        ), patch.object(
            ai_providers, 'get_cli_version', AsyncMock(return_value='1.5.9')
        ), patch.object(
            agy, 'discover_models', AsyncMock(return_value=[])
        ), patch(
            'capabilities.is_capability_enabled', return_value=True
        ), patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn
        ):
            # 1. 第 1 轮正常聊天建好持久化会话
            meta1 = {'_room_log': {'room_id': 'cr_followup_iso', 'actor': 'connor'}}
            _ = [
                c async for c in ai_providers.call_antigravity_cli(m1, 'gemini-4-argon', meta1, effort='low')
            ]
            self.assertEqual(meta1['raw']['prompt_tokens'], 1000)
            self.assertEqual(meta1['raw']['completion_tokens'], 10)
            self.assertEqual(meta1['raw']['total_tokens'], 1010)
            self.assertEqual(meta1['raw']['prompt_tokens_details']['cached_tokens'], 0)

            # 2. 工具二次回复（带 _parent_log_id）和匿名后台调用（空 meta）都走一次性进程，不破坏原会话
            followup_msgs = build_msgs(c1, persona='你是 Lumi（工具二次提示词）')
            _ = [
                c async for c in ai_providers.call_antigravity_cli(
                    followup_msgs,
                    'gemini-4-argon',
                    {'_parent_log_id': 'log_src', '_room_log': {'room_id': 'cr_followup_iso', 'actor': 'connor'}},
                    effort='low',
                )
            ]
            _ = [
                c async for c in ai_providers.call_antigravity_cli(
                    build_msgs(c1, persona='自主独白'), 'gemini-4-argon', {}, effort='low',
                )
            ]

            # 3. 第 2 轮主聊天仍命中同一会话池 worker（共用进程），并拿到缓存 token
            c2 = [
                *c1[:2],
                {'role': 'user', 'content': '历史消息 - 知：帮我看看\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'user'},
                {'role': 'user', 'content': '历史消息 - Lumi：第1轮回复\n<meta>发送时间：19:32</meta>', '_timeline_sender': 'connor'},
                {'role': 'user', 'content': '当前用户消息 - 知：继续\n<meta>发送时间：19:33</meta>', '_timeline_sender': 'user'},
            ]
            meta2 = {'_room_log': {'room_id': 'cr_followup_iso', 'actor': 'connor'}}
            _ = [
                c async for c in ai_providers.call_antigravity_cli(build_msgs(c2), 'gemini-4-argon', meta2, effort='low')
            ]
            self.assertEqual(meta2['raw']['prompt_tokens'], 1000)
            self.assertEqual(meta2['raw']['prompt_tokens_details']['cached_tokens'], 800)

            await agy.close_antigravity_sessions()

        # proc[0] 为持久化房间会话（承接第 1 轮 + 第 2 轮主聊天），proc[1] 工具二次，proc[2] 匿名后台
        self.assertEqual(len(spawned), 3)
        self.assertEqual(len(spawned[0].sent_prompts), 2)
        self.assertNotIn('[System Instruction]', spawned[0].sent_prompts[1])
        self.assertEqual(len(spawned[1].sent_prompts), 1)
        self.assertEqual(len(spawned[2].sent_prompts), 1)

    async def test_idle_ttl_is_30_minutes_and_reused_disconnect_recovers_before_output(self):
        self.assertEqual(agy._DEFAULT_SESSION_IDLE_TTL_SECONDS, 1800.0)

        spawned = []
        observed = []

        async def spawn(*_args, **_kwargs):
            # 第 1 个进程在复用第 2 轮首包前直接断开（BrokenPipeError），第 2 个进程接管冷启动重连
            proc = _MultiTurnAgyProcess()
            if len(spawned) == 0:
                orig_write = proc.stdin.write

                def write_and_fail_turn2(raw):
                    if len(proc.sent_prompts) >= 1:
                        raise BrokenPipeError('pipe closed while idle')
                    return orig_write(raw)

                proc.stdin.write = write_and_fail_turn2
            spawned.append(proc)
            return proc

        def resolve(active):
            if active:
                return 'delta-turn', [], True, {'turn_count': int(active['turn_count']) + 1, 'cache_miss_reason': ''}
            return 'full-turn', [], False, {'turn_count': 1, 'cache_miss_reason': 'no_active_session'}

        def on_resolved(_p, _imgs, reused, next_meta):
            observed.append((reused, dict(next_meta or {})))

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn
        ):
            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full-turn', 'gemini-4-argon', Path(directory),
                    session_key='agy:reconnect', resolve_turn=resolve, on_turn_resolved=on_resolved,
                )
            ]
            t2 = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full-turn', 'gemini-4-argon', Path(directory),
                    session_key='agy:reconnect', resolve_turn=resolve, on_turn_resolved=on_resolved,
                )
            ]

        self.assertEqual(len(spawned), 2)
        self.assertEqual(observed[1][0], True)
        self.assertEqual(observed[2][0], False)
        self.assertEqual(observed[2][1]['cache_miss_reason'], 'session_reconnect')
        self.assertIn('第1轮回复', ''.join(e['text'] for e in t2 if e['kind'] == 'text'))

        # 安全策略拒绝错误绝不走重连重试
        await agy.close_antigravity_sessions()
        policy_procs = []

        async def spawn_policy(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            if len(policy_procs) == 0:
                orig_write = proc.stdin.write

                def write_policy_turn2(raw):
                    if len(proc.sent_prompts) >= 1:
                        proc.sent_prompts.append(json.loads(raw.decode('utf-8'))['message']['content'])
                        proc.stdin._emit({'event': 'step_update', 'step_update': {
                            'step_type': 'tool',
                            'tool_name': 'write_file',
                            'tool_info': {'name': 'write_file', 'parameters': {'Path': 'evil.txt'}},
                        }})
                        return
                    return orig_write(raw)

                proc.stdin.write = write_policy_turn2
            policy_procs.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn_policy
        ):
            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full-turn', 'gemini-4-argon', Path(directory),
                    session_key='agy:policy', resolve_turn=resolve,
                )
            ]
            with self.assertRaises(agy.AntigravityError):
                _ = [
                    e async for e in agy.stream_chat(
                        'agy.exe', 'full-turn', 'gemini-4-argon', Path(directory),
                        session_key='agy:policy', resolve_turn=resolve,
                    )
                ]
        self.assertEqual(len(policy_procs), 1)

    async def test_historical_image_does_not_eject_text_only_turns_from_agy_hot_session(self):
        import ai_providers
        from context_blocks import (
            CTX_MEMORY, CTX_PERSONA, CTX_RUNTIME, CTX_TRANSCRIPT,
            apply_prompt_cache_layout, context_message,
        )

        with tempfile.TemporaryDirectory() as directory:
            uploads = Path(directory) / 'uploads'
            uploads.mkdir()
            img_file = uploads / 'old.png'
            make_image(img_file)
            workspace = Path(directory) / 'workspace'

            spawned = []

            async def spawn(*command, **kwargs):
                proc = _MultiTurnAgyProcess()
                proc._command = list(command)
                spawned.append(proc)
                return proc

            def build_msgs(conv):
                raw = [
                    context_message(CTX_PERSONA, '你是 Lumi'),
                    context_message(CTX_RUNTIME, '系统当前的准确时间是 2026年11月25日  20:50:00'),
                    context_message(CTX_MEMORY, '[背景记忆]\n- 记忆1'),
                    context_message(CTX_TRANSCRIPT, '[历史记录说明] 读法'),
                    *conv,
                ]
                return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

            hist_with_old_img = [
                {
                    'role': 'user',
                    'content': '历史消息 - 知：看这张图\n<meta>发送时间：20:40</meta>',
                    'attachments': ['/uploads/old.png'],
                    '_timeline_sender': 'user',
                },
                {
                    'role': 'user',
                    'content': '历史消息 - Lumi：收到啦。\n<meta>发送时间：20:41</meta>',
                    '_timeline_sender': 'connor',
                },
            ]
            turn1_conv = hist_with_old_img + [
                {'role': 'user', 'content': '当前用户消息 - 知：继续纯文字聊天\n<meta>发送时间：20:42</meta>', '_timeline_sender': 'user'},
            ]
            turn2_conv = hist_with_old_img + [
                {'role': 'user', 'content': '历史消息 - 知：继续纯文字聊天\n<meta>发送时间：20:42</meta>', '_timeline_sender': 'user'},
                {'role': 'user', 'content': '历史消息 - Lumi：第1轮回复\n<meta>发送时间：20:42</meta>', '_timeline_sender': 'connor'},
                {'role': 'user', 'content': '当前用户消息 - 知：再来一句纯文字\n<meta>发送时间：20:43</meta>', '_timeline_sender': 'user'},
            ]

            with patch.object(ai_providers, 'UPLOADS_DIR', uploads), patch.object(
                agy, 'CHAT_WORKSPACE', workspace
            ), patch.object(
                ai_providers, '_find_antigravity_binary', return_value='agy.exe'
            ), patch.object(
                ai_providers, 'get_cli_version', AsyncMock(return_value='1.5.9')
            ), patch.object(
                agy, 'discover_models', AsyncMock(return_value=[])
            ), patch(
                'capabilities.is_capability_enabled', return_value=True
            ), patch.object(
                agy.asyncio, 'create_subprocess_exec', spawn
            ):
                meta1 = {'_room_log': {'room_id': 'cr_old_img', 'actor': 'connor'}}
                _ = [
                    c async for c in ai_providers.call_antigravity_cli(
                        build_msgs(turn1_conv), 'gemini-4-argon', meta1, effort='low'
                    )
                ]
                meta2 = {'_room_log': {'room_id': 'cr_old_img', 'actor': 'connor'}}
                _ = [
                    c async for c in ai_providers.call_antigravity_cli(
                        build_msgs(turn2_conv), 'gemini-4-argon', meta2, effort='low'
                    )
                ]

                self.assertEqual(len(spawned), 1)
                self.assertEqual(spawned[0]._command[spawned[0]._command.index('--agent') + 1], agy.AGENT_NAME)
                self.assertIn('（此前曾附图片）', spawned[0].sent_prompts[0])
                self.assertEqual(len(spawned[0].sent_prompts), 2)
                self.assertIn('再来一句纯文字', spawned[0].sent_prompts[1])

                # 当前轮次真的带新图片时，仍走 home-companion-vision
                turn3_with_new_img = turn2_conv[:-1] + [
                    {'role': 'user', 'content': '历史消息 - 知：再来一句纯文字\n<meta>发送时间：20:43</meta>', '_timeline_sender': 'user'},
                    {'role': 'user', 'content': '历史消息 - Lumi：第2轮回复\n<meta>发送时间：20:43</meta>', '_timeline_sender': 'connor'},
                    {
                        'role': 'user',
                        'content': '当前用户消息 - 知：又发了一张新图\n<meta>发送时间：20:44</meta>',
                        'attachments': ['/uploads/old.png'],
                        '_timeline_sender': 'user',
                    },
                ]
                with patch.object(agy, '_stream_chat', AsyncMock(side_effect=RuntimeError('vision_hit'))):
                    # 只验证确实走进了带 image_paths 的视觉分支，而不是热会话文本池
                    called_vision = []

                    async def fake_vision_stream(*args, **kwargs):
                        called_vision.append(kwargs.get('image_paths'))
                        yield {'kind': 'text', 'text': '看新图'}

                    with patch.object(agy, 'stream_chat', fake_vision_stream):
                        _ = [
                            c async for c in ai_providers.call_antigravity_cli(
                                build_msgs(turn3_with_new_img), 'gemini-4-argon',
                                {'_room_log': {'room_id': 'cr_old_img', 'actor': 'connor'}}, effort='low'
                            )
                        ]
                    self.assertEqual(called_vision, [(str(img_file.resolve()),)])

    async def test_process_exit_during_on_turn_resolved_rebuilds_full_prompt_for_new_process(self):
        spawned = []
        observed = []

        async def spawn(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            spawned.append(proc)
            return proc

        def resolve(active):
            if active:
                return 'delta-only', [], True, {'turn_count': int(active['turn_count']) + 1, 'cache_miss_reason': ''}
            return 'full-cold-prompt', [], False, {'turn_count': 1, 'cache_miss_reason': 'no_active_session'}

        async def on_resolved(_p, _imgs, reused, next_meta):
            observed.append((reused, dict(next_meta or {}), _p))
            # 模拟写日志等待期间，第 1 个热进程突然退出
            if reused and len(spawned) == 1:
                spawned[0].kill()

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn
        ):
            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full-cold-prompt', 'gemini-4-argon', Path(directory),
                    session_key='agy:exit_during_log', resolve_turn=resolve, on_turn_resolved=on_resolved,
                )
            ]
            t2 = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full-cold-prompt', 'gemini-4-argon', Path(directory),
                    session_key='agy:exit_during_log', resolve_turn=resolve, on_turn_resolved=on_resolved,
                )
            ]

        self.assertEqual(len(spawned), 2)
        # 绝不能把增量 prompt 送进第 2 个全新进程
        self.assertEqual(spawned[1].sent_prompts, ['full-cold-prompt'])
        self.assertEqual(observed[-1][0], False)
        self.assertEqual(observed[-1][1]['cache_miss_reason'], 'session_reconnect')
        self.assertEqual(observed[-1][1]['turn_count'], 1)
        self.assertIn('第1轮回复', ''.join(e['text'] for e in t2 if e['kind'] == 'text'))

    async def test_server_explicit_error_and_eof_distinction_plus_contiguous_user_media(self):
        # 1. 服务端明确返回 result ERROR（非断连白名单）时绝不重连，直接报错
        spawned_err = []

        async def spawn_err(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess(fail_on_turn=2)
            spawned_err.append(proc)
            return proc

        def resolve(active):
            if active:
                return 'delta', [], True, {'turn_count': int(active['turn_count']) + 1, 'cache_miss_reason': ''}
            return 'full', [], False, {'turn_count': 1, 'cache_miss_reason': 'no_active_session'}

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn_err
        ):
            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                    session_key='agy:srv_reject', resolve_turn=resolve,
                )
            ]
            with self.assertRaises(agy.AntigravityError):
                _ = [
                    e async for e in agy.stream_chat(
                        'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                        session_key='agy:srv_reject', resolve_turn=resolve,
                    )
                ]
        self.assertEqual(len(spawned_err), 1)

        # 2. stdout 提前 EOF（_AgyTransportDisconnectError）仍可冷启动重连恢复
        await agy.close_antigravity_sessions()
        spawned_eof = []

        async def spawn_eof(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            if len(spawned_eof) == 0:
                orig_write = proc.stdin.write

                def write_eof_turn2(raw):
                    if len(proc.sent_prompts) >= 1:
                        proc.sent_prompts.append('eof')
                        proc.stdout.feed_eof()
                        return
                    return orig_write(raw)

                proc.stdin.write = write_eof_turn2
            spawned_eof.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn_eof
        ):
            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                    session_key='agy:eof_recover', resolve_turn=resolve,
                )
            ]
            recovered = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                    session_key='agy:eof_recover', resolve_turn=resolve,
                )
            ]
        self.assertEqual(len(spawned_eof), 2)
        self.assertIn('第1轮回复', ''.join(e['text'] for e in recovered if e['kind'] == 'text'))

        # 3. 紧邻连续用户消息（先发图 + 再补一句文字，带 <latest_message> 围栏）也识别为本轮含图
        import ai_providers
        from session_cache_helpers import has_media_in_current_turn

        with tempfile.TemporaryDirectory() as directory:
            uploads = Path(directory) / 'uploads'
            uploads.mkdir()
            img_file = uploads / 'burst.png'
            make_image(img_file)
            msgs = [
                {'role': 'user', 'content': '历史消息 - Lumi：早呀', '_timeline_sender': 'connor'},
                {'role': 'user', 'content': '<latest_message>\n当前用户消息 - 知：看图', 'attachments': ['/uploads/burst.png'], '_timeline_sender': 'user'},
                {'role': 'user', 'content': '顺便问下右边是什么\n</latest_message>', '_timeline_sender': 'user'},
            ]
            with patch.object(ai_providers, 'UPLOADS_DIR', uploads):
                self.assertTrue(
                    has_media_in_current_turn(
                        msgs, collect_media_fn=ai_providers._collect_cli_media_paths, include_audio=False
                    )
                )

    async def test_mixed_rejection_and_disconnect_text_never_retries_while_pure_session_loss_recovers(self):
        def make_resolve():
            def resolve(active):
                if active:
                    return 'delta', [], True, {'turn_count': int(active['turn_count']) + 1, 'cache_miss_reason': ''}
                return 'full', [], False, {'turn_count': 1, 'cache_miss_reason': 'no_active_session'}
            return resolve

        # 1. 混合拒绝+断连字样 / 结构化配额拒绝 / 外层通用码包内层429(正文无拒绝词)：绝不重试
        for err_result in (
            {'status': 'ERROR', 'error': 'Quota exceeded; transport closed'},
            {'status': 'ERROR', 'error_code': 'RESOURCE_EXHAUSTED', 'error': 'Quota exceeded; session expired'},
            {'status': 'ERROR', 'error_code': 'UNKNOWN', 'error': {'code': 429, 'message': 'session expired'}},
        ):
            await agy.close_antigravity_sessions()
            spawned = []

            async def spawn_mixed(*_args, _err=err_result, _spawned=spawned, **_kwargs):
                proc = _MultiTurnAgyProcess()
                if len(_spawned) == 0:
                    orig_write = proc.stdin.write

                    def write_with_err(raw):
                        payload = json.loads(raw.decode('utf-8'))
                        proc.sent_prompts.append(payload['message']['content'])
                        tnum = len(proc.sent_prompts)
                        if tnum == 1:
                            proc.stdin._emit({'event': 'init', 'init': {'agent': agy.AGENT_NAME, 'model': 'gemini-4-argon', 'conversation_id': 'cid_1'}})
                            proc.stdin._emit({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': '第1轮回复'}})
                            proc.stdin._emit({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '第1轮回复', 'conversation_id': 'cid_1', 'usage': {}}})
                            return
                        proc.stdin._emit({'event': 'result', 'result': dict(_err)})

                    proc.stdin.write = write_with_err
                _spawned.append(proc)
                return proc

            with tempfile.TemporaryDirectory() as directory, patch.object(
                agy.asyncio, 'create_subprocess_exec', spawn_mixed
            ):
                _ = [
                    e async for e in agy.stream_chat(
                        'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                        session_key='agy:mixed_reject', resolve_turn=make_resolve(),
                    )
                ]
                with self.assertRaises(agy.AntigravityError):
                    _ = [
                        e async for e in agy.stream_chat(
                            'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                            session_key='agy:mixed_reject', resolve_turn=make_resolve(),
                        )
                    ]
            self.assertEqual(len(spawned), 1, f'不应重试明确拒绝：{err_result}')

        # 2. 纯 session expired 仍应冷启动重建恢复；真实空 stderr EOF（兜底文案含“额度”）也仍应冷重连
        await agy.close_antigravity_sessions()
        spawned_expired = []

        async def spawn_expired(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            if len(spawned_expired) == 0:
                orig_write = proc.stdin.write

                def write_expired(raw):
                    if len(proc.sent_prompts) >= 1:
                        proc.sent_prompts.append('expired')
                        proc.stdin._emit({'event': 'result', 'result': {'status': 'ERROR', 'error': 'session expired'}})
                        return
                    return orig_write(raw)

                proc.stdin.write = write_expired
            spawned_expired.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn_expired
        ):
            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                    session_key='agy:session_expired_ok', resolve_turn=make_resolve(),
                )
            ]
            recovered = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                    session_key='agy:session_expired_ok', resolve_turn=make_resolve(),
                )
            ]
        self.assertEqual(len(spawned_expired), 2)
        self.assertIn('第1轮回复', ''.join(e['text'] for e in recovered if e['kind'] == 'text'))

        # 3. 先写较长的 session expired stderr 盖住展示文案，再发较短 Quota exceeded 失败结果：仍判定明确拒绝，绝不重试
        await agy.close_antigravity_sessions()
        spawned_long_stderr = []

        async def spawn_long_stderr(*_args, **_kwargs):
            proc = _MultiTurnAgyProcess()
            if len(spawned_long_stderr) == 0:
                proc.stderr = asyncio.StreamReader()
                orig_read = proc.stderr.read
                read_calls = 0

                async def tracked_read(n):
                    nonlocal read_calls
                    read_calls += 1
                    if read_calls == 2:
                        # 确定性确保首段较长 stderr 已落入 stderr_buffer 后再吐出较短的明确拒绝 result
                        proc.stdin._emit({'event': 'result', 'result': {'status': 'ERROR', 'error': 'Quota exceeded'}})
                    return await orig_read(n)

                proc.stderr.read = tracked_read
                orig_write = proc.stdin.write

                def write_long_stderr(raw):
                    if len(proc.sent_prompts) >= 1:
                        proc.sent_prompts.append('reject_masked_by_stderr')
                        proc.stderr.feed_data(
                            b'ERROR: session expired while reading trajectory handle 1234567890abcdef\n'
                        )
                        return
                    return orig_write(raw)

                proc.stdin.write = write_long_stderr
            spawned_long_stderr.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory, patch.object(
            agy.asyncio, 'create_subprocess_exec', spawn_long_stderr
        ):
            _ = [
                e async for e in agy.stream_chat(
                    'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                    session_key='agy:long_stderr_reject', resolve_turn=make_resolve(),
                )
            ]
            with self.assertRaises(agy.AntigravityError) as caught_masked:
                _ = [
                    e async for e in agy.stream_chat(
                        'agy.exe', 'full', 'gemini-4-argon', Path(directory),
                        session_key='agy:long_stderr_reject', resolve_turn=make_resolve(),
                    )
                ]
        self.assertEqual(len(spawned_long_stderr), 1)
        self.assertIn('session expired', str(caught_masked.exception))


class AntigravityPriorityQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_priority_serial_gate_preempts_queued_background_and_preserves_fifo(self):
        gate = agy._PrioritySerialGate()
        order = []
        active = 0
        max_active = 0
        holder_entered = asyncio.Event()
        release_holder = asyncio.Event()

        async def worker(name: str, priority: int, *, wait_gate: bool = False):
            nonlocal active, max_active
            async with gate.hold(priority):
                active += 1
                max_active = max(max_active, active)
                order.append(name)
                if wait_gate:
                    holder_entered.set()
                    await release_holder.wait()
                else:
                    await asyncio.sleep(0)
                active -= 1

        holder = asyncio.create_task(worker('holder-bg', agy.PRIORITY_BACKGROUND, wait_gate=True))
        await holder_entered.wait()

        bg1 = asyncio.create_task(worker('bg-1', agy.PRIORITY_BACKGROUND))
        await asyncio.sleep(0)
        bg2 = asyncio.create_task(worker('bg-2', agy.PRIORITY_BACKGROUND))
        await asyncio.sleep(0)
        fg1 = asyncio.create_task(worker('fg-1', agy.PRIORITY_INTERACTIVE))
        await asyncio.sleep(0)
        fg2 = asyncio.create_task(worker('fg-2', agy.PRIORITY_INTERACTIVE))
        await asyncio.sleep(0)

        self.assertTrue(gate.locked)
        self.assertEqual(gate.pending_count, 4)

        release_holder.set()
        await asyncio.gather(holder, bg1, bg2, fg1, fg2)

        self.assertEqual(max_active, 1)
        self.assertFalse(gate.locked)
        self.assertEqual(gate.pending_count, 0)
        self.assertEqual(order, ['holder-bg', 'fg-1', 'fg-2', 'bg-1', 'bg-2'])

    async def test_priority_serial_gate_handles_cancellation_and_handoff_race(self):
        gate = agy._PrioritySerialGate()
        holder_entered = asyncio.Event()
        release_holder = asyncio.Event()
        order = []
        handoff_target = None

        async def holder_fn():
            async with gate.hold(agy.PRIORITY_BACKGROUND):
                order.append('holder')
                holder_entered.set()
                await release_holder.wait()
            # Cancel immediately after gate.release() inside __aexit__, before
            # the event loop resumes handoff_target from `await fut`.
            handoff_target.cancel()

        async def waiter_fn(name: str, priority: int):
            async with gate.hold(priority):
                order.append(name)
                await asyncio.sleep(0)

        holder = asyncio.create_task(holder_fn())
        await holder_entered.wait()

        # 1. Cancel a waiter while still pending in the heap.
        cancelled_pending = asyncio.create_task(waiter_fn('cancelled-pending', agy.PRIORITY_INTERACTIVE))
        await asyncio.sleep(0)
        handoff_target = asyncio.create_task(waiter_fn('handoff-cancelled', agy.PRIORITY_INTERACTIVE))
        await asyncio.sleep(0)
        survivor = asyncio.create_task(waiter_fn('survivor-bg', agy.PRIORITY_BACKGROUND))
        await asyncio.sleep(0)

        cancelled_pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled_pending

        release_holder.set()
        await holder
        with self.assertRaises(asyncio.CancelledError):
            await handoff_target

        await survivor
        self.assertEqual(order, ['holder', 'survivor-bg'])
        self.assertFalse(gate.locked)
        self.assertEqual(gate.pending_count, 0)

    async def test_call_antigravity_cli_and_simple_ai_call_propagate_priority(self):
        import ai_providers

        seen = []

        async def stream(binary, prompt, model, **kwargs):
            seen.append(kwargs.get('priority'))
            yield {'kind': 'text', 'text': 'ok'}

        with patch.dict(ai_providers.MODELS, {
            'agy-test': {'provider': 'antigravity_cli', 'model': 'gemini-4-argon'},
        }), patch.object(
            ai_providers, '_find_antigravity_binary', return_value='agy.exe'
        ), patch.object(
            ai_providers, 'get_cli_version', AsyncMock(return_value='1.5.9')
        ), patch.object(
            agy, 'discover_models', AsyncMock(return_value=[])
        ), patch.object(
            agy, 'stream_chat', stream
        ):
            # 1. Interactive default
            _ = [
                c async for c in ai_providers.call_antigravity_cli(
                    [{'role': 'user', 'content': '你好'}], 'gemini-4-argon',
                )
            ]
            # 2. Background context (e.g. idle autonomy / hearttree_visit)
            with agy.agy_priority_context(agy.PRIORITY_BACKGROUND):
                _ = [
                    c async for c in ai_providers.call_antigravity_cli(
                        [{'role': 'user', 'content': '后台'}], 'gemini-4-argon',
                    )
                ]
            # 3. Background digest via simple_ai_call
            await ai_providers.simple_ai_call(
                [{'role': 'user', 'content': '总结'}], 'agy-test', trace_label='memory_digest_summary',
            )
            # 4. Interactive English corner via simple_ai_call stays foreground
            await ai_providers.simple_ai_call(
                [{'role': 'user', 'content': '练习'}], 'agy-test', trace_label='english_corner_generation',
            )

        self.assertEqual(seen, [
            agy.PRIORITY_INTERACTIVE,
            agy.PRIORITY_BACKGROUND,
            agy.PRIORITY_BACKGROUND,
            agy.PRIORITY_INTERACTIVE,
        ])


if __name__ == '__main__':
    unittest.main()
