import asyncio
import base64
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import antigravity_acp as acp
import ai_providers
import config
from context_builder import render_merged_timeline
from ai_providers import call_antigravity_acp
from system_logs import _extract_entry_token_counts


class _Wire:
    def __init__(self, number, *, accepts_images=True, workspace=None, audio_action="read", commands=()):
        self.number = number
        self.session_id = f"session-{number}"
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdin = self
        self.returncode = None
        self.requests = []
        self.model = "initial"
        self.effort = "high"
        self.accepts_images = accepts_images
        self.workspace = workspace
        self.audio_action = audio_action
        self.commands = commands
        self.manifest = workspace / ".agents" / "image-input.json" if workspace else None
        self.staged_audio = ()
        self.staged_audio_bytes = ()
        if self.manifest and self.manifest.is_file():
            self.staged_audio = tuple(Path(path) for path in json.loads(self.manifest.read_text(encoding="utf-8")))
            self.staged_audio_bytes = tuple(path.read_bytes() for path in self.staged_audio)

    def _message(self, **message):
        self.stdout.feed_data((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))

    def _update(self, **update):
        self._message(method="session/update", params={"sessionId": self.session_id, "update": update})

    def _options(self):
        return [{"id": "model", "currentValue": self.model}, {"id": "thought_level", "currentValue": self.effort}]

    def write(self, wire):
        request = json.loads(wire)
        self.requests.append(request)
        params = request.get("params") or {}
        method = request.get("method")
        if method == "initialize":
            result = {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "promptCapabilities": {
                        "image": self.accepts_images,
                        "embeddedContext": getattr(self, "supports_embedded_context", False),
                    }
                },
            }
        elif method == "session/new":
            self._update(sessionUpdate="available_commands_update", availableCommands=[
                {"name": name} for name in self.commands
            ])
            result = {"sessionId": self.session_id, "configOptions": self._options()}
            if getattr(self, "empty_catalog", False):
                result["models"] = {"availableModels": []}
        elif method == "session/set_config_option":
            if params["configId"] == "model":
                self.model = params["value"]
            else:
                self.effort = params["value"]
            result = {"configOptions": self._options()}
        elif method == "session/prompt":
            assert params["sessionId"] == self.session_id
            prompt = params["prompt"][0]["text"]
            if prompt == "tool":
                self._message(id=41, method="session/request_permission", params={})
                self._update(sessionUpdate="tool_call", toolCallId="unexpected")
                return
            if self.staged_audio and self.audio_action != "missing":
                for i, path in enumerate(self.staged_audio):
                    candidate = path.relative_to(self.workspace).as_posix() if self.audio_action != "foreign" else "other.wav"
                    states = {"failed": ("failed",), "recover": ("failed", "completed"),
                              "failed_twice": ("failed", "failed")}.get(self.audio_action, ("completed",))
                    for attempt, status in enumerate(states):
                        call_id = f"audio-{i}-{attempt}"
                        self._update(sessionUpdate="tool_call", toolName="read_file", toolCallId=call_id,
                                     rawInput={"Path": candidate}, status="in_progress")
                        tool_result = {"error": {"message": "Permission denied for private-fixture-path.wav"}} if status == "failed" else None
                        self._update(sessionUpdate="tool_call_update", toolCallId=call_id, status=status,
                                     rawOutput=tool_result,
                                     content=[{"type": "content", "content": {"type": "text", "text": "工具回执不应显示"}}])
            self._message(method="session/update", params={"sessionId": "another", "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "串窗"},
            }})
            self._update(sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "已公开的思考片段"})
            self._update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "正文"})
            if prompt == "pause":
                return
            result = {"stopReason": "end_turn", "usage": {"inputTokens": 9}}
        else:
            return
        self._message(id=request["id"], result=result)

    async def drain(self):
        pass

    def close(self):
        pass

    async def terminate(self):
        self.returncode = 0
        self.stdout.feed_eof()
        self.stderr.feed_eof()


class AcpExperimentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        box = self.enterContext(TemporaryDirectory())
        stack = self.enterContext(ExitStack())
        self.wires = []
        self.box = Path(box)
        self.accepts_images = True
        self.audio_action = "read"
        self.commands = ()

        async def spawn(*args, **kwargs):
            assert "--include-default-customizations=false" in args
            assert "--dangerously-skip-permissions" not in args
            wire = _Wire(len(self.wires), accepts_images=self.accepts_images,
                         workspace=Path(kwargs["cwd"]), audio_action=self.audio_action, commands=self.commands)
            wire.agent = args[args.index("--agent") + 1]
            self.wires.append(wire)
            return wire

        async def terminate(wire):
            await wire.terminate()

        stack.enter_context(patch.object(acp.agy, "find_binary", return_value="agy"))
        stack.enter_context(patch.object(acp.agy, "require_chat_permissions"))
        def prepare(workspace, *, vision=False):
            target = workspace if vision else self.box / workspace.name
            target.mkdir(exist_ok=True)
            return target

        stack.enter_context(patch.object(acp.agy, "prepare_chat_workspace", side_effect=prepare))
        stack.enter_context(patch.object(acp.agy, "_cli_env", return_value={}))
        stack.enter_context(patch.object(acp.asyncio, "create_subprocess_exec", side_effect=spawn))
        stack.enter_context(patch.object(acp, "terminate_process_tree", side_effect=terminate))
        stack.enter_context(patch.object(acp, "record_cli_prompt", new_callable=AsyncMock))
        self.addAsyncCleanup(acp.close_sessions)

    def turn(self, prompt, scope="one", *, refresh=False):
        def resolve(active):
            reuse = active is not None and not refresh
            if reuse:
                self.assertEqual(active["last_reply_text"], "正文")
            return prompt, [], reuse, {"turn_count": 2 if reuse else 1}

        return acp.stream(prompt, "gemini-4-hydrogen", "low", timeout=3, scope=scope, resolve_turn=resolve)

    async def test_warm_scope_reuses_worker_then_isolates_other_window_and_refresh(self):
        first = [event async for event in self.turn("first")]
        second = [event async for event in self.turn("second")]
        third = [event async for event in self.turn("different", "two")]
        self.assertEqual([first[0][1][0], second[0][1][0], third[0][1][0]], [False, True, False])
        self.assertEqual(first[1:], [("thought", "已公开的思考片段"), ("text", "正文"), ("usage", {"inputTokens": 9})])
        self.assertEqual(len(self.wires), 2)
        prompts = [r for r in self.wires[0].requests if r.get("method") == "session/prompt"]
        self.assertEqual([r["params"]["prompt"][0]["text"] for r in prompts], ["first", "second"])
        [event async for event in self.turn("edited history", refresh=True)]
        self.assertEqual(self.wires[0].returncode, 0)
        self.assertEqual(len(self.wires), 3)

    async def test_cancelled_turn_is_never_reused(self):
        [event async for event in self.turn("first")]
        turn = self.turn("pause")
        self.assertEqual((await anext(turn))[0], "session")
        self.assertEqual((await anext(turn))[0], "thought")
        self.assertEqual((await anext(turn))[0], "text")
        wait = asyncio.create_task(anext(turn))
        await asyncio.sleep(0)
        wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait
        self.assertEqual(self.wires[0].returncode, 0)
        next_turn = [event async for event in self.turn("fresh")]
        self.assertFalse(next_turn[0][1][0])

    async def test_background_is_disposable_and_tool_request_is_refused(self):
        [event async for event in self.turn("background", scope=None)]
        self.assertEqual(self.wires[0].returncode, 0)
        with self.assertRaisesRegex(acp.agy.AntigravityError, "不允许原生工具"):
            [event async for event in self.turn("tool")]
        self.assertEqual(self.wires[1].returncode, 0)
        self.assertIn({"jsonrpc": "2.0", "id": 41, "result": {"outcome": {"outcome": "cancelled"}}},
                      self.wires[1].requests)

    def test_catalog_preserves_the_normal_default(self):
        with patch.dict(config.MODELS, clear=True), patch.dict(config.ANTIGRAVITY_MODELS, clear=True):
            argon = "AGY ACP · Gemini Argon"
            opus = "AGY ACP · Claude Opus 5.5"
            normal = {"provider": "antigravity_cli", "model": "gemini-4-hydrogen"}
            official_argon = {"provider": "antigravity_cli", "model": "gemini-4-argon"}
            official_opus = {"provider": "antigravity_cli", "model": "claude-opus-5-5"}
            extra = {f"AGY · Gemini 4 {label}": {"provider": "antigravity_cli", "model": f"gemini-4-{label.lower()}"}
                     for label in ("Neon", "Carbon")}
            config.replace_antigravity_models({
                config.DEFAULT_MODEL: normal,
                "AGY · Gemini 4 Argon": official_argon,
                "AGY · Claude Opus 5.5": official_opus,
                **extra,
            })
            self.assertEqual(config.resolve_model_key(None), config.DEFAULT_MODEL)
            self.assertEqual(config.MODELS[config.DEFAULT_MODEL]["provider"], "antigravity_cli")
            self.assertTrue(config.MODELS[config.DEFAULT_MODEL]["audio"])
            self.assertFalse(any(k.startswith("AGY ACP · ") and "Hydrogen" in k for k in config.MODELS))
            self.assertEqual(config.MODELS[argon]["provider"], "antigravity_acp")
            self.assertEqual(config.MODELS[argon]["model"], "gemini-4-argon")
            self.assertTrue(config.MODELS[argon]["vision"])
            self.assertTrue(config.MODELS[argon]["audio"])
            self.assertEqual(config.MODELS[opus]["provider"], "antigravity_acp")
            self.assertEqual(config.MODELS[opus]["model"], "claude-opus-5-5")
            self.assertTrue(config.MODELS[opus]["vision"])
            self.assertFalse(config.MODELS[opus]["audio"])
            for label in ("Neon", "Carbon"):
                route = config.MODELS[f"AGY ACP · Gemini {label}"]
                self.assertEqual((route["provider"], route["model"], route["audio"]),
                                 ("antigravity_acp", f"gemini-4-{label.lower()}", True))
            self.assertEqual(config.resolve_model_key("AGY ACP · 实验（Neon）"), "AGY ACP · Gemini Neon")
            self.assertEqual(config.resolve_model_key("AGY ACP · 实验（Carbon）"), "AGY ACP · Gemini Carbon")
            self.assertEqual(config.resolve_model_key("AGY ACP · 实验（Argon）"), argon)
            visible_keys = {key for key, _ in config.iter_visible_models()}
            self.assertIn(opus, visible_keys)
            self.assertIn("AGY ACP · Gemini Neon", visible_keys)
            self.assertIn("AGY ACP · Gemini Carbon", visible_keys)
            for hidden_key in (
                "硅基GLM-5.2", "官Gem3.8flash", "官4-Argon",
                "ChatGPT-6.1-Sol", "ChatGPT-5.6-Sol", "ChatGPT-6-Astra",
                "AGY · Claude Opus 5.5", config.DEFAULT_MODEL,
            ):
                self.assertNotIn(hidden_key, visible_keys)
            config.refresh_custom_models()
            self.assertIn(argon, config.MODELS)
            self.assertIn(opus, config.MODELS)
            config.replace_antigravity_models({config.DEFAULT_MODEL: normal})
            self.assertNotIn(argon, config.MODELS)
            self.assertNotIn(opus, config.MODELS)
            self.assertNotIn("AGY ACP · Gemini Carbon", config.MODELS)
            config.replace_antigravity_models({})
            self.assertFalse(any(cfg.get("provider") == "antigravity_acp" for cfg in config.MODELS.values()))

    async def test_usage_counts_cached_reads_in_total_input_and_preserves_wire_fields(self):
        cases = (
            ({"inputTokens": 2441, "cachedReadTokens": 5362, "cachedWriteTokens": 0,
              "outputTokens": 29, "thoughtTokens": 22, "totalTokens": 7832}, (7803, 5362)),
            ({"inputTokens": 2917, "cachedReadTokens": 0, "outputTokens": 36, "totalTokens": 2953}, (2917, 0)),
            ({"inputTokens": 9, "outputTokens": 2}, (9, 0)),
        )
        for wire_usage, expected in cases:
            with self.subTest(wire_usage=wire_usage):
                async def fake_stream(*args, **kwargs):
                    yield "text", "正文"
                    yield "usage", wire_usage

                meta = {}
                with patch.object(acp, "stream", fake_stream):
                    [part async for part in call_antigravity_acp.__wrapped__([], "gemini-4-hydrogen", meta)]
                self.assertEqual(_extract_entry_token_counts({"usage": meta}), expected)
                self.assertEqual(meta["raw"]["prompt_tokens"], expected[0])
                self.assertEqual(meta["raw"]["inputTokens"], wire_usage["inputTokens"])
                self.assertEqual(meta["total_tokens"], expected[0] + wire_usage["outputTokens"])

    async def test_peer_dm_cold_acp_keeps_only_the_memories_actually_sent(self):
        import peer_dm

        model = "fixture_peer_acp"
        card = "旧线索：纸灯。\n- 这是同一张记忆卡的下一行。"
        backup = "一次性发送未使用的备选卡"
        replies = iter((
            {"mode": "closed", "sign": "纸灯", "message": "先说一件事。"},
            {"message": "接着刚才的话。", "end": True},
        ))
        update = _Wire._update

        def reply_json(wire, **event):
            if event["sessionUpdate"] == "agent_message_chunk":
                event["content"]["text"] = json.dumps(next(replies), ensure_ascii=False)
            update(wire, **event)

        async def recall(query, *, top_k, extra_matches):
            if query == "开场线索":
                extra_matches.append({"content": backup})
                return [{"content": card}]
            return []

        names = {"aion": "岚", "connor": "Lumi"}
        room = {"aion_model": model}
        remembered = {}
        with (
            patch.object(_Wire, "_update", reply_json),
            patch.dict(config.MODELS, {model: {"provider": "antigravity_acp", "model": "gemini-4-hydrogen"}}),
            patch("capabilities.is_capability_enabled", side_effect=lambda name: name != "agy_session_cache"),
            patch("autonomy._actor_context", new=AsyncMock(side_effect=lambda *args, **kwargs: [])),
            patch("context_builder.fetch_merged_timeline", new=AsyncMock(return_value=[])),
            patch("cellar.build_peer_dm_cellar_prompt", new=AsyncMock(return_value="")),
            patch("chatroom.recall_main_chat_memories", side_effect=recall),
        ):
            first = await peer_dm._turn(
                "aion", room, names, [], id_="peer_cold_fixture", mode="pending",
                opener_context="开场线索", remembered=remembered,
            )
            self.assertEqual(first.get("mode"), "closed")
            self.assertEqual(list(remembered.values()), [f"- 记忆：{card}"])
            transcript = [
                {"sender": "aion", "content": first["message"]},
                {"sender": "connor", "content": "换个话题。"},
            ]
            second = await peer_dm._turn(
                "aion", room, names, transcript, id_="peer_cold_fixture", mode="closed", remembered=remembered,
            )

        self.assertIs(second.get("end"), True)
        self.assertEqual(len(self.wires), 2)
        self.assertTrue(all(wire.returncode == 0 for wire in self.wires))
        for wire in self.wires:
            prompt, = [r["params"]["prompt"][0]["text"] for r in wire.requests if r.get("method") == "session/prompt"]
            self.assertIn(card, prompt)
            self.assertNotIn(backup, prompt)

    async def test_native_image_keeps_hot_followup_and_expires_without_sentinel(self):
        uploads = self.box / "uploads"
        uploads.mkdir()
        image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/pekAAAAASUVORK5CYII=")
        (uploads / "fixture.png").write_bytes(image)
        # 伪造上传路径不得把目录外的图片加入原生请求。
        (self.box / "outside.png").write_bytes(image)
        model = "AGY ACP · Gemini Argon"
        config_entry = {"provider": "antigravity_acp", "model": "gemini-4-argon", "vision": True}
        for surface in ("private", "group"):
            with self.subTest(surface=surface):
                timeline = []
                first_wire = len(self.wires)
                with patch.dict(config.MODELS, {model: config_entry}), patch.object(ai_providers, "UPLOADS_DIR", uploads), patch.object(
                    ai_providers, "_sentinel_describe_images", new_callable=AsyncMock,
                ) as sentinel, patch.object(ai_providers, "update_runtime_info") as log:
                    for turn in range(1, 6):
                        atts = ["/uploads/fixture.png", "/uploads/../outside.png"] if turn == 2 else []
                        timeline.append({"id": f"u{turn}", "source": surface, "sender": "user",
                                         "content": f"第 {turn} 条", "created_at": turn * 10, "attachments": atts})
                        meta = {"_conv_id": "image-test"} if surface == "private" else {
                            "_room_log": {"room_id": "image-test", "actor": "aion"},
                        }
                        chunks = [chunk async for chunk in ai_providers.stream_ai(
                            render_merged_timeline(timeline, "aion"), model, meta, include_device_context=False,
                        )]
                        self.assertIn("正文", chunks)
                        timeline.append({"id": f"a{turn}", "source": surface, "sender": "aion",
                                         "content": "正文", "created_at": turn * 10 + 1})
                    sentinel.assert_not_awaited()
                    stats = [call.args[0]["environment"] for call in log.call_args_list
                             if "session_reuse" in call.args[0]["environment"]]
                    self.assertEqual([row["session_reuse"] for row in stats], [False, True, True, False, True])
                    self.assertEqual(stats[3]["cache_miss_reason"], "图片已离开上下文")
                self.assertEqual(len(self.wires), first_wire + 2)
                first, fresh = self.wires[first_wire:]
                self.assertIsNotNone(first.returncode)
                contents = [[r["params"]["prompt"] for r in wire.requests if r.get("method") == "session/prompt"]
                            for wire in (first, fresh)]
                self.assertEqual([[sum(block["type"] == "image" for block in turn) for turn in wire]
                                  for wire in contents], [[0, 1, 0], [0, 0]])
                picture_turn = contents[0][1]
                self.assertEqual(base64.b64decode(picture_turn[-1]["data"]), image)
                self.assertEqual(picture_turn[-1]["mimeType"], "image/png")
                self.assertIn(picture_turn[-2]["text"].removeprefix("附件："), picture_turn[0]["text"])
                self.assertNotIn("fixture.png", picture_turn[0]["text"])

    async def test_no_native_image_if_peer_does_not_advertise_support(self):
        self.accepts_images = False
        with self.assertRaisesRegex(acp.agy.AntigravityError, "不支持原图"):
            [event async for event in acp.stream("看图", "gemini-4-argon", "low", timeout=3,
                                                 image_paths=(str(self.box / "not-read.png"),))]
        self.assertFalse(any(r.get("method") == "session/prompt" for r in self.wires[0].requests))
        self.assertIsNotNone(self.wires[0].returncode)

    async def test_voice_uses_one_shot_and_text_resumes_previous_process_in_both_chat_surfaces(self):
        from routes.chat import _process_voice_attachments_in_history
        from routes.chatroom import _process_voice_attachments

        uploads = self.box / "uploads"
        uploads.mkdir()
        voice = uploads / "voice.webm"
        voice.write_bytes(b"synthetic voice fixture")
        model = "AGY ACP · Gemini Argon"
        route = {"provider": "antigravity_acp", "model": "gemini-4-argon", "vision": True, "audio": True}
        for surface in ("private", "group"):
            with self.subTest(surface=surface):
                timeline = []
                first_wire = len(self.wires)
                with patch.dict(config.MODELS, {model: route}), patch.object(ai_providers, "UPLOADS_DIR", uploads), patch.object(
                    ai_providers, "update_runtime_info",
                ) as log:
                    for turn in range(1, 4):
                        attachments = [{"type": "voice", "url": "/uploads/voice.webm", "transcript": "语音转写"}] if turn == 2 else []
                        user_text = ("" if surface == "private" else "语音转写") if attachments else f"第 {turn} 轮"
                        timeline.append({"id": f"u{turn}", "source": surface, "sender": "user", "content": user_text,
                                         "created_at": turn * 10, "attachments": attachments})
                        meta = {"_conv_id": "audio-test"} if surface == "private" else {
                            "_room_log": {"room_id": "audio-test", "actor": "aion"},
                        }
                        messages = render_merged_timeline(timeline, "aion")
                        if surface == "private":
                            _process_voice_attachments_in_history(messages)
                        else:
                            _process_voice_attachments(messages)
                        chunks = [chunk async for chunk in ai_providers.stream_ai(messages, model, meta, include_device_context=False)]
                        self.assertIn("正文", chunks)
                        timeline.append({"id": f"a{turn}", "source": surface, "sender": "aion", "content": "正文",
                                         "created_at": turn * 10 + 1})
                    stats = [call.args[0]["environment"] for call in log.call_args_list
                             if "session_reuse" in call.args[0]["environment"]]
                    self.assertEqual([entry["session_reuse"] for entry in stats], [False, False, True])
                    self.assertEqual(stats[1]["cache_miss_reason"], "本轮读取原声")
                normal, one_shot = self.wires[first_wire:]
                self.assertEqual(normal.agent, acp.agy.AGENT_NAME)
                self.assertEqual(one_shot.agent, acp.agy.VISION_AGENT_NAME)
                self.assertIsNone(normal.returncode)
                self.assertEqual(one_shot.returncode, 0)
                self.assertEqual(one_shot.staged_audio_bytes, (voice.read_bytes(),))
                self.assertFalse(one_shot.manifest.exists())
                self.assertFalse(one_shot.workspace.exists())
                self.assertFalse(any(path.exists() for path in one_shot.staged_audio))
                self.assertTrue(voice.exists())
                followup = [r["params"]["prompt"][0]["text"] for r in normal.requests if r.get("method") == "session/prompt"][1]
                self.assertEqual(followup.count("语音转写"), 1)
                self.assertNotIn("音频1：", followup)

    async def test_audio_disabled_acp_voice_sends_transcript_without_opening_audio_worker(self):
        from routes.chat import _process_voice_attachments_in_history
        from routes.chatroom import _process_voice_attachments

        uploads = self.box / "uploads"
        uploads.mkdir()
        (uploads / "voice.wav").write_bytes(b"synthetic voice fixture")
        model = "AGY ACP · Gemini Argon"
        route = {"provider": "antigravity_acp", "model": "gemini-4-argon", "vision": True, "audio": False}
        with patch.dict(config.MODELS, {model: route}, clear=True), patch.object(
            ai_providers, "UPLOADS_DIR", uploads,
        ):
            for surface in ("private", "group"):
                with self.subTest(surface=surface):
                    message = {"id": "voice", "source": surface, "sender": "user", "content": "", "created_at": 10,
                               "attachments": [{"type": "voice", "url": "/uploads/voice.wav", "transcript": "只用转写"}]}
                    messages = render_merged_timeline([message], "aion")
                    if surface == "private":
                        _process_voice_attachments_in_history(messages)
                    else:
                        _process_voice_attachments(messages)
                    meta = {"_conv_id": "voice-text"} if surface == "private" else {
                        "_room_log": {"room_id": "voice-text", "actor": "aion"},
                    }
                    chunks = [chunk async for chunk in ai_providers.stream_ai(messages, model, meta, include_device_context=False)]
                    self.assertIn("正文", chunks)
                    wire = self.wires[-1]
                    self.assertEqual(wire.agent, acp.agy.AGENT_NAME)
                    self.assertEqual(wire.staged_audio, ())
                    prompt = next(r["params"]["prompt"][0]["text"] for r in wire.requests if r.get("method") == "session/prompt")
                    self.assertIn("只用转写", prompt)
                    self.assertNotIn("voice.wav", prompt)

    async def test_no_claimed_audio_reply_without_completed_allowlisted_read(self):
        voice = self.box / "voice.wav"
        voice.write_bytes(b"synthetic voice fixture")
        for action, error in (("missing", "没有完成原声读取"), ("foreign", "只允许读取本轮语音"), ("failed", "原声读取失败")):
            with self.subTest(action=action):
                self.audio_action = action
                events = []
                with self.assertRaisesRegex(acp.agy.AntigravityError, error):
                    async for event in acp.stream("听听", "gemini-4-argon", "low", timeout=3, audio_paths=(str(voice),)):
                        events.append(event)
                self.assertFalse(any(kind == "text" for kind, _ in events))
                self.assertEqual(self.wires[-1].returncode, 0)
                self.assertFalse(self.wires[-1].manifest.exists())
                self.assertFalse(any(path.exists() for path in self.wires[-1].staged_audio))

    async def test_new_slash_menu_does_not_block_audio_or_expand_attachment_permissions(self):
        # 实际故障时 AGY 1.5.20 通告了 10 个菜单项；名称用合成数据，菜单不等于工具调用。
        self.commands = tuple(f"menu-{index}" for index in range(10))
        voice = self.box / "voice.wav"
        voice.write_bytes(b"synthetic voice fixture")
        events = [event async for event in acp.stream("听听", "gemini-4-argon", "low", timeout=3,
                                                     audio_paths=(str(voice),))]
        self.assertIn(("text", "正文"), events)
        self.assertNotIn(("text", "工具回执不应显示"), events)
        self.audio_action = "foreign"
        with self.assertRaisesRegex(acp.agy.AntigravityError, "只允许读取本轮语音"):
            [event async for event in acp.stream("听听", "gemini-4-argon", "low", timeout=3, audio_paths=(str(voice),))]
        with self.assertRaisesRegex(acp.agy.AntigravityError, "未确认无工具陪伴模式"):
            [event async for event in self.turn("普通文字")]
        self.assertFalse(any(r.get("method") == "session/prompt" for r in self.wires[-1].requests))

    async def test_agy_1_6_companion_commands_include_usage(self):
        # AGY 1.6.1 无工具陪伴 agent 公布 plan/learn/usage，应允许文字轮正常对话。
        self.commands = ("plan", "learn", "usage")
        events = [event async for event in self.turn("普通文字")]
        self.assertIn(("text", "正文"), events)

    async def test_agy_1_6_3_companion_commands_include_compact_but_default_agent_still_blocked(self):
        # 2026-12-24 真机握手：AGY 1.6.3 陪伴 agent 公布 compact/learn/plan/usage；默认 agent 另有
        # browser、run-workflow、swarm 等，仍须在发送聊天前拒绝。
        self.commands = ("compact", "learn", "plan", "usage")
        events = [event async for event in self.turn("普通文字")]
        self.assertIn(("text", "正文"), events)
        self.commands = ("compact", "learn", "plan", "usage", "browser", "run-workflow", "swarm")
        with self.assertRaisesRegex(acp.agy.AntigravityError, "未确认无工具陪伴模式"):
            [event async for event in self.turn("普通文字", scope="fresh")]
        self.assertFalse(any(r.get("method") == "session/prompt" for r in self.wires[-1].requests))

    async def test_audio_can_recover_once_without_replaying_chat_and_error_is_sanitized(self):
        voice = self.box / "voice.wav"
        voice.write_bytes(b"synthetic voice fixture")
        self.audio_action = "recover"
        events = [event async for event in acp.stream("听听", "gemini-4-argon", "low", timeout=3,
                                                     audio_paths=(str(voice),))]
        self.assertIn(("text", "正文"), events)
        self.assertEqual(sum(r.get("method") == "session/prompt" for r in self.wires[0].requests), 1)
        for action in ("failed", "failed_twice"):
            with self.subTest(action=action):
                self.audio_action = action
                events = []
                with self.assertRaisesRegex(acp.agy.AntigravityError, "读取权限被拒绝") as exc:
                    async for event in acp.stream("听听", "gemini-4-argon", "low", timeout=3, audio_paths=(str(voice),)):
                        events.append(event)
                self.assertNotIn("private-fixture-path", str(exc.exception))
                self.assertFalse(any(kind == "text" for kind, _ in events))
                self.assertFalse(self.wires[-1].workspace.exists())

    async def test_pool_retains_four_windows_for_thirty_minutes(self):
        self.assertEqual((acp._MAX_SESSIONS, acp._IDLE_TTL), (4, 30 * 60))
        for number in range(5):
            [event async for event in self.turn("hello", scope=f"window-{number}")]
        self.assertEqual(len(acp._sessions), 4)
        self.assertEqual(self.wires[0].returncode, 0)
        acp._sessions["window-1"].last_used -= 30 * 60 + 1
        events = [event async for event in self.turn("hello again", scope="window-1")]
        self.assertFalse(events[0][1][0])
        self.assertEqual(self.wires[1].returncode, 0)

    async def test_cold_start_empty_model_catalog_retries_once_and_succeeds(self):
        orig_spawn = acp.asyncio.create_subprocess_exec
        spawn_count = 0

        async def flaky_spawn(*args, **kwargs):
            nonlocal spawn_count
            wire = await orig_spawn(*args, **kwargs)
            if spawn_count == 0:
                wire.empty_catalog = True
            spawn_count += 1
            return wire

        with patch.object(acp.asyncio, "create_subprocess_exec", side_effect=flaky_spawn), \
                patch.object(acp.asyncio, "sleep", return_value=None) as sleep_mock:
            events = [event async for event in self.turn("hello after cold start")]
        self.assertIn(("text", "正文"), events)
        self.assertEqual(spawn_count, 2)
        self.assertEqual(self.wires[0].returncode, 0)
        sleep_mock.assert_called_once_with(acp.COLD_START_RETRY_DELAY)

    async def test_video_attachment_uses_embedded_resource_and_checks_capability(self):
        clip = self.box / "clip.mp4"
        clip.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        with self.assertRaisesRegex(acp.agy.AntigravityError, "不支持视频附件"):
            [event async for event in acp.stream("看视频", "gemini-4-argon", "low", timeout=3, video_paths=(str(clip),))]

        orig_spawn = acp.asyncio.create_subprocess_exec

        async def video_capable_spawn(*args, **kwargs):
            wire = await orig_spawn(*args, **kwargs)
            wire.supports_embedded_context = True
            return wire

        with patch.object(acp.asyncio, "create_subprocess_exec", side_effect=video_capable_spawn):
            events = [event async for event in acp.stream("看视频", "gemini-4-argon", "low", timeout=3, video_paths=(str(clip),))]
        self.assertIn(("text", "正文"), events)
        prompt_req = next(r for r in self.wires[-1].requests if r.get("method") == "session/prompt")
        resource_blocks = [b for b in prompt_req["params"]["prompt"] if b.get("type") == "resource"]
        self.assertEqual(len(resource_blocks), 1)
        self.assertEqual(resource_blocks[0]["resource"]["mimeType"], "video/mp4")
