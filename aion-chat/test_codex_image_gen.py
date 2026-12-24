import asyncio
import base64
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
import image_gen
from codex_app_server import CodexAppServerEvent, stream_codex_app_server
from test_codex_app_server import _FakeProcess, _happy_messages
from test_album import sample_image


class CodexImageTests(unittest.IsolatedAsyncioTestCase):
    async def _wait_event_or_task(self, event: asyncio.Event, task: asyncio.Task, timeout: float = 2.0):
        waiter = asyncio.create_task(event.wait())
        try:
            done, _ = await asyncio.wait({waiter, task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise TimeoutError("等待后台测试事件超时")
            if task in done and not event.is_set():
                await task
                raise AssertionError("后台任务在触发事件前提前结束")
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def test_stalled_image_yields_to_waiting_image_before_retry(self):
        import codex_image_gen as provider
        first_started = asyncio.Event()
        calls = []
        active = set()
        async def stream(*args, prompt, **kwargs):
            actor = prompt.splitlines()[-1]
            self.assertFalse(active, 'Two Codex image turns shared the slot')
            active.add(actor)
            calls.append(actor)
            try:
                if len(calls) == 1:
                    first_started.set()
                    await asyncio.Event().wait()
                yield CodexAppServerEvent('image', image={
                    'status': 'completed', 'result': base64.b64encode(sample_image()).decode()})
            finally:
                active.remove(actor)
        with patch.object(provider, '_CODEX_SCRIPT', 'codex'), \
                patch.object(provider, 'image_command', return_value=['codex']), \
                patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': '.'}), \
                patch.object(provider, 'stream_codex_app_server', stream), \
                patch.object(provider, 'CODEX_IMAGE_QUEUE_TURN', 0.03, create=True), \
                patch.object(provider, 'CODEX_IMAGE_FIRST_ATTEMPT_TIMEOUT', 2), \
                patch.object(provider, 'save_generated_image', new=AsyncMock(return_value='photo.png')):
            first = asyncio.create_task(provider.generate_codex_image('first'))
            try:
                await self._wait_event_or_task(first_started, first)
                async with asyncio.timeout(1):
                    await asyncio.gather(first, provider.generate_codex_image('second'))
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        self.assertEqual(calls, ['first', 'second', 'first'])

    async def test_cli_receives_small_copies_in_order_and_keeps_original_anchors(self):
        import codex_image_gen as provider
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rng = random.Random(10)
            paths = [root/'portrait.png', root/'transparent.png', root/'tiny.png']
            for mode, path in zip(('RGB', 'RGBA'), paths):
                Image.frombytes(mode, (700, 500), rng.randbytes(700 * 500 * len(mode))).save(path)
            paths[-1].write_bytes(sample_image())
            originals = [p.read_bytes() for p in paths]
            sent = []
            async def stream(command, **kwargs):
                sent.extend(map(Path, kwargs['image_paths']))
                self.assertEqual(sent[2], paths[2])
                for path in sent:
                    self.assertLess(path.stat().st_size, 500_000)
                with Image.open(sent[1]) as transparent:
                    self.assertIn('A', transparent.getbands())
                yield CodexAppServerEvent('image', image={
                    'status': 'completed', 'result': base64.b64encode(sample_image()).decode()})
            with patch.object(provider, '_CODEX_SCRIPT', 'codex'), \
                    patch.object(provider, 'image_command', return_value=['codex']), \
                    patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': directory}), \
                    patch.object(provider, 'stream_codex_app_server', stream), \
                    patch.object(provider, 'save_generated_image', new=AsyncMock()):
                await provider.generate_codex_image('group', references=[
                    {'name': path.stem, 'path': str(path)} for path in paths])
            self.assertEqual(originals, [p.read_bytes() for p in paths])
            self.assertFalse(any(p.exists() for p in sent[:2]))

    async def test_cancelled_waiter_does_not_start_or_shorten_the_remaining_turn(self):
        import codex_image_gen as provider
        started, finish = asyncio.Event(), asyncio.Event()
        calls = []
        async def stream(*args, prompt, **kwargs):
            calls.append(prompt.splitlines()[-1])
            started.set()
            await finish.wait()
            yield CodexAppServerEvent('image', image={
                'status': 'completed', 'result': base64.b64encode(sample_image()).decode()})
        with patch.object(provider, '_CODEX_SCRIPT', 'codex'), \
                patch.object(provider, 'image_command', return_value=['codex']), \
                patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': '.'}), \
                patch.object(provider, 'stream_codex_app_server', stream), \
                patch.object(provider, 'CODEX_IMAGE_QUEUE_TURN', 0.04), \
                patch.object(provider, 'save_generated_image', new=AsyncMock()):
            first = asyncio.create_task(provider.generate_codex_image('first'))
            waiting = None
            try:
                await self._wait_event_or_task(started, first)
                waiting = asyncio.create_task(provider.generate_codex_image('cancelled'))
                await asyncio.sleep(0)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                await asyncio.sleep(0.08)
                finish.set()
                await asyncio.wait_for(first, timeout=2)
                await provider.generate_codex_image('next')
            finally:
                for task in (waiting, first):
                    if task is not None and not task.done():
                        task.cancel()
                await asyncio.gather(*(t for t in (waiting, first) if t is not None), return_exceptions=True)
        self.assertEqual(calls, ['first', 'next'])

    async def test_chat_timeout_is_not_swallowed(self):
        with patch('image_anchors.resolve_chat_references', AsyncMock(return_value=('portrait', []))), \
                patch('codex_image_gen.generate_codex_image', AsyncMock(side_effect=TimeoutError())), \
                patch.dict(image_gen.SETTINGS, {'image_gen_provider': 'codex'}, clear=True):
            with self.assertRaises(TimeoutError):
                await image_gen.generate_chat_image('portrait')

    async def test_missing_image_keeps_provider_explanation_for_theater(self):
        import codex_image_gen as provider
        attempts = []
        async def stream(*args, **kwargs):
            attempts.append(True)
            yield CodexAppServerEvent('text_delta', text='Image generation refused: safety policy')
            yield CodexAppServerEvent('completed')
        with patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': '.'}), \
                patch.object(provider, '_CODEX_SCRIPT', 'codex'), \
                patch.object(provider, 'image_command', return_value=['codex']), \
                patch.object(provider, 'stream_codex_app_server', stream), \
                patch.dict(image_gen.SETTINGS, {'image_gen_provider': 'codex'}):
            with self.assertRaisesRegex(RuntimeError, 'safety policy'):
                await image_gen.generate_image('draw', raise_errors=True)
        self.assertEqual(len(attempts), 1)

    async def test_stalled_attempt_closes_then_retries_and_keeps_completed_image(self):
        import codex_image_gen as provider
        steps = []
        async def stream(*args, **kwargs):
            first = not steps
            steps.append('open')
            try:
                yield CodexAppServerEvent('image_started')
                if not first:
                    yield CodexAppServerEvent('image', image={
                        'status': 'completed', 'result': base64.b64encode(sample_image()).decode()})
                await asyncio.Event().wait()
            finally:
                steps.append('close')
        with patch.object(provider, '_CODEX_SCRIPT', 'codex'), \
                patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': '.'}), \
                patch.object(provider, 'stream_codex_app_server', stream), \
                patch.object(provider, 'CODEX_IMAGE_FIRST_ATTEMPT_TIMEOUT', 0.02, create=True), \
                patch.object(provider, 'CODEX_IMAGE_TIMEOUT', 0.5), \
                patch.object(provider, 'save_generated_image', new=AsyncMock(return_value='album/photo.png')) as save:
            result = await provider.generate_codex_image('draw')
        self.assertEqual(result, 'album/photo.png')
        self.assertEqual(steps, ['open', 'close', 'open', 'close'])
        save.assert_awaited_once()
        self.assertEqual(save.call_args.args[0], sample_image())

    async def test_timeout_closes_stream_without_saving_an_unfinished_image(self):
        import codex_image_gen as provider
        closed = []
        async def stream(*args, **kwargs):
            try:
                await asyncio.sleep(10)
                yield CodexAppServerEvent('completed')
            finally:
                closed.append(True)
        with patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': '.'}), \
                patch.object(provider, '_CODEX_SCRIPT', 'codex'), \
                patch.object(provider, 'image_command', return_value=['codex']), \
                patch.object(provider, 'stream_codex_app_server', stream), \
                patch.object(provider, 'CODEX_IMAGE_FIRST_ATTEMPT_TIMEOUT', 0.02), \
                patch.object(provider, 'CODEX_IMAGE_TIMEOUT', 0.15), \
                patch.object(provider, 'save_generated_image', new=AsyncMock()) as save:
            with self.assertRaises(TimeoutError):
                await provider.generate_codex_image('draw')
        self.assertEqual(closed, [True, True])
        save.assert_not_awaited()

    async def test_selfie_keeps_secondary_anchor_and_missing_photo_fails(self):
        import codex_image_gen as provider
        seen = []
        async def stream(command, **kwargs):
            seen.extend(kwargs['image_paths'])
            yield CodexAppServerEvent('image', image={
                'status': 'completed', 'result': base64.b64encode(sample_image()).decode()})
        with tempfile.TemporaryDirectory() as tmp:
            anchor = Path(tmp) / 'secondary.png'
            anchor.write_bytes(sample_image())
            with patch.object(image_gen, 'SECONDARY_REFERENCE_IMAGE_PATH', anchor), \
                    patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': tmp}), \
                    patch.object(provider, '_CODEX_SCRIPT', 'codex'), \
                    patch.object(provider, 'image_command', return_value=['codex']), \
                    patch.object(provider, 'stream_codex_app_server', stream), \
                    patch.object(provider, 'save_generated_image', new=AsyncMock(return_value='album/selfie.png')) as save:
                await provider.generate_codex_image('自拍', True, 'connor')
                self.assertEqual(seen, [str(anchor.resolve())])
                self.assertEqual(save.call_args.kwargs['reference_bytes'], sample_image())
                anchor.unlink()
                with self.assertRaises(FileNotFoundError):
                    await provider.generate_codex_image('自拍', True, 'connor')

    async def test_settings_persists_codex_route_without_an_api_key(self):
        from routes import settings
        with patch.dict(settings.SETTINGS, {}, clear=True), \
                patch.object(settings, 'save_settings'), \
                patch.object(settings.manager, 'broadcast', new=AsyncMock()):
            await settings.update_settings(settings.SettingsUpdate(image_gen_provider='codex'))
            self.assertEqual(settings.SETTINGS['image_gen_provider'], 'codex')

    async def test_switching_sources_preserves_existing_api_configuration(self):
        from routes import settings
        original = {'image_gen_base_url': 'https://example.invalid/v1',
                    'image_gen_api_key': 'test-key', 'image_gen_model': 'test-model'}
        with patch.dict(settings.SETTINGS, original, clear=True), \
                patch.object(settings, 'save_settings'), \
                patch.object(settings.manager, 'broadcast', new=AsyncMock()):
            for provider in ('codex', 'existing', 'codex'):
                await settings.update_settings(settings.SettingsUpdate(image_gen_provider=provider))
                self.assertEqual(settings.SETTINGS['image_gen_provider'], provider)
                self.assertEqual({key: settings.SETTINGS[key] for key in original}, original)

    async def test_protocol_returns_image_without_turning_it_into_chat_text(self):
        messages = _happy_messages()
        messages.insert(-1, {'method': 'error', 'params': {
            'willRetry': True, 'error': {'message': 'reconnecting'},
        }})
        messages.insert(-1, {'method': 'item/started', 'params': {'item': {
            'type': 'imageGeneration', 'id': 'img', 'status': 'in_progress',
        }}})
        messages.insert(-1, {'method': 'item/completed', 'params': {'item': {
            'type': 'imageGeneration', 'id': 'img', 'status': 'completed',
            'result': base64.b64encode(sample_image()).decode(), 'savedPath': None,
        }}})
        process = _FakeProcess(messages)
        events = [e async for e in stream_codex_app_server(
            ['codex'], env={}, cwd='.', model='test', prompt='draw',
            image_paths=[], reasoning_summary='none', image_results=True, spawn=AsyncMock(return_value=process))]
        images = [e for e in events if e.kind == 'image']
        self.assertEqual(len([e for e in events if e.kind == 'image_started']), 1)
        self.assertEqual(len(images), 1)
        self.assertEqual(base64.b64decode(images[0].image['result']), sample_image())

    async def test_selected_codex_keeps_named_references_and_never_falls_back(self):
        references = [{'name': name, 'path': f'{i}.png'} for i, name in enumerate(['Aion', 'Ithil', 'Connor'])]
        with patch.dict(image_gen.SETTINGS, {'image_gen_provider': 'codex'}, clear=True), \
                patch('image_gen._generate_codex_image', new=AsyncMock(return_value=None), create=True) as generate, \
                patch('image_gen.get_key', return_value='') as key:
            self.assertIsNone(await image_gen.generate_image('三人同框', references=references))
        generate.assert_awaited_once_with('三人同框', False, '', references=references)
        key.assert_not_called()

    async def test_codex_sends_all_named_photos_and_saves_image(self):
        import codex_image_gen as provider
        captured = {}
        async def stream(command, **kwargs):
            captured.update(kwargs, command=command)
            yield CodexAppServerEvent('image', image={
                'status': 'completed', 'result': base64.b64encode(sample_image()).decode()})
            yield CodexAppServerEvent('completed')
        with tempfile.TemporaryDirectory() as tmp:
            refs = []
            for i, name in enumerate(['Aion', 'Ithil', 'Connor']):
                path = Path(tmp) / f'{i}.png'
                path.write_bytes(sample_image())
                refs.append({'name': name, 'path': str(path)})
            with patch.object(provider, '_CODEX_SCRIPT', 'codex'), \
                    patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': tmp}), \
                    patch.object(provider, '_build_codex_chat_command', return_value=['node', 'codex.js', '-c', 'features.image_generation=false', 'app-server', '--stdio']), \
                    patch.object(provider, 'stream_codex_app_server', stream), \
                    patch.object(provider, 'save_generated_image', new=AsyncMock(return_value='album/picture.png')) as save:
                result = await provider.generate_codex_image('三人同框', references=refs)
            self.assertEqual(result, 'album/picture.png')
            self.assertEqual(captured['image_paths'], [r['path'] for r in refs])
            for i, ref in enumerate(refs, 1):
                self.assertIn(f'参考图 {i} 对应人物：{ref["name"]}', captured['prompt'])
            save.assert_awaited_once()
            self.assertEqual(save.call_args.args[0], sample_image())


class CodexGiftTests(unittest.IsolatedAsyncioTestCase):
    decision = {"givegift": True, "image_prompt": "a paper star", "message": "给你一颗星"}

    async def test_completed_image_keeps_gift_category_and_notifies(self):
        import codex_image_gen as provider
        import gift

        async def stream(*args, **kwargs):
            self.assertIn('a paper star', kwargs['prompt'])
            self.assertIn('不画真实人物', kwargs['prompt'])
            self.assertEqual(kwargs['image_paths'], [])
            yield CodexAppServerEvent('image', image={
                'status': 'completed', 'result': base64.b64encode(sample_image()).decode()})

        db = AsyncMock()
        context = MagicMock()
        context.__aenter__.return_value = db
        with (
            patch.dict(image_gen.SETTINGS, {'image_gen_provider': 'codex'}, clear=True),
            patch.object(provider, '_CODEX_SCRIPT', 'codex'),
            patch.object(provider, 'image_command', return_value=['codex']),
            patch.object(provider, '_build_codex_chat_environment', return_value={'CODEX_HOME': '.'}),
            patch.object(provider, 'stream_codex_app_server', stream),
            patch.object(provider, 'save_generated_image', AsyncMock(return_value='album/star.png')) as save,
            patch.object(gift, 'get_db', return_value=context),
            patch.object(gift.manager, 'broadcast', AsyncMock()) as broadcast,
            patch('system_logs._publish', AsyncMock()) as publish,
        ):
            await gift.send_gift_from_decision(self.decision, sender='connor')

        self.assertEqual(save.call_args.kwargs['kind'], 'gift')
        self.assertEqual(save.call_args.kwargs['actor'], 'connor')
        _, image_path, message, _, status, sender = db.execute.await_args.args[1]
        self.assertEqual((image_path, message, status, sender),
                         ('album/star.png', self.decision['message'], 'pending', 'connor'))
        db.commit.assert_awaited_once()
        self.assertEqual(broadcast.call_args.args[0]['type'], 'gift_pending')
        self.assertEqual(broadcast.call_args.args[0]['data']['image_path'], 'album/star.png')
        entry = publish.await_args.args[0]
        self.assertEqual(entry['model'], provider.CODEX_IMAGE_MODEL)
        self.assertEqual(entry['runtime_info']['environment']['agent_model'], 'gpt-6.3-astra')
        self.assertEqual(entry['runtime_info']['environment']['reasoning_effort'], 'medium')

    async def test_codex_image_agent_uses_astra_medium(self):
        import codex_image_gen as provider

        self.assertEqual(provider.CODEX_IMAGE_AGENT, 'gpt-6.3-astra')
        self.assertEqual(provider.CODEX_IMAGE_REASONING_EFFORT, 'medium')
        with patch.object(provider, '_CODEX_SCRIPT', 'codex.js'), \
                patch.object(provider, '_build_codex_chat_command', return_value=['node', 'codex.js', '-c', 'features.image_generation=false', 'app-server', '--stdio']) as build:
            cmd = provider.image_command('workspace')
        self.assertEqual(build.call_args.args[3], 'gpt-6.3-astra')
        self.assertIn('model_reasoning_effort="medium"', cmd)

    async def test_gift_follows_flowai_provider_setting(self):
        import gift

        db = AsyncMock()
        context = MagicMock()
        context.__aenter__.return_value = db
        with (
            patch.dict(image_gen.SETTINGS, {'image_gen_provider': 'flowai', 'flowai_image_model': 'seedream_5_0_flash'}, clear=True),
            patch('flowai_image_gen.generate_flowai_image', AsyncMock(return_value='album/flow_gift.png')) as flow,
            patch('codex_image_gen.generate_codex_image', AsyncMock()) as codex,
            patch.object(gift, 'get_db', return_value=context),
            patch.object(gift.manager, 'broadcast', AsyncMock()),
            patch('system_logs._publish', AsyncMock()) as publish,
        ):
            await gift.send_gift_from_decision(self.decision, sender='aion')

        codex.assert_not_awaited()
        flow.assert_awaited_once()
        self.assertEqual(flow.call_args.kwargs['kind'], 'gift')
        self.assertEqual(flow.call_args.kwargs['model'], 'seedream_5_0_flash')
        self.assertEqual(publish.await_args.args[0]['model'], 'flowai/seedream_5_0_flash')
        self.assertEqual(publish.await_args.args[0]['runtime_info']['provider'], 'flowai')

    async def test_gift_follows_gemini_default_when_existing_provider_blank(self):
        import gift
        from test_image_gen import FakeAsyncClient

        db = AsyncMock()
        context = MagicMock()
        context.__aenter__.return_value = db
        with (
            patch.dict(image_gen.SETTINGS, {'image_gen_provider': 'existing'}, clear=True),
            patch('image_gen.get_key', return_value='test-key'),
            patch('image_gen.httpx.AsyncClient', new=FakeAsyncClient),
            patch('image_gen.save_generated_image', AsyncMock(return_value='album/gemini_gift.png')) as save,
            patch('codex_image_gen.generate_codex_image', AsyncMock()) as codex,
            patch.object(gift, 'get_db', return_value=context),
            patch.object(gift.manager, 'broadcast', AsyncMock()),
            patch('system_logs._publish', AsyncMock()) as publish,
        ):
            await gift.send_gift_from_decision(self.decision, sender='aion')

        codex.assert_not_awaited()
        self.assertEqual(save.call_args.kwargs['kind'], 'gift')
        self.assertEqual(publish.await_args.args[0]['model'], image_gen.IMAGE_GEN_MODEL)
        self.assertEqual(publish.await_args.args[0]['runtime_info']['provider'], 'gemini')

    async def test_timeout_is_logged_without_creating_a_gift_or_exposing_details(self):
        import gift

        with (
            patch.dict(image_gen.SETTINGS, {'image_gen_provider': 'codex'}, clear=True),
            patch('codex_image_gen.generate_codex_image', AsyncMock(side_effect=TimeoutError('私人原始响应'))),
            patch.object(gift, 'get_db') as get_db,
            patch.object(gift.manager, 'broadcast', AsyncMock()) as broadcast,
            patch('system_logs._publish', AsyncMock()) as publish,
        ):
            await gift.send_gift_from_decision(self.decision)

        get_db.assert_not_called()
        broadcast.assert_not_awaited()
        entry = publish.await_args.args[0]
        self.assertEqual(entry['status'], 'error')
        self.assertIn('Codex 礼物生图等待超时', entry['error_text'])
        self.assertNotIn('私人原始响应', entry['error_text'])

    async def test_chat_tool_execution_records_real_image_generation_metadata(self):
        from routes import chat, chatroom

        async def fake_generate_success(*args, **kwargs):
            image_gen._update_image_gen_meta(
                provider='codex_image',
                model='codex/image-generation',
                api_interface='codex_cli_image',
                agent_model='gpt-6.3-astra',
                reasoning_effort='medium',
                response_model='mock-image-v2',
            )
            return 'album/out.png'

        async def fake_generate_failure(*args, **kwargs):
            image_gen._update_image_gen_meta(
                provider='gemini',
                model='gemini-3.1-flash-lite-image',
                api_interface='gemini_generateContent',
            )
            return None

        with (
            patch('image_gen.generate_chat_image', side_effect=fake_generate_success),
            patch.object(chat, 'update_tool_execution', AsyncMock()) as chat_update,
            patch.object(chat, '_save_private_message', AsyncMock()),
            patch.object(chat, 'export_conversation', AsyncMock()),
            patch.object(chat.manager, 'broadcast', AsyncMock()),
        ):
            await chat._do_image_gen('conv1', 'msg1', 'a cat', False, source_log_id='log1', call_id='call1')
        res = chat_update.await_args.kwargs['result']
        self.assertEqual(res['provider'], 'codex_image')
        self.assertEqual(res['model'], 'codex/image-generation')
        self.assertEqual(res['agent_model'], 'gpt-6.3-astra')
        self.assertEqual(res['reasoning_effort'], 'medium')
        self.assertEqual(res['response_model'], 'mock-image-v2')

        with (
            patch('image_gen.generate_chat_image', side_effect=fake_generate_failure),
            patch.object(chatroom, 'update_tool_execution', AsyncMock()) as room_update,
            patch.object(chatroom, '_save_msg', AsyncMock()),
        ):
            await chatroom._chatroom_image_gen('room1', 'connor', 'a dog', False, tool_log={'source_log_id': 'log2', 'call_id': 'call2'})
        extra = room_update.await_args.kwargs['extra']
        self.assertEqual(extra['image_generation']['provider'], 'gemini')
        self.assertEqual(extra['image_generation']['model'], 'gemini-3.1-flash-lite-image')


if __name__ == '__main__':
    unittest.main()
