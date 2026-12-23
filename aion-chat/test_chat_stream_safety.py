import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import aiosqlite
from database import ensure_sync_events
import routes.chat as chat_routes
from stream_safety import StreamSafetyResult

from routes.chat import _consume_chat_realtime_stream, _consume_chat_stream
from stream_safety import StreamActivity


class _Chunks:
    def __init__(self, chunks):
        self._chunks = iter(chunks)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._chunks)
        except StopIteration:
            raise StopAsyncIteration

    async def aclose(self):
        self.closed = True


class _TTSProbe:
    def __init__(self):
        self.parts = []

    async def feed_async(self, text):
        self.parts.append(text)


def _uses_name(fn, name):
    import ast
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(fn))


class ChatStreamSafetyTest(unittest.IsolatedAsyncioTestCase):
    async def test_every_route_wrapper_forwards_status_as_activity(self):
        """私聊回复核心只有一个流式包装（B1 之前发送、编辑重发、重新生成各一个）；房间也只剩回复核里的一个
        （B2 把 Lumi 单聊并入 _reply_resident 之前单聊另有一个），原获准范围与扩员房两条路各核一次。

        三个私聊入口都真的把命令行状态转给客户端，由 test_private_reply_entries 的接线金样逐个入口验证；
        Lumi 单聊经回复核转发状态，由 test_room_direct_reply 与行为金样从入口验证。
        """
        import ast
        from pathlib import Path
        from types import SimpleNamespace
        from ai_providers import CLI_STATUS_PREFIX

        async def source(*args, **kwargs):
            yield StreamActivity()
            yield CLI_STATUS_PREFIX + 'progress'
            yield 'reply'

        checked = {}
        for filename in ('chat.py', 'chatroom.py'):
            tree = ast.parse((Path(__file__).parent / 'routes' / filename).read_text(encoding='utf-8'))
            for fn, full in ((f, path) for f in ast.walk(tree)
                             if isinstance(f, ast.AsyncFunctionDef) and f.name == 'content_stream'
                             # 原两人群聊回复已并入同一个回复核：原获准范围与扩员房两条路都要转发状态。
                             for path in ((True, False) if _uses_name(f, 'full') else (None,))):
                queue = asyncio.Queue()
                env = {'stream_ai': source, '_stream_connor_model': source, 'kitchen_stream': chat_routes.kitchen_stream,
                       'model_started': lambda: lambda c: None, 'kitchen_state': {}, 'conv_id': 'conv', 'room_id': 'room',
                       'query_text': '', 'lounge_request_text': '', 'trigger_user_id': None,
                       # 私聊回复核心从 _PrivateTurn 取入口参数。
                       'turn': SimpleNamespace(trigger_text='', request_text='', temperature=None, max_tokens=None),
                       'room': {'type': 'connor_1v1'},
                       'CLI_STATUS_PREFIX': CLI_STATUS_PREFIX, 'StreamActivity': StreamActivity,
                       '_q': queue, 'history': [], 'model_key': 'test', 'usage_meta': {},
                       'body': SimpleNamespace(max_tokens=None, content=''), 'cancel_event': None,
                       'temperature': None, 'max_tokens': None, 'connor_messages': [],
                       'connor_history': [], 'aion_history': [], 'connor_model_key': 'test',
                       # 窗内目录：content_stream 会把 toc_meta 交给 stream_with_fresh_toc，
                       # 空字典即"没有目录"，走不刷新目录的直连路径。
                       'toc_meta': {},
                       '_refresh_room_toc_before_model': AsyncMock(),
                       # 回复核（_reply_resident）里的闭包变量。
                       'full': full, 'actor': 'aion', 'prefix': 'aion', 'ambient_context': '',
                       'route': SimpleNamespace(stream=source), '_get_room_type': AsyncMock(return_value='group')}
                factory = ast.parse('def factory():\n    has_reply = False\n    pass\n    return content_stream\n')
                factory.body[0].body[1] = fn
                ast.fix_missing_locations(factory)
                exec(compile(factory, filename, 'exec'), env)
                with patch('kitchen_chat.kitchen.enabled', return_value=False):
                    chunks = [c async for c in env['factory']()()]
                with self.subTest(filename=filename, line=fn.lineno, full=full):
                    self.assertEqual(sum(isinstance(c, StreamActivity) for c in chunks), 2)
                    self.assertEqual(''.join(chunks), 'reply')
                    self.assertEqual(queue.qsize(), 1)
                checked[filename] = checked.get(filename, 0) + 1
        self.assertEqual(checked, {'chat.py': 1, 'chatroom.py': 2})

    async def test_stopped_reply_is_saved_with_checked_prefix_and_reason(self):
        async with aiosqlite.connect(":memory:") as db:
            await db.executescript("""
                CREATE TABLE conversations (id TEXT PRIMARY KEY, updated_at REAL);
                CREATE TABLE messages (id TEXT PRIMARY KEY, conv_id TEXT, role TEXT,
                                       content TEXT, created_at REAL, attachments TEXT);
                INSERT INTO conversations VALUES ('conv', 0);
            """)
            await ensure_sync_events(db)
            @asynccontextmanager
            async def get_db():
                yield db

            queue = asyncio.Queue()
            with patch.object(chat_routes, "get_db", get_db), \
                    patch.object(chat_routes.manager, "broadcast", new=AsyncMock()):
                await chat_routes._save_stopped_chat_reply(
                    "conv", "reply", "正常的前半段。", StreamSafetyResult(
                        "", stop_reason="repetition", notice="检测到持续重复，已停止生成。"), queue)
            saved = await (await db.execute("SELECT content FROM messages WHERE id='reply'")).fetchone()
            self.assertEqual(saved[0], "正常的前半段。\n\n[检测到持续重复，已停止生成。]")
            event = queue.get_nowait()
            self.assertEqual(event["type"], "stream_error")
            self.assertEqual(event["message"]["content"], saved[0])

    async def test_safe_live_failure_keeps_checked_text_without_retry(self):
        queue = asyncio.Queue()
        attempts = 0

        def source_factory():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return _Chunks(["安全正文。" * 8, "�" * 8])
            return _Chunks(["旧管线完整回复"])

        result, visible_text, used_fallback, manual_retry = await _consume_chat_realtime_stream(
            source_factory,
            queue,
            model_key="Codex-Sol",
            transport_mode="safe_live",
        )

        events = []
        while not queue.empty():
            events.append(await queue.get())
        self.assertEqual(attempts, 1)
        self.assertFalse(used_fallback)
        self.assertTrue(manual_retry)
        self.assertTrue(result.committed_text.startswith("安全正文。"))
        self.assertEqual(visible_text, result.committed_text)
        self.assertNotIn({"type": "stream_reset"}, events)

    async def test_provider_activity_is_not_visible_or_sent_to_tts(self):
        queue = asyncio.Queue()
        tts = _TTSProbe()
        source = _Chunks([StreamActivity(), "真实正文"])

        result, visible_text = await _consume_chat_stream(
            source,
            queue,
            model_key="test-model",
            tts_streamer=tts,
        )

        events = []
        while not queue.empty():
            events.append(await queue.get())
        self.assertEqual(result.committed_text, "真实正文")
        self.assertEqual(visible_text, "真实正文")
        self.assertEqual("".join(tts.parts), "真实正文")
        self.assertEqual(
            "".join(event.get("content", "") for event in events),
            "真实正文",
        )

    async def test_private_chat_tts_receives_only_validated_text(self):
        queue = asyncio.Queue()
        tts = _TTSProbe()
        source = _Chunks([
            "Safe English and 中文 😏。" * 100,
            "\x01" * 20,
            "never delivered",
        ])

        result, visible_text = await _consume_chat_stream(
            source,
            queue,
            model_key="test-model",
            tts_streamer=tts,
        )

        self.assertEqual(result.stop_reason, "quality")
        self.assertTrue(source.closed)
        self.assertEqual("".join(tts.parts), result.committed_text)
        self.assertNotIn("\x01", visible_text)
        self.assertNotIn("never delivered", visible_text)
        self.assertNotIn(result.notice, "".join(tts.parts))


if __name__ == "__main__":
    unittest.main()
