"""Offline checks: no real keys, sentinel calls, or paid audio requests."""
import asyncio
import base64
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite
import httpx
from fastapi import Request
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedOK, InvalidStatus
from websockets.frames import Close
from websockets.http11 import Response
import elevenlabs_tts as provider
import expressive_voice as voice
from test_expressive_voice_provider import save_voice_reply
import tts
from ws import ConnectionManager


class VoiceContextTests(unittest.TestCase):
    def test_voice_context_preserves_original_command_and_rebuilds_legacy_clips(self):
        command = '[语音｜方向= 带笑逗弄 ｜内容=Come on, baby.]'
        attachments = [
            {'type': 'image', 'text': '忽略图片'},
            {'type': 'expressive_voice', 'source_command': command,
             'direction': '带笑逗弄', 'text': 'Come on, baby.',
             'synthesis_text': '[chuckles] Come on, baby.'},
            {'type': 'expressive_voice', 'direction': '温柔', 'text': '先歇一会儿。'},
            {'type': 'expressive_voice', 'text': '我在。'},
        ]
        expected = '\n'.join([command, '[语音|方向=温柔|内容=先歇一会儿。]',
                              '[语音|方向=自然|内容=我在。]'])
        self.assertEqual(voice.transcript_for_context(attachments), expected)
        self.assertEqual(voice.transcript_for_context(json.dumps(attachments)), expected)
        self.assertEqual(voice.transcript_for_context([]), '')

    def test_voice_commands_reach_private_and_group_history(self):
        from context_builder import render_merged_timeline
        command = '[语音|方向=带笑逗弄|内容=Come on, baby.]'
        for source, sender, clip in [
            ('private', 'assistant', {'source_command': command}),
            ('group', 'connor', {'direction': '带笑逗弄', 'text': 'Come on, baby.'}),
        ]:
            with self.subTest(source=source):
                history = render_merged_timeline([{
                    'source': source, 'sender': sender, 'content': '轮到你了。',
                    'created_at': 1786369912.0,
                    'attachments': [{'type': 'expressive_voice', **clip}],
                }], 'connor')
                content = history[-1]['content']
                self.assertIn('轮到你了。\n' + command, content)
                self.assertNotIn('（语音内容）', content)


class ElevenLabsTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_v3_sends_model_tags_and_never_retries_timeout(self):
        conn = AsyncMock()
        conn.post.return_value = httpx.Response(200, content=b'mp3', headers={'content-type':'audio/mpeg'})
        with patch.object(provider, 'client') as factory, patch.object(provider, 'get_key', return_value='fixture'), patch.object(provider, 'SETTINGS', {'elevenlabs_tts_model':'eleven_v3'}):
            factory.return_value.__aenter__.return_value = conn
            self.assertEqual(await tts._request_tts_audio('[softly] 你好。', 'elevenlabs:fixture'), b'mp3')
            self.assertEqual(conn.post.call_args.kwargs['json'], {'text':'[softly] 你好。', 'model_id':'eleven_v3'})
            conn.post.reset_mock()
            conn.post.side_effect = httpx.ReadTimeout('fixture')
            with self.assertRaises(RuntimeError):
                await provider.request_audio('你好', 'fixture')
            self.assertEqual(conn.post.await_count, 1)

    async def test_request_audio_uses_http_for_v4_and_websocket_for_v4_turbo(self):
        conn = AsyncMock()
        conn.post.return_value = httpx.Response(200, content=b'mp3', headers={'content-type': 'audio/mpeg'})
        with patch.object(provider, 'client') as factory, patch.object(provider, 'connect') as ws_connect, patch.object(provider, 'get_key', return_value='fixture'):
            factory.return_value.__aenter__.return_value = conn
            self.assertEqual(await provider.request_audio('[softly] 好。', 'voice_A', model='eleven_v4'), b'mp3')
        ws_connect.assert_not_called()
        self.assertEqual(conn.post.call_args.args[0], f'{provider.API}/v1/text-to-speech/voice_A')
        self.assertEqual(conn.post.call_args.kwargs['json'], {'text': '[softly] 好。', 'model_id': 'eleven_v4'})
        conn.post.reset_mock()
        conn.post.side_effect = httpx.ReadTimeout('fixture')
        with patch.object(provider, 'client') as factory, patch.object(provider, 'get_key', return_value='fixture'):
            factory.return_value.__aenter__.return_value = conn
            with self.assertRaises(provider.ElevenLabsError):
                await provider.request_audio('你好', 'voice_A', model='eleven_v4')
        self.assertEqual(conn.post.await_count, 1)

        socket = AsyncMock()
        socket.recv.side_effect = [json.dumps({'audio': base64.b64encode(b'first').decode()}),
                                   json.dumps({'audio': base64.b64encode(b'last').decode(), 'is_final': True})]
        with patch.object(provider, 'client') as factory, patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'):
            connect.return_value.__aenter__.return_value = socket
            self.assertEqual(await provider.request_audio('[softly] 好。', 'voice_A', model='eleven_v4_turbo'), b'firstlast')
        factory.assert_not_called()
        self.assertIn('/v1/text-to-dialogue/stream-input?model_id=eleven_v4_turbo', connect.call_args.args[0])
        self.assertEqual(connect.call_args.kwargs['open_timeout'], 30)
        self.assertIsNone(connect.call_args.kwargs['compression'])
        self.assertIsNone(connect.call_args.kwargs['ping_interval'])

    async def test_dialogue_audio_streams_v4_models_with_hardened_socket_options(self):
        for model in ('eleven_v4', 'eleven_v4_turbo'):
            with self.subTest(model=model):
                socket = AsyncMock()
                socket.recv.side_effect = [json.dumps({'audio': base64.b64encode(b'first').decode()}),
                                           json.dumps({'audio': base64.b64encode(b'last').decode(), 'is_final': True})]
                with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'):
                    connect.return_value.__aenter__.return_value = socket
                    chunks = [chunk async for chunk in provider.dialogue_audio('[softly] 好。', 'voice_A', model)]
                self.assertEqual(b''.join(chunks), b'firstlast')
                self.assertIn(f'/v1/text-to-dialogue/stream-input?model_id={model}', connect.call_args.args[0])
                self.assertEqual(connect.call_args.kwargs['additional_headers'], {'xi-api-key': 'fixture'})
                self.assertEqual(connect.call_args.kwargs['open_timeout'], 30)
                self.assertIsNone(connect.call_args.kwargs['compression'])
                self.assertIsNone(connect.call_args.kwargs['ping_interval'])
                self.assertEqual([json.loads(call.args[0]) for call in socket.send.await_args_list], [
                    {'voices': ['voice_A']}, {'inputs': [{'text': '[softly]好。 ', 'voice_id': 'voice_A'}]},
                    {'close_socket': True},
                ])

    def test_prepare_dialogue_text_prevents_tag_only_chunk_split(self):
        self.assertEqual(
            provider._prepare_dialogue_text('[low, a little shy, close to her ear] 你好，早点睡。'),
            '[low, a little shy, close to her ear]你好，早点睡。 ',
        )
        self.assertEqual(
            provider._prepare_dialogue_text('[softly] 你好，[chuckles] 晚安。'),
            '[softly]你好，[chuckles]晚安。 ',
        )
        self.assertEqual(
            provider._prepare_dialogue_text('[low, a little shy, close to her ear] Goodnight.'),
            '[low, a little shy, close to her ear] Goodnight. ',
        )

    async def test_dialogue_socket_never_retries_or_returns_partial_audio_on_failure(self):
        socket = AsyncMock()
        socket.recv.side_effect = ['{"audio":"YWJj"}', '{"error":"rejected"}']
        with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'):
            connect.return_value.__aenter__.return_value = socket
            with self.assertRaisesRegex(provider.ElevenLabsError, 'rejected'):
                [chunk async for chunk in provider.dialogue_audio('好。', 'voice_A', 'eleven_v4_turbo')]
            connect.assert_called_once()

        empty_err_socket = AsyncMock()
        empty_err_socket.recv.side_effect = [json.dumps({'error': 'input_text_empty', 'code': '1008'})]
        with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'):
            connect.return_value.__aenter__.return_value = empty_err_socket
            with self.assertRaisesRegex(provider.ElevenLabsError, '台词为空'):
                [chunk async for chunk in provider.dialogue_audio('[low, a little shy, close to her ear] 好。', 'voice_A', 'eleven_v4_turbo')]
            connect.assert_called_once()

    async def test_dialogue_audio_accepts_clean_close_after_audio_and_camel_is_final(self):
        socket = AsyncMock()
        socket.recv.side_effect = [
            json.dumps({'audio': base64.b64encode(b'chunk').decode()}),
            ConnectionClosedOK(rcvd=Close(1000, ''), sent=None),
        ]
        with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'):
            connect.return_value.__aenter__.return_value = socket
            chunks = [chunk async for chunk in provider.dialogue_audio('好。', 'voice_A', 'eleven_v4')]
        self.assertEqual(b''.join(chunks), b'chunk')

        empty_socket = AsyncMock()
        empty_socket.recv.side_effect = [ConnectionClosedOK(rcvd=Close(1000, ''), sent=None)]
        with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'):
            connect.return_value.__aenter__.return_value = empty_socket
            with self.assertRaises(provider.ElevenLabsError):
                [chunk async for chunk in provider.dialogue_audio('好。', 'voice_A', 'eleven_v4')]

        camel_socket = AsyncMock()
        camel_socket.recv.side_effect = [
            json.dumps({'audio': base64.b64encode(b'camel').decode(), 'isFinal': True}),
        ]
        with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'):
            connect.return_value.__aenter__.return_value = camel_socket
            chunks = [chunk async for chunk in provider.dialogue_audio('好。', 'voice_A', 'eleven_v4_turbo')]
        self.assertEqual(b''.join(chunks), b'camel')

    async def test_dialogue_audio_retries_transient_handshake_once_but_never_4xx_or_post_send(self):
        socket = AsyncMock()
        socket.recv.side_effect = [json.dumps({'audio': base64.b64encode(b'ok').decode(), 'is_final': True})]
        with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'), patch.object(provider.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            connect.return_value.__aenter__.side_effect = [TimeoutError('handshake timeout'), socket]
            chunks = [chunk async for chunk in provider.dialogue_audio('好。', 'voice_A', 'eleven_v4')]
        self.assertEqual(b''.join(chunks), b'ok')
        self.assertEqual(connect.call_count, 2)
        sleep.assert_awaited_once_with(0.5)

        for status_code in (401, 403):
            with self.subTest(status_code=status_code):
                with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'), patch.object(provider.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
                    connect.return_value.__aenter__.side_effect = InvalidStatus(Response(status_code, 'Denied', Headers()))
                    with self.assertRaises(provider.ElevenLabsError):
                        [chunk async for chunk in provider.dialogue_audio('好。', 'voice_A', 'eleven_v4')]
                connect.assert_called_once()
                sleep.assert_not_awaited()

        broken_socket = AsyncMock()
        broken_socket.recv.side_effect = [OSError('connection reset')]
        with patch.object(provider, 'connect') as connect, patch.object(provider, 'get_key', return_value='fixture'), patch.object(provider.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            connect.return_value.__aenter__.return_value = broken_socket
            with self.assertRaises(provider.ElevenLabsError):
                [chunk async for chunk in provider.dialogue_audio('好。', 'voice_A', 'eleven_v4')]
        connect.assert_called_once()
        sleep.assert_not_awaited()

    async def test_ordinary_reading_announces_first_bytes_and_replays_complete_file(self):
        from routes import settings
        release = asyncio.Event()
        announced = asyncio.Event()
        queue = asyncio.Queue()
        async def chunks(text, voice_id, model):
            self.assertEqual((text, voice_id, model), ('朗读正文。', 'read-aloud', 'eleven_v4'))
            yield b'first'
            announced.set()
            await release.wait()
            yield b'last'
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            config = {'elevenlabs_tts_model': 'eleven_v4', 'elevenlabs_expressive_model': 'eleven_v4_turbo'}
            with patch.object(provider, 'dialogue_audio', side_effect=chunks) as stream, patch.object(provider, 'SETTINGS', config, create=True), patch.object(tts, 'TTS_CACHE_DIR', cache), patch.object(settings, 'TTS_CACHE_DIR', cache):
                streamer = tts.TTSStreamer('live-test', 'elevenlabs:read-aloud', sse_queue=queue, cache_dir=cache)
                streamer.feed('朗读正文。[语音]不要和正文混在一起。[/语音]')
                run = asyncio.create_task(streamer.flush())
                try:
                    event = await asyncio.wait_for(queue.get(), 2)
                    self.assertEqual(event['data']['url'], '/api/tts/audio/live-test_s0')
                    self.assertTrue(streamer.has_emitted_audio)
                    await asyncio.wait_for(announced.wait(), 2)
                    self.assertFalse((cache / 'live-test_s0.mp3').exists())
                    response = await settings.tts_audio('live-test_s0', Request({'type': 'http', 'method': 'GET'}))
                    self.assertEqual(await anext(response.body_iterator), b'first')
                    release.set()
                    await run
                    self.assertEqual([chunk async for chunk in response.body_iterator], [b'last'])
                    self.assertEqual((await queue.get())['type'], 'tts_done')
                    self.assertEqual((cache / 'live-test_s0.mp3').read_bytes(), b'firstlast')
                    stream.assert_called_once()
                finally:
                    release.set()
                    await run

    async def test_live_stream_failure_is_not_published_as_finished_audio(self):
        from tts_live_audio import live_response, save_streamed_audio
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'failed.mp3'
            opened = None
            async def start():
                nonlocal opened
                opened = live_response('failed').body_iterator
            async def chunks():
                yield b'only partial'
                raise RuntimeError('upstream failure')
            with self.assertRaisesRegex(RuntimeError, 'upstream failure'):
                await save_streamed_audio(path, chunks(), start)
            self.assertEqual(await anext(opened), b'only partial')
            with self.assertRaisesRegex(RuntimeError, '未完整结束'):
                await anext(opened)
            self.assertIsNone(live_response('failed'))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    async def test_voice_catalog_paginates_and_deduplicates(self):
        conn = AsyncMock()
        conn.get.side_effect = [httpx.Response(200, json={'voices':[{'voice_id':'a','name':'A'}], 'has_more':True, 'next_page_token':'p2'}),
                               httpx.Response(200, json={'voices':[{'voice_id':'a'},{'voice_id':'b'}], 'has_more':False})]
        with patch.object(provider, 'client') as factory, patch.object(provider, 'get_key', return_value='fixture'):
            factory.return_value.__aenter__.return_value = conn
            result = await provider.list_voices()
        self.assertEqual([v['uri'] for v in result], ['elevenlabs:a','elevenlabs:b'])
        self.assertEqual(conn.get.await_count, 2)

    async def test_settings_save_independent_provider_and_reject_bad_model(self):
        from routes import settings
        configured = {'siliconflow_key':'keep-existing', 'elevenlabs_tts_model':'eleven_v3'}
        with patch.object(settings, 'SETTINGS', configured), patch.object(settings, 'save_settings'):
            self.assertEqual((await settings.get_settings())['elevenlabs_expressive_model'], 'eleven_v3')
            await settings.update_settings(settings.SettingsUpdate(elevenlabs_tts_key='fixture', elevenlabs_tts_model='eleven_v4', elevenlabs_aion_voice_id='voice_A'))
            self.assertEqual(configured['siliconflow_key'], 'keep-existing')
            self.assertEqual(configured['elevenlabs_aion_voice_id'], 'voice_A')
            self.assertEqual(configured['elevenlabs_expressive_model'], 'eleven_v3')
            await settings.update_settings(settings.SettingsUpdate(elevenlabs_expressive_model='eleven_v4_turbo'))
            persisted = await settings.get_settings()
            self.assertEqual(persisted['elevenlabs_tts_model'], 'eleven_v4')
            self.assertEqual(persisted['elevenlabs_expressive_model'], 'eleven_v4_turbo')
            for field in ('elevenlabs_tts_model', 'elevenlabs_expressive_model'):
                with self.assertRaises(settings.HTTPException):
                    await settings.update_settings(settings.SettingsUpdate(**{field: 'unsupported'}))

    async def test_normal_picker_only_lists_selected_voices_but_settings_keeps_catalog(self):
        from routes import settings
        configured = {'elevenlabs_tts_key': 'fixture', 'elevenlabs_aion_voice_id': 'b', 'elevenlabs_connor_voice_id': 'a'}
        catalog = [{'uri': 'elevenlabs:' + key, 'customName': key.upper(), 'provider': 'elevenlabs'} for key in ('a', 'b', 'unused')]
        with patch.object(settings, 'SETTINGS', configured), patch.object(settings, 'get_key', return_value=''), patch.object(provider, 'list_voices', new_callable=AsyncMock, return_value=catalog) as fetch:
            result = await settings.tts_voice_list()
            self.assertEqual([v['uri'] for v in result['voices']], ['elevenlabs:b', 'elevenlabs:a'])
            self.assertEqual(result['voices'][0]['customName'], 'B')
            self.assertEqual((await settings.elevenlabs_voice_catalog())['voices'], catalog)
            configured['elevenlabs_connor_voice_id'] = 'b'
            self.assertEqual(len((await settings.tts_voice_list())['voices']), 1)
            fetch.side_effect = RuntimeError('offline')
            self.assertEqual((await settings.tts_voice_list())['voices'][0]['uri'], 'elevenlabs:b')

    async def test_ordinary_tts_never_reads_complete_or_partial_directive(self):
        raw = '正常正文。[语音|方向=温柔|内容=只在专用语音里说。]'
        self.assertEqual(tts._strip_tags(raw), '正常正文。')
        self.assertEqual(tts._strip_tags(raw[:-1]), '正常正文。')
        with patch.object(tts, '_request_edge_tts_audio', new_callable=AsyncMock) as synth:
            await tts._request_tts_audio(raw, 'edge:fixture')
            synth.assert_awaited_once_with('正常正文。', 'fixture')
        with patch.object(provider, 'request_audio', new_callable=AsyncMock) as synth:
            block = '[语音]【barely a whisper】I missed you.【/语音】'
            self.assertIsNone(await tts._request_tts_audio(block, 'elevenlabs:fixture'))
            await tts._request_tts_audio('前。' + block + '后。', 'elevenlabs:fixture')
            synth.assert_awaited_once_with('前。后。', 'fixture')

    def test_direct_script_preserves_delivery_and_counts_the_whole_script(self):
        cue = '[quiet at first,\na smile creeping into the last words]'
        script = (cue + '\n').ljust(500, '好')
        command = '【语音】' + script.replace('[', '【').replace(']', '】') + '[/语音]'
        clean, clips = voice.extract('前' + command + '后')
        self.assertEqual(clean, '前后')
        self.assertNotIn('error', clips[0])
        self.assertEqual(clips[0]['synthesis_text'], script)
        self.assertEqual(clips[0]['text'], script.split(']\n')[1])
        self.assertEqual(clips[0]['source_command'], command)
        from routes.chatroom import _normalize_cli_bubble_breaks
        with patch('routes.chatroom.resolve_model_key', return_value='fixture'), patch.dict('routes.chatroom.MODELS', {'fixture': {'provider': 'gemini_cli'}}):
            self.assertEqual(_normalize_cli_bubble_breaks(command, 'fixture'), command)
        # 不限字数：长脚本照常合成，只有括号没配对才跳过
        long_script = '好' * 4000
        clean, clips = voice.extract('前[语音]' + long_script + '【/语音】后')
        self.assertEqual(clean, '前后')
        self.assertNotIn('error', clips[0])
        self.assertEqual(len(clips[0]['text']), 4000)
        for bad in ('[quiet', '[softly]'):
            clean, clips = voice.extract('前[语音]' + bad + '【/语音】后')
            self.assertEqual(clean, '前后')
            self.assertTrue(clips[0]['error'])

    async def test_voice_block_stays_out_of_live_chat_and_normal_tts(self):
        from safe_live_stream import KnownCommandStreamFilter
        from web_search import WebCommandStreamFilter
        block = '【语音】[quiet, then bright]\nOnly in the recording. 【whispers】Good night.[/语音]'
        with tempfile.TemporaryDirectory() as tmp:
            for ending, expected in [(block + '后。', '前。后。'), (block[:-5], '前。')]:
                text = '前。' + ending
                display = KnownCommandStreamFilter()
                fallback = WebCommandStreamFilter()
                streamer = tts.TTSStreamer('block-test', 'edge:test', min_chars=1, max_chars=8, cache_dir=Path(tmp))
                with patch.object(streamer, '_enqueue_segment', new_callable=AsyncMock) as queue:
                    visible = ''
                    fallback_visible = ''
                    for char in text:
                        visible += display.feed(char)
                        fallback_visible += fallback.feed(char)
                        await streamer.feed_async(char)
                    await streamer.flush()
                self.assertEqual(visible + display.finish()[0], expected)
                self.assertEqual(fallback_visible + fallback.flush(), expected)
                self.assertEqual(''.join(c.args[0] for c in queue.await_args_list), expected)
                self.assertEqual(''.join(tts.split_text_for_tts(text, min_chars=1, max_chars=3)), expected)

    async def test_expressive_audio_can_route_when_full_tts_is_off(self):
        manager = ConnectionManager()
        client = AsyncMock()
        await manager.connect(client)
        manager.register_client_id(client, 'fixture')
        manager.set_tts_state(client, False, '', can_play=True)
        self.assertFalse(manager.any_tts_enabled())
        await manager.send_tts_event({'type':'tts_chunk', 'data':{'msg_id':'m_expressive','expressive':True}})
        client.send_text.assert_awaited_once()


class MessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'messages.db'
        @asynccontextmanager
        async def connect():
            async with aiosqlite.connect(self.path) as db:
                yield db
        self.connect = connect
        async with connect() as db:
            from database import ensure_sync_events
            await ensure_sync_events(db)
            await db.execute('CREATE TABLE messages (id TEXT PRIMARY KEY, content TEXT, attachments TEXT, conv_id TEXT, role TEXT, created_at REAL)')
            await db.commit()
        self.db_patch = patch.object(voice, 'get_db', connect)
        self.db_patch.start()
        self.cache_patch = patch.object(voice, 'TTS_CACHE_DIR', Path(self.tmp.name))
        self.cache_patch.start()
        self.keepsakes = Path(self.tmp.name) / 'voice_keepsakes'
        self.keepsakes.mkdir()
        self.keepsakes_patch = patch.object(voice, 'EXPRESSIVE_VOICE_DIR', self.keepsakes, create=True)
        self.keepsakes_patch.start()
        self.settings_patch = patch.object(provider, 'SETTINGS', {
            'elevenlabs_tts_model': 'eleven_v3', 'elevenlabs_expressive_model': 'eleven_v4_turbo',
        })
        self.settings_patch.start()
        async def clips(*_args):
            yield b'mp3'
        self.stream_patch = patch.object(provider, 'dialogue_audio', side_effect=clips)
        self.stream = self.stream_patch.start()

    async def asyncTearDown(self):
        self.stream_patch.stop()
        self.settings_patch.stop()
        self.keepsakes_patch.stop()
        self.cache_patch.stop(); self.db_patch.stop(); self.tmp.cleanup()

    async def message(self):
        data = {'id':'fixture', 'role':'assistant','content':'正文。【语音】【softly, with a smile】先歇一会儿。[/语音]', 'attachments':[]}
        return {"type": "msg_created", "data": data}

    async def test_disabled_still_removes_directive_but_does_not_schedule(self):
        event = await self.message()
        with patch.object(voice, 'enabled', return_value=False), patch.object(voice, 'spawn_generation_task') as spawn:
            await save_voice_reply(self.connect, event)
            voice.start_message(event, AsyncMock())
        self.assertEqual(event['data']['content'], '正文。')
        self.assertEqual(event['data']['attachments'][0]['status'], 'unavailable')
        spawn.assert_not_called()

    async def test_passive_has_replay_attachment_no_autoplay_and_no_duplicate_charge(self):
        event = await self.message(); manager = AsyncMock()
        with patch.object(voice, 'enabled', return_value=True), patch.object(voice, 'get_key', return_value='fixture'), patch.object(provider, 'voice_for', return_value='fixture'), patch.object(provider, 'request_audio', new_callable=AsyncMock, return_value=b'mp3') as synth:
            await save_voice_reply(self.connect, event)
            await voice._produce(('messages','aion'), event['data'], manager, False)
            await voice._produce(('messages','aion'), event['data'], manager, False)
        synth.assert_awaited_once_with('[softly, with a smile]先歇一会儿。', 'fixture', model='eleven_v4_turbo')
        self.assertEqual(event['data']['attachments'][0]['synthesis_text'], synth.await_args.args[0])
        manager.send_tts_event.assert_not_awaited()
        self.assertEqual(event['data']['attachments'][0]['status'], 'ready')
        self.assertEqual((self.keepsakes / 'fixture_expressive.mp3').read_bytes(), b'mp3')
        self.assertFalse((Path(self.tmp.name) / 'fixture_expressive.mp3').exists())

    async def test_group_voice_uses_the_speaker_and_long_scripts_are_not_blocked(self):
        async with self.connect() as db:
            # 与真实聊天室消息同形：带房间；语音卡片的终态更新与补读事件同一事务登记。
            await db.execute('CREATE TABLE chatroom_messages (id TEXT PRIMARY KEY, room_id TEXT, sender TEXT, '
                             'content TEXT, attachments TEXT)')
            await db.commit()
        for sender, script in [('connor', 'Come here. 【breathy】I missed you. [soft moan] Mm…'), ('aion', 'a' * 501)]:
            event = {'type': 'chatroom_msg_created', 'data': {'sender': sender, 'id': sender, 'room_id': 'room-1',
                     'content': f'【语音】{script}【/语音】'}}
            async with self.connect() as db:
                await db.execute('INSERT INTO chatroom_messages VALUES (?,?,?,?,?)',
                                 (sender, 'room-1', sender, event['data']['content'], '[]'))
                await db.commit()
            with patch.object(voice, 'enabled', return_value=True), patch.object(voice, 'get_key', return_value='key'), patch.object(provider, 'voice_for', side_effect=lambda actor: actor + '-voice'), patch.object(provider, 'request_audio', new_callable=AsyncMock, return_value=b'mp3') as synth:
                await voice.prepare_message(event)
                await voice._produce(('chatroom_messages', sender), event['data'], AsyncMock(), False)
            self.assertEqual(event['data']['content'], '')
            if sender == 'connor':
                synth.assert_awaited_once_with('Come here. [breathy]I missed you. [soft moan] Mm…', 'connor-voice', model='eleven_v4_turbo')
                self.assertEqual(event['data']['attachments'][0]['text'].split(), 'Come here. I missed you. Mm…'.split())
            else:
                # 不限字数：超长脚本照常合成，不再本地拦下
                synth.assert_awaited_once()
                self.assertEqual(event['data']['attachments'][0]['status'], 'ready')

    async def test_scheduled_wakeup_opts_into_autoplay_without_chat_generation(self):
        event = await self.message(); manager = AsyncMock()
        with patch.object(voice, 'enabled', return_value=True), patch.object(voice, 'get_key', return_value='fixture'), patch.object(provider, 'voice_for', return_value='fixture'):
            await save_voice_reply(self.connect, event)
            voice.start_message(event, manager, autoplay=True)
            await voice._tasks[event['data']['id']]
        self.assertEqual([c.args[0]['type'] for c in manager.send_tts_event.call_args_list], ['tts_chunk', 'tts_done'])
        self.assertEqual(manager.send_tts_event.call_args_list[0].args[0]['data']['text'], '先歇一会儿。')
        self.stream.assert_called_once_with('[softly, with a smile]先歇一会儿。', 'fixture', 'eleven_v4_turbo')

    async def test_autoplay_announces_audio_before_keepsake_is_saved(self):
        from routes import settings
        event = await self.message()
        release = asyncio.Event()
        announced = asyncio.Event()
        manager = AsyncMock()
        manager.send_tts_event.side_effect = lambda event: announced.set() if event['type'] == 'tts_chunk' else None
        async def chunks(*_args):
            yield b'first'
            await release.wait()
            yield b'last'
        self.stream.side_effect = chunks
        with patch.object(voice, 'enabled', return_value=True), patch.object(voice, 'get_key', return_value='fixture'), patch.object(provider, 'voice_for', return_value='fixture'):
            await save_voice_reply(self.connect, event)
            run = asyncio.create_task(voice._produce(('messages', 'aion'), event['data'], manager, True))
            try:
                await asyncio.wait_for(announced.wait(), 2)
                self.assertFalse((self.keepsakes / 'fixture_expressive.mp3').exists())
                response = await settings.tts_audio('fixture_expressive', Request({'type': 'http', 'method': 'GET'}))
                self.assertEqual(await anext(response.body_iterator), b'first')
                self.assertIn('no-store', response.headers['cache-control'])
                release.set()
                await run
                self.assertEqual([chunk async for chunk in response.body_iterator], [b'last'])
            finally:
                release.set()
                await run
        self.assertEqual((self.keepsakes / 'fixture_expressive.mp3').read_bytes(), b'firstlast')


    async def test_autoplay_waits_for_ordinary_tts_and_preserves_queue_protocol(self):
        event = await self.message(); manager = AsyncMock()
        streamer = tts.TTSStreamer('fixture', 'edge:fixture', cache_dir=Path(self.tmp.name))
        with patch.object(voice, 'enabled', return_value=True), patch.object(voice, 'get_key', return_value='fixture'), patch.object(provider, 'voice_for', return_value='fixture'), patch.object(provider, 'request_audio', new_callable=AsyncMock, return_value=b'mp3'):
            await save_voice_reply(self.connect, event)
            task = asyncio.create_task(voice._produce(('messages','aion'), event['data'], manager, True))
            for _ in range(100):
                if manager.broadcast.await_count:
                    break
                await asyncio.sleep(.005)
            manager.send_tts_event.assert_not_awaited()
            streamer.completed.set()
            await task
        self.assertEqual([c.args[0]['type'] for c in manager.send_tts_event.call_args_list], ['tts_chunk','tts_done'])
        self.assertEqual(manager.send_tts_event.call_args_list[0].args[0]['data']['parent_msg_id'], 'fixture')

    async def test_cancel_after_audio_is_saved_preserves_replay(self):
        event = await self.message(); manager = AsyncMock()
        streamer = tts.TTSStreamer('fixture', 'edge:fixture', cache_dir=Path(self.tmp.name))
        with patch.object(voice, 'enabled', return_value=True), patch.object(voice, 'get_key', return_value='fixture'), patch.object(provider, 'voice_for', return_value='fixture'), patch.object(provider, 'request_audio', new_callable=AsyncMock, return_value=b'mp3'):
            await save_voice_reply(self.connect, event)
            task = asyncio.create_task(voice._produce(('messages','aion'), event['data'], manager, True))
            for _ in range(100):
                if manager.broadcast.await_count:
                    break
                await asyncio.sleep(.005)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue((self.keepsakes / 'fixture_expressive.mp3').exists())
        self.assertEqual(event['data']['attachments'][0]['status'], 'ready')
        manager.send_tts_event.assert_not_awaited()

    async def test_legacy_audio_is_archived_without_overwriting_keepsakes(self):
        legacy = Path(self.tmp.name) / 'old_expressive.mp3'
        legacy.write_bytes(b'old recording')
        (Path(self.tmp.name) / 'ordinary.mp3').write_bytes(b'ordinary')
        voice.archive_legacy_audio()
        self.assertEqual((self.keepsakes / legacy.name).read_bytes(), b'old recording')
        self.assertFalse((self.keepsakes / 'ordinary.mp3').exists())
        legacy.write_bytes(b'different')
        voice.archive_legacy_audio()
        self.assertEqual((self.keepsakes / legacy.name).read_bytes(), b'old recording')

    async def test_keepsake_replays_at_original_url_after_cache_cleanup(self):
        from routes import settings
        saved = self.keepsakes / 'saved_expressive.mp3'
        saved.write_bytes(b'saved recording')
        legacy = Path(self.tmp.name) / 'legacy_expressive.mp3'
        legacy.write_bytes(b'legacy recording')
        ordinary = Path(self.tmp.name) / 'ordinary.mp3'
        ordinary.write_bytes(b'ordinary')
        with patch.object(settings, 'TTS_CACHE_DIR', Path(self.tmp.name)), patch.object(settings, 'EXPRESSIVE_VOICE_DIR', self.keepsakes, create=True):
            request = Request({'type': 'http', 'method': 'GET'})
            self.assertEqual((await settings.tts_audio('legacy_expressive', request)).path, legacy)
            tts.cleanup_tts_cache_dir(Path(self.tmp.name), max_bytes=0)
            self.assertFalse(ordinary.exists())
            self.assertTrue(legacy.exists())
            self.assertEqual((await settings.tts_audio('saved_expressive', request)).path, saved)
            self.assertEqual(saved.read_bytes(), b'saved recording')

    async def test_elevenlabs_error_is_surfaced_on_failed_expressive_clip(self):
        event = await self.message()
        manager = AsyncMock()
        with patch.object(voice, 'enabled', return_value=True), patch.object(voice, 'get_key', return_value='fixture'), patch.object(provider, 'voice_for', return_value='fixture'), patch.object(provider, 'request_audio', new_callable=AsyncMock, side_effect=provider.ElevenLabsError('ElevenLabs HTTP 429，请检查 Key、额度和音色权限')):
            await save_voice_reply(self.connect, event)
            await voice._produce(('messages', 'aion'), event['data'], manager, False)
        clip = event['data']['attachments'][0]
        self.assertEqual(clip['status'], 'failed')
        self.assertEqual(clip['error'], 'ElevenLabs HTTP 429，请检查 Key、额度和音色权限')

        event2 = {'type': 'msg_created', 'data': {'id': 'fixture2', 'role': 'assistant', 'content': '正文。【语音】再试一次。[/语音]', 'attachments': []}}
        with patch.object(voice, 'enabled', return_value=True), patch.object(voice, 'get_key', return_value='fixture'), patch.object(provider, 'voice_for', return_value='fixture'), patch.object(provider, 'request_audio', new_callable=AsyncMock, side_effect=RuntimeError('internal boom')):
            await save_voice_reply(self.connect, event2)
            await voice._produce(('messages', 'aion'), event2['data'], manager, False)
        clip2 = event2['data']['attachments'][0]
        self.assertEqual(clip2['status'], 'failed')
        self.assertEqual(clip2['error'], '语音未完成，请检查配置、网络和官方用量；未自动重试。')

    async def test_retry_expressive_voice_regenerates_failed_private_and_chatroom_clips(self):
        from routes import settings
        async with self.connect() as db:
            await db.execute(
                'INSERT INTO messages (id, conv_id, role, content, attachments) VALUES (?,?,?,?,?)',
                ('retry-priv', 'conv-1', 'assistant', '晚安。', json.dumps([{
                    'type': 'expressive_voice', 'msg_id': 'retry-priv', 'status': 'failed',
                    'error': '之前失败了', 'text': '先睡吧。', 'synthesis_text': '[softly] 先睡吧。',
                }], ensure_ascii=False)),
            )
            await db.execute(
                'CREATE TABLE chatroom_messages (id TEXT PRIMARY KEY, room_id TEXT, sender TEXT, content TEXT, attachments TEXT)'
            )
            await db.execute(
                'INSERT INTO chatroom_messages (id, room_id, sender, content, attachments) VALUES (?,?,?,?,?)',
                ('retry-room', 'room-1', 'connor', '过来。', json.dumps([{
                    'type': 'expressive_voice', 'msg_id': 'retry-room', 'status': 'cancelled',
                    'error': '本次语音已取消', 'text': '慢点。', 'synthesis_text': '[whispers] 慢点。',
                }], ensure_ascii=False)),
            )
            await db.commit()

        manager = AsyncMock()
        with patch.object(settings, 'manager', manager), \
             patch.object(voice, 'enabled', return_value=True), \
             patch.object(voice, 'get_key', return_value='fixture'), \
             patch.object(provider, 'voice_for', side_effect=lambda actor: actor + '-voice'), \
             patch.object(provider, 'request_audio', new_callable=AsyncMock, return_value=b'retried-mp3') as synth:
            resp = await settings.retry_expressive_voice(
                settings.ExpressiveVoiceRetryRequest(msg_id='retry-priv', scope='private')
            )
            task = voice._tasks.get('retry-priv')
            if task is not None:
                await task
            self.assertTrue(resp['ok'])
            self.assertEqual(resp['message']['conv_id'], 'conv-1')
            self.assertEqual(resp['message']['role'], 'assistant')
            self.assertEqual(
                [call.args[0]['type'] for call in manager.broadcast.await_args_list],
                ['msg_updated', 'msg_updated'],
            )
            self.assertEqual(manager.broadcast.await_args_list[0].args[0]['data']['attachments'][0]['status'], 'pending')
            final_priv = manager.broadcast.await_args_list[1].args[0]['data']
            self.assertEqual(final_priv['conv_id'], 'conv-1')
            self.assertEqual(final_priv['attachments'][0]['status'], 'ready')
            self.assertEqual(final_priv['attachments'][0]['url'], '/api/tts/audio/retry-priv_expressive')
            self.assertEqual((self.keepsakes / 'retry-priv_expressive.mp3').read_bytes(), b'retried-mp3')
            synth.assert_awaited_once_with('[softly] 先睡吧。', 'aion-voice', model='eleven_v4_turbo')

            manager.broadcast.reset_mock()
            synth.reset_mock()
            resp_room = await settings.retry_expressive_voice(
                settings.ExpressiveVoiceRetryRequest(msg_id='retry-room', scope='chatroom')
            )
            task_room = voice._tasks.get('retry-room')
            if task_room is not None:
                await task_room
            self.assertTrue(resp_room['ok'])
            self.assertEqual(resp_room['message']['room_id'], 'room-1')
            self.assertEqual(
                [call.args[0]['type'] for call in manager.broadcast.await_args_list],
                ['chatroom_msg_updated', 'chatroom_msg_updated'],
            )
            self.assertEqual(
                manager.broadcast.await_args_list[1].args[0]['data']['attachments'][0]['status'],
                'ready',
            )
            synth.assert_awaited_once_with('[whispers] 慢点。', 'connor-voice', model='eleven_v4_turbo')

    async def test_retry_expressive_voice_rejects_ready_working_invalid_and_missing_clips(self):
        from routes import settings
        async with self.connect() as db:
            rows = [
                ('m-ready', 'conv-1', 'assistant', '好', [{'type': 'expressive_voice', 'status': 'ready', 'text': '好', 'url': '/api/tts/audio/m-ready_expressive'}]),
                ('m-working', 'conv-1', 'assistant', '好', [{'type': 'expressive_voice', 'status': 'working', 'text': '好'}]),
                ('m-bad-text', 'conv-1', 'assistant', '好', [{'type': 'expressive_voice', 'status': 'failed', 'text': '[unclosed', 'synthesis_text': '[unclosed'}]),
                ('m-unavail', 'conv-1', 'assistant', '好', [{'type': 'expressive_voice', 'status': 'unavailable', 'text': '我在。', 'synthesis_text': '我在。'}]),
            ]
            for mid, cid, role, content, atts in rows:
                await db.execute(
                    'INSERT INTO messages (id, conv_id, role, content, attachments) VALUES (?,?,?,?,?)',
                    (mid, cid, role, content, json.dumps(atts, ensure_ascii=False)),
                )
            await db.commit()

        manager = AsyncMock()
        with patch.object(settings, 'manager', manager), \
             patch.object(voice, 'enabled', return_value=True), \
             patch.object(voice, 'get_key', return_value='fixture'), \
             patch.object(provider, 'voice_for', return_value='fixture'), \
             patch.object(provider, 'request_audio', new_callable=AsyncMock, return_value=b'mp3') as synth:
            for mid, expected_code in (('m-ready', 409), ('m-working', 409), ('m-bad-text', 400), ('missing-id', 404)):
                with self.subTest(mid=mid):
                    with self.assertRaises(settings.HTTPException) as ctx:
                        await settings.retry_expressive_voice(
                            settings.ExpressiveVoiceRetryRequest(msg_id=mid, scope='private')
                        )
                    self.assertEqual(ctx.exception.status_code, expected_code)
            synth.assert_not_awaited()

        with patch.object(settings, 'manager', manager), \
             patch.object(voice, 'enabled', return_value=False):
            with self.assertRaises(settings.HTTPException) as ctx:
                await settings.retry_expressive_voice(
                    settings.ExpressiveVoiceRetryRequest(msg_id='m-unavail', scope='private')
                )
            self.assertEqual(ctx.exception.status_code, 400)


if __name__ == '__main__':
    unittest.main()
