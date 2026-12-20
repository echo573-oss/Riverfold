import scene_migration
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from schedule import _consume_background_stream, _process_background_reply_commands
from web_search import WebCommandStreamFilter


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


class ScheduleStreamSafetyTest(unittest.IsolatedAsyncioTestCase):
    async def test_monitor_selfie_is_dispatched_once_and_hidden_from_history_and_voice(self):
        from routes import chatroom
        raw = '一起遛狗。\n[SELFIE: characters=anchor_legacy,朋友 | On a walk.]'
        with patch.dict('capabilities.SETTINGS', {'image_gen_enabled': True}), \
                patch.object(chatroom, '_chatroom_image_gen', new=AsyncMock()) as draw:
            visible = await _process_background_reply_commands(raw, target={'type':'chatroom', 'room_id':'room'},
                conv_id=None, sender='connor', ai_msg_id='msg')
            await asyncio.sleep(0)
            self.assertEqual(visible, '一起遛狗。')
            draw.assert_awaited_once_with('room', 'connor', 'characters=anchor_legacy,朋友 | On a walk.', True)
        for sender, expected in [('connor', visible), ('user', raw)]:
            row = chatroom._chatroom_message_dict({'sender':sender, 'content':raw, 'attachments':'[]'})
            self.assertEqual(row['content'], expected)
        command_filter = WebCommandStreamFilter()
        self.assertEqual((''.join(command_filter.feed(c) for c in raw) + command_filter.flush()).strip(), visible)

    async def test_schedule_tts_stops_before_protocol_dump(self):
        source = _Chunks([
            "监督回复正文。" * 100,
            'data: {"choices":[{"delta":{"content":"x"}}]}\n' * 80,
        ])
        tts = _TTSProbe()

        result = await _consume_background_stream(
            source,
            WebCommandStreamFilter(),
            tts,
        )

        spoken = "".join(tts.parts)
        self.assertEqual(result.stop_reason, "quality")
        self.assertTrue(source.closed)
        self.assertIn("监督回复正文", spoken)
        self.assertNotIn('"choices"', spoken)

    async def test_scheduled_messages_broadcast_without_expressive_autoplay(self):
        import schedule
        from contextlib import asynccontextmanager

        class _Cursor:
            lastrowid = 1
            rowcount = 1

            async def fetchone(self):
                return None

            async def fetchall(self):
                return []

        class _Db:
            row_factory = None

            async def execute(self, sql, params=()):
                cursor = _Cursor()
                if sql.startswith("SELECT type FROM chatroom_rooms") and params == ("room-sched",):
                    cursor.fetchone = AsyncMock(return_value=("connor_1v1",))
                return cursor

            async def commit(self):
                return None

        @asynccontextmanager
        async def _fake_db():
            yield _Db()

        voice_att = [{"type": "expressive_voice", "status": "pending", "text": "早安"}]
        broadcast = AsyncMock()
        manager = schedule.ScheduleManager()

        with (
            patch.object(schedule, "get_db", side_effect=_fake_db),
            patch("resident_scenes.roster", new=AsyncMock(side_effect=lambda db, room_id: scene_migration.default_roster(room_id, 'connor_1v1'))),
            patch.object(schedule.manager, "broadcast", new=broadcast),
            patch.object(schedule, "with_band_vibration_attachment", new=AsyncMock(return_value=voice_att)),
            patch("routes.files.export_conversation", new=AsyncMock()),
        ):
            await manager._save_to_private(
                "conv-sched", "定时触发", "早安。", "sched-priv-1", "[]", voice_att
            )
            await manager._save_to_chatroom(
                "room-sched", "connor", "定时触发", "早安。", "sched-cr-1", "[]", voice_att
            )

        msg_events = [
            call for call in broadcast.await_args_list
            if call.args[0]["type"] in {"msg_created", "chatroom_msg_created"}
            and call.args[0]["data"]["id"] in {"sched-priv-1", "sched-cr-1"}
        ]
        self.assertEqual(len(msg_events), 2)
        self.assertTrue(
            all(call.kwargs.get("expressive_autoplay", False) is False for call in msg_events),
            msg_events,
        )


if __name__ == "__main__":
    unittest.main()
