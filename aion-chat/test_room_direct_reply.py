"""B2：Lumi 单聊回复的定向保护，补 B0 行为金样碰不到的几处。

- 线路与会话：不带线路的单聊请求按聊天室配置走默认的 Codex 命令行线路，指定接口线路时走统一模型线路；
  会话标识是“房间:居民”，单聊与同一位居民的群聊各用各的热会话。
- 悄悄话：单聊里只从正文剥离，不投递、不朗读，事后朗读照常（群聊会投递并念出原文，
  见 test_chatroom_stream_safety）。
- 浏览器结果与书房引用：单聊按私聊作用域取，群聊按群聊。
- 玩具指令：执行后落库的消息带玩具胶囊，刷新后还在（K12）。
- 房型与回复入口必须一致：单聊入口不会写进群聊房，群聊入口也不会写进单聊房。

沿用 test_room_sync 的合成库夹具：落库、补读登记与广播走真实管线；模型、上下文构造与外部动作是替身，
不联网、不调用模型。
"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import ai_providers
import config
import residents
from routes import chatroom as room_routes
from test_room_sync import _RoomSyncCase

STUDY_LINK = "[回到书页](/study#shelf=user&book=12&ref=" + "a" * 32 + ")"
WHISPER = "前文。[悄悄话：只对你说。]后文。"
SETTINGS = {"connor_model": "Codex", "aion_model": "red", "reply_order": "aion",
            "tts_enabled": True, "tts_aion_voice": "voice-a", "tts_connor_voice": "voice-c"}
ROUTES = {"Codex": {"provider": "codex_cli", "model": "codex-test"},
          "blue": {"provider": "minimax", "model": "blue-test"},
          "red": {"provider": "deepseek", "model": "red-test"}}


class _ReplyCase(_RoomSyncCase):
    """在合成库里跑真实的单聊与群聊回复；房间 d 是 Lumi 单聊，g 是原两人群聊。"""

    reply = "纸船漂远了。"
    mode = "legacy"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cli_calls, self.api_calls, self.transport_keys = [], [], []
        self.browser_scopes, self.study_audiences, self.spoken = [], [], []
        self.contexts = {name: AsyncMock(return_value=([{"role": "user", "content": "hi"}], {}))
                         for name in ("build_connor_1v1_context", "build_connor_group_context",
                                      "build_aion_group_context")}
        self.mcp = AsyncMock(return_value=False)
        self.later_tts = MagicMock()
        self.whisper = AsyncMock(return_value={"target_type": "conversation", "target_id": "p"})

        async def cli(messages=None, meta=None, **_kwargs):
            self.cli_calls.append(meta)
            for part in self.parts():
                yield part

        async def api(messages, key, meta=None, *_args, **_kwargs):
            self.api_calls.append((key, meta))
            for part in self.parts():
                yield part

        async def browser(query_text, *, room_id, scope_type, actor):
            self.browser_scopes.append((room_id, scope_type, actor))

        async def study(text, audience):
            self.study_audiences.append(tuple(audience))

        async def audio(text, *_args, **_kwargs):
            self.spoken.append(text)
            return b"audio"

        def transport(key):
            self.transport_keys.append(key)
            return self.mode

        real_streamer = room_routes.TTSStreamer
        cache = self.tmp_root / "tts"

        def streamer(msg_id, voice, _manager, **kwargs):
            return real_streamer(msg_id, voice, cache_dir=cache, cache_max_bytes=None, **kwargs)

        for item in (
            patch.dict(config.MODELS, ROUTES),
            patch.object(room_routes, "load_chatroom_config", return_value=SETTINGS),
            patch("chatroom.load_chatroom_config", return_value=SETTINGS),
            *(patch.object(room_routes, name, mock) for name, mock in self.contexts.items()),
            patch.object(room_routes, "stream_connor_cli", cli),
            patch.object(room_routes, "stream_ai", api),
            patch.object(room_routes, "resolve_model_transport_mode", transport),
            patch.object(room_routes, "_maybe_inject_room_mcp_context", self.mcp),
            patch("connor_browser_chat.maybe_handle_connor_browser_intent", browser),
            patch("study.chat_context.resolve_study_context", study),
            patch.object(room_routes, "TTSStreamer", streamer),
            patch("tts._request_tts_audio", audio),
            patch.object(room_routes, "synthesize_message_tts_later", self.later_tts),
            patch.object(room_routes, "_send_private_whisper", self.whisper),
            patch.object(room_routes, "with_band_vibration_attachment", AsyncMock(side_effect=lambda _id, atts: atts)),
            patch.object(room_routes, "record_chatroom_active", AsyncMock()),
            patch.object(room_routes, "_emit_chatroom_debug", AsyncMock()),
            patch.object(room_routes, "_fire_chatroom_followups", MagicMock()),
            patch("kitchen.enabled", return_value=False),
        ):
            item.start()
            self.addCleanup(item.stop)

    def parts(self):
        half = max(1, len(self.reply) // 2)
        return [self.reply[:half], self.reply[half:]]

    @staticmethod
    async def events(response):
        out = []
        async for chunk in response.body_iterator:
            for line in str(chunk).splitlines():
                if line.startswith("data: "):
                    out.append(json.loads(line[6:]))
        return out

    async def send(self, room_id, content, **fields):
        return await self.events(await room_routes.send_message(
            room_id, room_routes.MsgSend(content=content, **fields)))

    async def turn(self, room_id, content):
        """存一条主人消息，再按派发点的写法直接请回复入口回一次。"""
        await room_routes._save_msg(room_id, "user", content)
        room, msgs = await room_routes._load_room_and_messages(room_id)
        queue = asyncio.Queue()
        if room["type"] == "connor_1v1":
            await room_routes._generate_connor_reply(room_id, room, msgs, queue, 30)
        else:
            await room_routes._reply_connor(room_id, msgs, 30, content, queue)
        return [queue.get_nowait() for _ in range(queue.qsize())]

    async def saved_replies(self, room_id):
        rows = await self.rows("SELECT id, content, attachments FROM chatroom_messages "
                               "WHERE room_id=? AND sender=? ORDER BY seq", (room_id, residents.COMPANION))
        return [(row[0], row[1], json.loads(row[2] or "[]")) for row in rows]


class DirectRouteAndSessionTests(_ReplyCase):
    async def test_route_selection_and_session_keys(self):
        # 不带线路：按聊天室配置走默认的 Codex 命令行线路，热会话键是“房间:居民”。
        events = await self.send("d", "你好")
        (msg_id, content, _), = await self.saved_replies("d")
        self.assertEqual(content, self.reply)
        self.assertEqual(self.api_calls, [])
        meta, = self.cli_calls
        self.assertEqual(meta["_room_log"], {"room_id": "d", "msg_id": msg_id, "actor": residents.COMPANION})
        self.assertEqual(ai_providers._codex_session_scope_key(meta), "d:connor")
        self.assertTrue(ai_providers._should_use_persistent_cli_session(meta))
        self.assertEqual(set(self.transport_keys), {"Codex"})
        start = next(e for e in events if e["type"] == "connor_start")
        done = next(e for e in events if e["type"] == "connor_done")
        self.assertEqual((start["id"], done["message"]["id"]), (msg_id, msg_id))
        # 工具接入只有一次，带着这位居民本轮的线路键、本人身份与本房间。
        self.mcp.assert_awaited_once()
        args, kwargs = self.mcp.await_args
        self.assertEqual(args[3], "Codex")
        self.assertEqual((kwargs["actor"], kwargs["room_id"], kwargs.get("ambient_context", "")),
                         (residents.COMPANION, "d", ""))

        # 指定接口线路：走统一模型线路，热会话键不变。
        self.transport_keys.clear()
        await self.send("d", "换条线路", connor_model="blue")
        *_, (msg_id, content, _) = await self.saved_replies("d")
        self.assertEqual((content, len(self.cli_calls)), (self.reply, 1))
        (key, meta), = self.api_calls
        self.assertEqual(key, "blue")
        self.assertEqual(meta["_room_log"]["msg_id"], msg_id)
        self.assertEqual(ai_providers._codex_session_scope_key(meta), "d:connor")
        self.assertTrue(ai_providers._should_use_persistent_cli_session(meta))
        self.assertEqual(set(self.transport_keys), {"blue"})

        # 同一位居民在群聊里另用一个热会话，不接着单聊的会话说。
        await self.turn("g", "群聊里说")
        self.assertEqual([ai_providers._codex_session_scope_key(m) for m in self.cli_calls], ["d:connor", "g:connor"])


class DirectSceneRuleTests(_ReplyCase):
    reply = WHISPER

    async def test_whisper_is_only_stripped(self):
        for index, mode in enumerate(("legacy", "safe_live")):
            with self.subTest(mode=mode, speech="live"):
                self.mode, self.spoken[:] = mode, []
                events = await self.send("d", f"小声说{index}", tts_enabled=True, tts_connor_voice="voice")
                *_, (msg_id, content, attachments) = await self.saved_replies("d")
                self.assertEqual(content, "前文。后文。")
                self.assertEqual("".join(self.spoken), "前文。后文。")
                visible = "".join(e.get("content") or "" for e in events if e["type"] == "connor_chunk")
                self.assertNotIn("只对你说", visible)
                self.assertNotIn("private_whisper_sent", [a.get("type") for a in attachments])
        self.later_tts.assert_not_called()
        with self.subTest(speech="later"):
            # 不开实时朗读时照常安排事后朗读，只念正文（群聊遇到悄悄话不再事后朗读）。
            await self.send("d", "小声说")
            *_, (msg_id, content, _) = await self.saved_replies("d")
            self.later_tts.assert_called_once()
            self.assertEqual(self.later_tts.call_args.args[:3], (msg_id, "前文。后文。", "voice-c"))
        self.whisper.assert_not_awaited()


class SceneScopeTests(_ReplyCase):
    async def test_browser_and_study_follow_the_room_scene(self):
        query = f"看看这一页 {STUDY_LINK}"
        await self.turn("d", query)
        await self.turn("g", query)
        self.assertEqual(self.browser_scopes, [("d", "private", residents.COMPANION),
                                               ("g", "chatroom", residents.COMPANION)])
        self.assertEqual(self.study_audiences, [(residents.COMPANION,), residents.LEGACY_IDS])


class ToyCapsuleTests(_ReplyCase):
    reply = "好。[TOY:3]"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        for item in (patch.object(room_routes, "allow_legacy_toy", return_value=True),
                     patch.object(room_routes, "toy_selection_state", return_value={"epoch": 3})):
            item.start()
            self.addCleanup(item.stop)

    async def _check(self, room_id):
        await self.turn(room_id, "陪我玩")
        (_, content, attachments), = await self.saved_replies(room_id)
        self.assertEqual(content, "好。")
        self.assertIn({"type": "toy", "commands": ["3"]}, attachments)
        self.assertEqual([f["data"]["commands"] for f in self.socket.frames if f.get("type") == "toy_command"], [["3"]])

    async def test_group_toy_command_keeps_its_capsule(self):
        await self._check("g")

    @unittest.expectedFailure
    async def test_K12_direct_toy_command_keeps_its_capsule(self):
        """K12：单聊照样执行玩具指令，落库却不带胶囊，刷新后胶囊消失（群聊会带）。"""
        await self._check("d")


class RoomKindTests(_ReplyCase):
    async def test_reply_entries_refuse_the_other_room_kind(self):
        for room_id in ("d", "g"):
            await room_routes._save_msg(room_id, "user", "你好")
        before = await self.rows("SELECT id FROM chatroom_messages ORDER BY id")
        for room_id, entry in (
            ("g", lambda room, msgs, queue: room_routes._generate_connor_reply("g", room, msgs, queue, 30)),
            ("d", lambda room, msgs, queue: room_routes._reply_connor("d", msgs, 30, "你好", queue)),
        ):
            with self.subTest(room=room_id):
                room, msgs = await room_routes._load_room_and_messages(room_id)
                queue = asyncio.Queue()
                with self.assertRaises(residents.IdentityError):
                    await entry(room, msgs, queue)
                self.assertTrue(queue.empty())
        self.assertEqual((self.cli_calls, self.api_calls), ([], []))
        self.assertEqual(await self.rows("SELECT id FROM chatroom_messages ORDER BY id"), before)


if __name__ == "__main__":
    unittest.main()
