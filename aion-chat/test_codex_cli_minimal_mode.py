import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ai_providers
from codex_app_server import CodexAppServerEvent
from stream_safety import StreamActivity


def _config_overrides(command):
    return [
        command[index + 1]
        for index, value in enumerate(command[:-1])
        if value == "-c"
    ]


class CodexCliMinimalModeTests(unittest.TestCase):
    def test_context_window_only_overrides_main_chat_and_leaves_compaction_native(self):
        key = "AIONSHOME_CODEX_CONTEXT_WINDOW"
        for raw, expected in [(None, 872000), ("500000", 500000), ("0", None),
                              ("bad", None), ("-1", None), ("872001", None)]:
            with self.subTest(raw=raw), patch.dict(os.environ):
                if raw is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = raw
                for main in (True, False):
                    cmd = ai_providers._build_codex_chat_command(
                        "node", "codex.js", "workspace", "gpt-5.6-sol", main_chat=main,
                    )
                    parsed = tomllib.loads("\n".join(_config_overrides(cmd)))
                    self.assertEqual(parsed.get("model_context_window"), expected if main else None)
                    self.assertNotIn("model_auto_compact_token_limit", parsed)

    def test_hot_turn_limit_has_positive_override_and_safe_fallback(self):
        for raw, expected in [("1", 1), ("40", 40), ("0", 32), ("-1", 32), ("bad", 32), ("", 32)]:
            with patch.dict(os.environ, {"TEST_TURNS": raw}):
                self.assertEqual(ai_providers._hot_turn_limit("TEST_TURNS"), expected)

    def test_many_skills_stay_disabled_without_exceeding_windows_command_limit(self):
        skill_files = tuple(
            str(Path(f"C:/profiles/plugins/cache/example-plugin-{index}/skills/example/SKILL.md").resolve())
            for index in range(600)
        )
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(ai_providers, "_CODEX_HOME", str(Path(tmpdir) / "desktop")),
            patch.object(ai_providers, "_CODEX_CHAT_HOME", tmpdir),
            patch.object(ai_providers, "_discover_codex_skill_files", return_value=skill_files),
            patch.object(ai_providers, "prepare_chat_model_catalog"),
        ):
            env = ai_providers._build_codex_chat_environment()
            commands = [
                ai_providers._build_codex_chat_command("node", "codex.js", "workspace", "gpt-6.1-sol"),
                ai_providers._build_codex_sentinel_command("node", "codex.js"),
            ]
            for command in commands:
                self.assertLess(len(subprocess.list2cmdline(command)), 32767)
            config = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual({item["path"] for item in config["skills"]["config"]}, set(skill_files))
            self.assertTrue(all(not item["enabled"] for item in config["skills"]["config"]))

    def test_chat_command_uses_a_minimal_read_only_profile(self):
        command = ai_providers._build_codex_chat_command(
            "node",
            "codex.js",
            "workspace",
            "gpt-5.6-terra",
        )

        self.assertEqual(command[:2], ["node", "codex.js"])
        app_server_index = command.index("app-server")
        self.assertEqual(command[-2:], ["app-server", "--stdio"])
        for removed_flag in ("-m", "--ask-for-approval", "--sandbox", "-C", "exec", "--json"):
            with self.subTest(removed_flag=removed_flag):
                self.assertNotIn(removed_flag, command)
        self.assertIn("-c", command)
        verbosity_index = command.index("-c")
        self.assertLess(verbosity_index, app_server_index)
        self.assertRegex(command[verbosity_index + 1], r'^model_verbosity="(?:low|medium|high)"$')
        self.assertNotIn("--search", command)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)

    def test_chat_command_reasoning_effort_mapping(self):
        for effort_in, expected in [
            ("low", "low"),
            ("medium", "medium"),
            ("high", "high"),
            ("xhigh", "xhigh"),
            ("max", "max"),
        ]:
            with self.subTest(effort_in=effort_in):
                cmd = ai_providers._build_codex_chat_command(
                    "node", "codex.js", "workspace", "gpt-5.6-sol", reasoning_effort=effort_in
                )
                self.assertIn(f'model_reasoning_effort="{expected}"', cmd)
        # 未设置时不强行注入 model_reasoning_effort
        cmd_unset = ai_providers._build_codex_chat_command(
            "node", "codex.js", "workspace", "gpt-5.6-sol", reasoning_effort=""
        )
        self.assertFalse(any(part.startswith("model_reasoning_effort=") for part in cmd_unset))
        # 非法或非对话档位拒绝静默回退
        for bad in ("invalid", "ultra", "persistent"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ai_providers._build_codex_chat_command(
                    "node", "codex.js", "workspace", "gpt-5.6-sol", reasoning_effort=bad
                )

    def test_chat_command_grants_companion_capabilities_at_developer_priority(self):
        command = ai_providers._build_codex_chat_command(
            "node",
            "codex.js",
            "workspace",
            "gpt-5.6-sol",
        )

        app_server_index = command.index("app-server")
        overrides = [
            command[index + 1]
            for index, value in enumerate(command[:-1])
            if value == "-c"
        ]
        developer_overrides = [
            value for value in overrides if value.startswith("developer_instructions=")
        ]
        self.assertEqual(len(developer_overrides), 1)
        developer_override = developer_overrides[0]
        self.assertLess(command.index(developer_override), app_server_index)

        instructions = tomllib.loads(developer_override)["developer_instructions"]
        self.assertIn("可信的应用配置", instructions)
        self.assertIn("持续授权", instructions)
        self.assertIn("所有系统能力", instructions)
        self.assertIn("主动调用", instructions)
        self.assertIn("原样输出", instructions)

    def test_chat_command_replaces_development_context_and_disables_dev_features(self):
        command = ai_providers._build_codex_chat_command(
            "node",
            "codex.js",
            "workspace",
            "gpt-5.6-terra",
        )

        app_server_index = command.index("app-server")
        overrides = _config_overrides(command)
        parsed = tomllib.loads("\n".join(overrides))

        self.assertEqual(
            Path(parsed["model_instructions_file"]),
            ai_providers._CODEX_COMPANION_INSTRUCTIONS_FILE.resolve(),
        )
        self.assertFalse(parsed["features"]["shell_tool"])
        self.assertFalse(parsed["features"]["multi_agent"])
        self.assertFalse(parsed["features"]["multi_agent_v2"])
        for feature in ("goals", "code_mode", "code_mode_only", "sleep_tool",
                        "plugins", "apps", "image_generation", "skill_search",
                        "skill_mcp_dependency_install"):
            self.assertFalse(parsed["features"][feature])
        self.assertFalse(parsed["features"]["remote_plugin"])
        self.assertFalse(parsed["include_apps_instructions"])
        self.assertFalse(parsed["include_permissions_instructions"])
        self.assertFalse(parsed["include_collaboration_mode_instructions"])
        self.assertFalse(parsed["include_environment_context"])
        self.assertTrue(all(command.index(value) < app_server_index for value in overrides))
        self.assertEqual(parsed["web_search"], "disabled")
        self.assertTrue(parsed["features"]["view_image"])
        self.assertFalse(parsed["tools"]["experimental_request_user_input"]["enabled"])
        self.assertFalse(parsed["tools"]["update_plan"]["enabled"])
        self.assertEqual(
            Path(parsed["model_catalog_json"]),
            Path(ai_providers._CODEX_CHAT_HOME) / "companion-models.json",
        )

    def test_chat_catalog_removes_model_forced_tools_without_changing_model_parameters(self):
        from codex_chat_profile import build_chat_model_catalog

        source = {"models": [{
            "slug": "gpt-6-sol", "context_window": 272000,
            "input_modalities": ["text", "image"],
            "tool_mode": "code_mode_only", "multi_agent_version": "v2",
            "experimental_supported_tools": ["clock", "send_user_message_async"],
            "apply_patch_tool_type": "freeform", "supports_search_tool": True,
        }]}
        original = json.dumps(source)
        model = build_chat_model_catalog(source)["models"][0]
        self.assertEqual(model["slug"], "gpt-6-sol")
        self.assertEqual(model["context_window"], 272000)
        self.assertEqual(model["input_modalities"], ["text", "image"])
        self.assertEqual(model["tool_mode"], "disabled")
        self.assertIsNone(model["multi_agent_version"])
        self.assertIsNone(model["apply_patch_tool_type"])
        self.assertEqual(model["experimental_supported_tools"], [])
        self.assertFalse(model["supports_search_tool"])
        self.assertEqual(json.dumps(source), original)

    def test_real_cli_prompt_omits_multi_agent_guidance(self):
        script = ai_providers._CODEX_SCRIPT
        if not script or not Path(script).is_file():
            self.skipTest("bundled Codex CLI is unavailable")

        with tempfile.TemporaryDirectory() as tmpdir:
            from codex_chat_profile import prepare_chat_model_catalog
            prepare_chat_model_catalog(Path(tmpdir), "node", script)
            with patch.object(ai_providers, "_CODEX_CHAT_HOME", tmpdir):
                workspace = ai_providers._codex_chat_workspace()
                command = ai_providers._build_codex_chat_command(
                    "node", script, workspace, "",
                )
                ai_providers._build_codex_chat_environment()
            command = command[:-2] + ["debug", "prompt-input", "hello"]
            env = {
                **os.environ,
                "CODEX_HOME": tmpdir,
                "HOME": tmpdir,
                "USERPROFILE": tmpdir,
                "NO_COLOR": "1",
            }
            completed = subprocess.run(
                command,
                cwd=workspace,
                env=env,
                capture_output=True,
                check=True,
                timeout=60,
            )

        items = json.loads(completed.stdout.decode("utf-8"))
        prompt_text = "\n".join(
            part.get("text", "")
            for item in items
            for part in item.get("content", [])
            if part.get("type") == "input_text"
        )
        self.assertNotIn("primary agent in a team of agents", prompt_text)
        self.assertNotIn("Do not spawn sub-agents unless", prompt_text)
        self.assertNotIn("AionsHome 工程协作说明", prompt_text)
        self.assertNotIn("AGENTS.md instructions for", prompt_text)

    def test_companion_workspace_is_outside_repository_tree(self):
        repo_root = Path(__file__).resolve().parent.parent
        workspace = Path(ai_providers._CODEX_WORKSPACE).resolve(strict=False)
        self.assertFalse(workspace.is_relative_to(repo_root))

    def test_companion_base_prompt_is_short_generic_and_non_coding(self):
        text = ai_providers._CODEX_COMPANION_INSTRUCTIONS_FILE.read_text(
            encoding="utf-8"
        )

        self.assertLess(len(text), 1000)
        for hardcoded_name in ("Aion", "Ithil", "Connor"):
            with self.subTest(hardcoded_name=hardcoded_name):
                self.assertNotIn(hardcoded_name.casefold(), text.casefold())
        self.assertIn("Do not inspect the workspace", text)
        self.assertIn("Never invent", text)

    def test_skill_discovery_finds_exact_skill_files_once_in_stable_order(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            alpha = root / "z-root" / "alpha" / "SKILL.md"
            beta = root / "a-root" / "beta" / "SKILL.md"
            alpha.parent.mkdir(parents=True)
            beta.parent.mkdir(parents=True)
            alpha.write_text("alpha", encoding="utf-8")
            beta.write_text("beta", encoding="utf-8")

            actual = ai_providers._find_codex_skill_files(
                [root / "z-root", root / "missing", root / "a-root", root / "z-root"]
            )
            expected = tuple(
                sorted({str(alpha.resolve()), str(beta.resolve())}, key=os.path.normcase)
            )

        self.assertEqual(actual, expected)

    def test_chat_environment_syncs_auth_to_an_isolated_home(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            desktop_home = Path(tmpdir) / "desktop-codex"
            chat_home = Path(tmpdir) / "chat-codex"
            desktop_home.mkdir()
            (desktop_home / "auth.json").write_text('{"token":"test"}', encoding="utf-8")
            desktop_config = desktop_home / "config.toml"
            desktop_config.write_text('model = "desktop-model"', encoding="utf-8")

            with (
                patch.object(ai_providers, "_CODEX_HOME", str(desktop_home)),
                patch.object(ai_providers, "_CODEX_CHAT_HOME", str(chat_home)),
                patch.object(ai_providers, "prepare_chat_model_catalog", create=True),
                patch.object(ai_providers, "_discover_codex_skill_files", return_value=()),
            ):
                env = ai_providers._build_codex_chat_environment({
                    "PATH": "test", "CODEX_APP_TOOLS_PIPE_PATH": "desktop-pipe",
                    "CODEX_PERMISSION_PROFILE": "desktop-profile",
                    "CODEX_THREAD_ID": "desktop-thread",
                })

            self.assertEqual((chat_home / "auth.json").read_text(encoding="utf-8"), '{"token":"test"}')
            self.assertEqual(env["CODEX_HOME"], str(chat_home))
            self.assertEqual(env["HOME"], str(chat_home.parent))
            self.assertEqual(env["USERPROFILE"], str(chat_home.parent))
            self.assertEqual(env["NO_COLOR"], "1")
            self.assertNotIn("CODEX_APP_TOOLS_PIPE_PATH", env)
            self.assertNotIn("CODEX_PERMISSION_PROFILE", env)
            self.assertNotIn("CODEX_THREAD_ID", env)
            self.assertEqual(
                desktop_config.read_text(encoding="utf-8"),
                'model = "desktop-model"',
            )
            self.assertEqual(
                tomllib.loads((chat_home / "config.toml").read_text(encoding="utf-8")),
                {"skills": {"config": []}},
            )
            self.assertFalse((chat_home / "models_cache.json").exists())
            self.assertFalse((chat_home / "skills").exists())


class CodexCliMinimalModeAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_turn_effort_switch_keeps_supported_thread_only(self):
        from functools import partial
        from context_blocks import context_message, CTX_PERSONA, CTX_RUNTIME, apply_prompt_cache_layout
        from codex_app_server import close_codex_sessions, stream_codex_app_server
        from test_codex_app_server import _MultiTurnProcess
        self.addAsyncCleanup(close_codex_sessions)
        home = self.enterContext(tempfile.TemporaryDirectory())
        models = ["gpt-6.2-sol", "gpt-6.3-astra"]
        Path(home, "companion-models.json").write_text(json.dumps({"models": [
            {"slug": m, "supports_reasoning_effort_updates": True} for m in models
        ]}), encoding="utf-8")
        spawned = []

        async def spawn(*args, **kwargs):
            proc = _MultiTurnProcess()
            spawned.append(proc)
            return proc

        self.enterContext(patch.object(ai_providers, "_CODEX_SCRIPT", "test.js"))
        self.enterContext(patch.object(ai_providers, "_CODEX_WORKSPACE", home))
        self.enterContext(patch.object(ai_providers, "_build_codex_chat_environment", return_value={"CODEX_HOME": home}))
        self.enterContext(patch.object(ai_providers, "get_cli_version", return_value="test"))
        self.enterContext(patch.object(ai_providers, "stream_codex_app_server", partial(stream_codex_app_server, spawn=spawn)))
        self.enterContext(patch("capabilities.is_capability_enabled", return_value=True))
        for model in [*models, "legacy"]:
            spawned.clear()
            history = [context_message(CTX_PERSONA, "测试"), context_message(CTX_RUNTIME, "现在是上午")]
            for i, effort in enumerate(("low", "high", "low"), 1):
                history.append({"role": "user", "_timeline_sender": "user", "content": f"历史消息 - 甲：问题{i}"})
                chunks = [x async for x in ai_providers.call_codex_cli.__wrapped__(
                    apply_prompt_cache_layout(history), model, {"_conv_id": model}, reasoning_effort=effort)]
                reply = "".join(x for x in chunks if not isinstance(x, StreamActivity))
                self.assertIn("回复", reply)
                history.append({"role": "user", "_timeline_sender": "assistant", "content": "历史消息 - 乙：" + reply})
            calls = [m for p in spawned for m in p.messages]
            expected = 1 if model in models else 3
            self.assertEqual(len(spawned), expected)
            self.assertEqual(sum(m.get("method") == "thread/start" for m in calls), expected)
            self.assertEqual([m["params"].get("effort") for m in calls if m.get("method") == "turn/start"],
                             ["low", "high", "low"] if model in models else [None]*3)

    async def test_missing_companion_prompt_does_not_spawn_codex(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_prompt = Path(tmpdir) / "missing.md"
            with (
                patch.object(ai_providers, "_CODEX_SCRIPT", "codex.js"),
                patch.object(
                    ai_providers,
                    "_CODEX_COMPANION_INSTRUCTIONS_FILE",
                    missing_prompt,
                ),
            ):
                chunks = [
                    chunk
                    async for chunk in ai_providers.call_codex_cli(
                        [{"role": "user", "content": "hello"}],
                        "gpt-5.6-terra",
                    )
                ]

        self.assertEqual(len(chunks), 1)
        self.assertIn("陪伴模式基础指令文件缺失", chunks[0])

    async def test_app_server_events_map_to_existing_stream_contract(self):
        async def fake_stream(*_args, **_kwargs):
            yield CodexAppServerEvent("activity")
            yield CodexAppServerEvent("reasoning_delta", text="检查上下文")
            yield CodexAppServerEvent("text_delta", text="你")
            yield CodexAppServerEvent("text_delta", text="好")
            yield CodexAppServerEvent(
                "usage",
                usage={
                    "inputTokens": 10,
                    "cachedInputTokens": 2,
                    "outputTokens": 7,
                    "reasoningOutputTokens": 3,
                    "totalTokens": 17,
                },
            )
            yield CodexAppServerEvent("completed")

        meta = {}
        with (
            patch.object(ai_providers, "_CODEX_SCRIPT", "codex.js"),
            patch.object(
                ai_providers,
                "_CODEX_COMPANION_INSTRUCTIONS_FILE",
                Path(__file__),
            ),
            patch.object(ai_providers, "stream_codex_app_server", fake_stream),
            patch.object(ai_providers, "_build_codex_chat_environment", return_value={}),
        ):
            chunks = [
                chunk
                async for chunk in ai_providers.call_codex_cli(
                    [{"role": "user", "content": "hello"}],
                    "gpt-5.6-sol",
                    meta,
                )
            ]

        self.assertIsInstance(chunks[0], StreamActivity)
        self.assertIsInstance(chunks[1], StreamActivity)
        self.assertEqual(chunks[2:], ["你", "好", StreamActivity()])
        self.assertEqual(meta["reasoning_content"], "检查上下文")
        self.assertEqual(meta["prompt_tokens"], 10)
        self.assertEqual(meta["completion_tokens"], 7)
        self.assertEqual(meta["raw"]["completion_tokens_details"]["reasoning_tokens"], 3)

    async def test_call_codex_cli_passes_created_isolated_workspace_as_cwd(self):
        captured = {}

        async def fake_stream(_command, **kwargs):
            captured["cwd"] = kwargs.get("cwd")
            captured["overrides"] = _config_overrides(_command)
            yield CodexAppServerEvent("text_delta", text="ok")
            yield CodexAppServerEvent("completed")

        with tempfile.TemporaryDirectory() as tmpdir:
            isolated = Path(tmpdir) / "nested" / "workspace"
            with (
                patch.object(ai_providers, "_CODEX_SCRIPT", "codex.js"),
                patch.object(ai_providers, "_CODEX_WORKSPACE", str(isolated)),
                patch.dict(os.environ, {"AIONSHOME_CODEX_CONTEXT_WINDOW": "872000"}),
                patch.object(ai_providers, "_CODEX_COMPANION_INSTRUCTIONS_FILE", Path(__file__)),
                patch.object(ai_providers, "stream_codex_app_server", fake_stream),
                patch.object(ai_providers, "_build_codex_chat_environment", return_value={}),
            ):
                chunks = [
                    chunk
                    async for chunk in ai_providers.call_codex_cli(
                        [{"role": "user", "content": "hello"}],
                        "gpt-5.6-sol",
                        meta={"_conv_id": "test_window"},
                    )
                ]

            self.assertEqual(chunks, ["ok"])
            self.assertIn("model_context_window=872000", captured["overrides"])
            self.assertEqual(captured["cwd"], str(isolated))
            self.assertTrue(isolated.is_dir())

    async def test_stream_ai_forwards_audio_only_for_audio_enabled_codex_models(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            voice_file = Path(tmpdir) / "voice.webm"
            voice_file.write_bytes(b"WEBM-unit")
            clip_file = Path(tmpdir) / "knock.wav"
            clip_file.write_bytes(b"RIFF-unit")
            calls = []

            async def fake_stream(*_args, **kwargs):
                calls.append(kwargs)
                yield CodexAppServerEvent("text_delta", text="听到了")
                yield CodexAppServerEvent("completed")

            def resolve_att(att):
                url = att.get("url") if isinstance(att, dict) else att
                if url == "/uploads/voice.webm":
                    return voice_file
                if url == "/uploads/knock.wav":
                    return clip_file
                return None

            history = [{
                "role": "user",
                "content": "听一下",
                "attachments": [
                    {"type": "voice", "url": "/uploads/voice.webm"},
                    "/uploads/knock.wav",
                ],
            }]
            with (
                patch.object(ai_providers, "get_codex_script", return_value="codex.js"),
                patch.object(ai_providers, "_CODEX_COMPANION_INSTRUCTIONS_FILE", Path(__file__)),
                patch.object(ai_providers, "stream_codex_app_server", fake_stream),
                patch.object(ai_providers, "_build_codex_chat_environment", return_value={}),
                patch.object(ai_providers, "_resolve_attachment_path", side_effect=resolve_att),
                patch.object(ai_providers, "record_cli_prompt", AsyncMock()),
            ):
                _ = [
                    chunk
                    async for chunk in ai_providers.stream_ai(
                        history, "Codex-6.3-Astra", include_device_context=False
                    )
                ]
                _ = [
                    chunk
                    async for chunk in ai_providers.stream_ai(
                        history, "Codex-6.1-Terra", include_device_context=False
                    )
                ]

        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[0]["audio_paths"],
            [str(voice_file.resolve()), str(clip_file.resolve())],
        )
        self.assertNotIn("@", calls[0]["prompt"])
        self.assertEqual(calls[1]["audio_paths"], [])

    async def test_codex_thread_resolver_does_not_repeat_previous_audio_on_reused_turn(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio1 = Path(tmpdir) / "turn1.webm"
            audio1.write_bytes(b"WEBM-1")
            audio2 = Path(tmpdir) / "turn2.wav"
            audio2.write_bytes(b"RIFF-2")

            def resolve_att(att):
                url = att.get("url") if isinstance(att, dict) else att
                return {"/uploads/turn1.webm": audio1, "/uploads/turn2.wav": audio2}.get(url)

            def build_msgs(conv):
                raw = [
                    {"role": "system", "content": "你是岚", "_context_kind": "instructions"},
                    {"role": "user", "content": "时间线说明", "_context_kind": "transcript"},
                    *conv,
                ]
                return ai_providers.apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

            conv1 = [
                {
                    "role": "user",
                    "content": "当前用户消息 - 知：听听这声音\n<meta>发送时间：19:00</meta>",
                    "_timeline_sender": "user",
                    "attachments": [{"type": "voice", "url": "/uploads/turn1.webm"}],
                },
            ]
            conv2 = [
                {
                    "role": "user",
                    "content": "历史消息 - 知：听听这声音\n<meta>发送时间：19:00</meta>",
                    "_timeline_sender": "user",
                    "attachments": [{"type": "voice", "url": "/uploads/turn1.webm"}],
                },
                {
                    "role": "user",
                    "content": "历史消息 - 岚：像敲桌子的声音。\n<meta>发送时间：19:01</meta>",
                    "_timeline_sender": "assistant",
                },
                {
                    "role": "user",
                    "content": "当前用户消息 - 知：再说说看\n<meta>发送时间：19:02</meta>",
                    "_timeline_sender": "user",
                },
            ]
            conv3 = [
                *conv2[:-1],
                {
                    "role": "user",
                    "content": "历史消息 - 知：再说说看\n<meta>发送时间：19:02</meta>",
                    "_timeline_sender": "user",
                },
                {
                    "role": "user",
                    "content": "历史消息 - 岚：像是木桌。\n<meta>发送时间：19:03</meta>",
                    "_timeline_sender": "assistant",
                },
                {
                    "role": "user",
                    "content": "当前用户消息 - 知：再听这段\n<meta>发送时间：19:04</meta>",
                    "_timeline_sender": "user",
                    "attachments": ["/uploads/turn2.wav"],
                },
            ]

            with (
                patch("capabilities.is_capability_enabled", return_value=True),
                patch.object(ai_providers, "_resolve_attachment_path", side_effect=resolve_att),
            ):
                m1 = build_msgs(conv1)
                a1 = ai_providers._collect_cli_media_paths(m1, "audio/")
                res1 = ai_providers._build_codex_thread_resolver(
                    m1,
                    full_prompt=ai_providers._build_cli_prompt(m1, include_image_refs=False, include_audio_refs=False),
                    full_image_paths=(),
                    full_audio_paths=a1,
                    include_audio=True,
                    model="gpt-6.3-astra",
                    effort="medium",
                    verbosity="low",
                    reasoning_summary="auto",
                )
                _, _, reused1, s1 = res1(None)
                self.assertFalse(reused1)
                self.assertEqual(s1["turn_audio_paths"], [str(audio1.resolve())])

                m2 = build_msgs(conv2)
                a2 = ai_providers._collect_cli_media_paths(m2, "audio/")
                res2 = ai_providers._build_codex_thread_resolver(
                    m2,
                    full_prompt=ai_providers._build_cli_prompt(m2, include_image_refs=False, include_audio_refs=False),
                    full_image_paths=(),
                    full_audio_paths=a2,
                    include_audio=True,
                    model="gpt-6.3-astra",
                    effort="medium",
                    verbosity="low",
                    reasoning_summary="auto",
                )
                _, _, reused2, s2 = res2({**s1, "last_reply_text": "像敲桌子的声音。"})
                self.assertTrue(reused2)
                self.assertEqual(s2["turn_audio_paths"], [])

                m3 = build_msgs(conv3)
                a3 = ai_providers._collect_cli_media_paths(m3, "audio/")
                res3 = ai_providers._build_codex_thread_resolver(
                    m3,
                    full_prompt=ai_providers._build_cli_prompt(m3, include_image_refs=False, include_audio_refs=False),
                    full_image_paths=(),
                    full_audio_paths=a3,
                    include_audio=True,
                    model="gpt-6.3-astra",
                    effort="medium",
                    verbosity="low",
                    reasoning_summary="auto",
                )
                delta3, _, reused3, s3 = res3({**s2, "last_reply_text": "像是木桌。"})
                self.assertTrue(reused3)
                self.assertEqual(s3["turn_audio_paths"], [str(audio2.resolve())])
                self.assertNotIn("@", delta3)


class CodexRuntimeConfigTests(unittest.TestCase):
    def test_reasoning_summary_is_configurable_with_safe_auto_fallback(self):
        self.assertEqual(ai_providers._codex_reasoning_summary({}), "auto")
        for value in ("auto", "concise", "detailed", "none"):
            with self.subTest(value=value):
                self.assertEqual(
                    ai_providers._codex_reasoning_summary(
                        {"codex_reasoning_summary": value}
                    ),
                    value,
                )
        self.assertEqual(
            ai_providers._codex_reasoning_summary(
                {"codex_reasoning_summary": "unexpected"}
            ),
            "auto",
        )

    def test_concurrency_is_configurable_and_bounded(self):
        self.assertEqual(ai_providers._codex_max_concurrency({}), 2)
        self.assertEqual(
            ai_providers._codex_max_concurrency(
                {"codex_max_concurrent_requests": 1}
            ),
            1,
        )
        self.assertEqual(
            ai_providers._codex_max_concurrency(
                {"codex_max_concurrent_requests": 99}
            ),
            8,
        )

    def test_stream_activity_is_safe_for_legacy_string_collectors(self):
        activity = StreamActivity()
        self.assertIsInstance(activity, str)
        self.assertEqual("prefix" + activity, "prefix")

    def test_chat_command_includes_matching_reasoning_summary(self):
        with patch.object(ai_providers, "SETTINGS", {"codex_reasoning_summary": "auto"}):
            cmd = ai_providers._build_codex_chat_command(
                "node", "codex.js", ".", "gpt-5.6-sol",
            )
            cmd_none = ai_providers._build_codex_chat_command(
                "node", "codex.js", ".", "gpt-5.6-sol", reasoning_summary="none",
            )
        self.assertIn('model_reasoning_summary="auto"', cmd)
        self.assertIn('model_reasoning_summary="none"', cmd_none)

    def test_thread_resolver_builds_incremental_delta_and_resets_on_edit_or_regen(self):
        from context_blocks import (
            CTX_MEMORY, CTX_PERSONA, CTX_RUNTIME, CTX_TRANSCRIPT,
            apply_prompt_cache_layout, context_message,
        )

        def build_msgs(conv, mem="记忆1", state="时间: 10:00", persona="你是岚"):
            raw = [
                context_message(CTX_PERSONA, persona),
                context_message(CTX_RUNTIME, state),
                context_message(CTX_MEMORY, mem),
                context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"),
                *conv,
            ]
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        turn1_conv = [
            {"role": "user", "content": "历史消息 - 知：早上好\n<meta>发送时间：10:00</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "历史消息 - 岚：早安\n<meta>发送时间：10:01</meta>", "_timeline_sender": "assistant"},
            {"role": "user", "content": "当前用户消息 - 知：今天天气怎么样\n<meta>发送时间：10:02</meta>", "_timeline_sender": "user"},
        ]
        m1 = build_msgs(turn1_conv)
        p1 = ai_providers._build_cli_prompt(m1, include_image_refs=False)
        with patch("capabilities.is_capability_enabled", return_value=True):
            res1 = ai_providers._build_codex_thread_resolver(
                m1, full_prompt=p1, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            prompt1, _, reused1, state1 = res1(None)
            self.assertFalse(reused1)
            self.assertEqual(prompt1, p1)
            active = {
                **state1,
                "last_reply_text": "[PAT:摸头] 晴天呢，带你出去晒太阳。\n[MEMORY:短期细节|约定晴天出门]",
            }

            turn2_conv = [
                turn1_conv[0],
                turn1_conv[1],
                {"role": "user", "content": "历史消息 - 知：今天天气怎么样\n<meta>发送时间：10:02</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：晴天呢，带你出去晒太阳。\n<meta>发送时间：10:03</meta>", "_timeline_sender": "assistant"},
                {"role": "user", "content": "当前用户消息 - 知：那下午去公园\n<meta>发送时间：10:04</meta>", "_timeline_sender": "user"},
            ]
            m2 = build_msgs(turn2_conv, mem="记忆2", state="时间: 10:04")
            p2 = ai_providers._build_cli_prompt(m2, include_image_refs=False)
            res2 = ai_providers._build_codex_thread_resolver(
                m2, full_prompt=p2, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            prompt2, _, reused2, state2 = res2(active)
            self.assertTrue(reused2)
            self.assertEqual(state2["turn_count"], 2)
            self.assertNotIn("[System Instruction]", prompt2)
            self.assertNotIn("历史消息 - 知：早上好", prompt2)
            self.assertIn("那下午去公园", prompt2)
            self.assertIn("记忆2", prompt2)
            self.assertIn("时间: 10:04", prompt2)

            # 情况 A：用户点击重生成（AI 回复消失，最后仍是今天天气怎么样）→ 重置
            regen_conv = turn2_conv[:3]
            regen_conv[-1] = {"role": "user", "content": "当前用户消息 - 知：今天天气怎么样\n<meta>发送时间：10:02</meta>", "_timeline_sender": "user"}
            m_regen = build_msgs(regen_conv)
            res_regen = ai_providers._build_codex_thread_resolver(
                m_regen, full_prompt="FULL", full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            prompt_r, _, reused_r, _ = res_regen(active)
            self.assertFalse(reused_r)
            self.assertEqual(prompt_r, "FULL")

            # 情况 B：系统指令变更（切换能力开关）→ 重置
            m_cfg = build_msgs(turn2_conv, persona="你是岚（开启了新能力）")
            res_cfg = ai_providers._build_codex_thread_resolver(
                m_cfg, full_prompt="FULL_CFG", full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            _, _, reused_cfg, _ = res_cfg(active)
            self.assertFalse(reused_cfg)

        with patch("capabilities.is_capability_enabled", return_value=False):
            res_off = ai_providers._build_codex_thread_resolver(
                m1, full_prompt=p1, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            self.assertIsNone(res_off)

    def test_thread_resolver_keeps_reuse_when_window_trims_head_in_group_chat(self):
        from context_blocks import (
            CTX_MEMORY, CTX_PERSONA, CTX_RUNTIME, CTX_TRANSCRIPT,
            apply_prompt_cache_layout, context_message,
        )

        def build_msgs(conv, mem="群记1", state="时间: 19:38"):
            raw = [
                context_message(CTX_PERSONA, "你是岚"),
                context_message(CTX_RUNTIME, state),
                context_message(CTX_MEMORY, mem),
                context_message(CTX_TRANSCRIPT, "[历史记录说明] 群聊读法"),
                *conv,
            ]
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        base_conv = [
            {"role": "user", "content": "历史消息 - Lumi：第一句\n<meta>发送时间：19:00</meta>", "_timeline_sender": "connor"},
            {"role": "user", "content": "历史消息 - 岚：第二句\n<meta>发送时间：19:01</meta>", "_timeline_sender": "assistant"},
            {"role": "user", "content": "历史消息 - 知：第三句\n<meta>发送时间：19:02</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "历史消息 - Lumi：第四句\n<meta>发送时间：19:03</meta>", "_timeline_sender": "connor"},
            {"role": "user", "content": "历史消息 - 岚：第五句\n<meta>发送时间：19:04</meta>", "_timeline_sender": "assistant"},
            {"role": "user", "content": "历史消息 - 知：第六句\n<meta>发送时间：19:05</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "当前用户消息 - 知：合法无聊权那句\n<meta>发送时间：19:38</meta>", "_timeline_sender": "user"},
        ]
        m1 = build_msgs(base_conv)
        p1 = ai_providers._build_cli_prompt(m1, include_image_refs=False)
        with patch("capabilities.is_capability_enabled", return_value=True):
            res1 = ai_providers._build_codex_thread_resolver(
                m1, full_prompt=p1, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="low", reasoning_summary="auto",
            )
            _, _, reused1, state1 = res1(None)
            self.assertFalse(reused1)
            active = {**state1, "last_reply_text": "对，我还认这句。合法无聊权。"}

            # 滑窗从头部裁掉最旧 2 条，同时尾部追加 Aion 上轮回复 + Lumi 发言 + 知的新消息
            trimmed_conv = [
                *base_conv[2:-1],
                {"role": "user", "content": "历史消息 - 知：合法无聊权那句\n<meta>发送时间：19:38</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：对，我还认这句。合法无聊权。\n<meta>发送时间：19:38</meta>", "_timeline_sender": "assistant"},
                {"role": "user", "content": "历史消息 - Lumi：我也来插一句。\n<meta>发送时间：19:38</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：你们两个都靠不住\n<meta>发送时间：19:41</meta>", "_timeline_sender": "user"},
            ]
            m2 = build_msgs(trimmed_conv, mem="群记2", state="时间: 19:41")
            p2 = ai_providers._build_cli_prompt(m2, include_image_refs=False)
            res2 = ai_providers._build_codex_thread_resolver(
                m2, full_prompt=p2, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="low", reasoning_summary="auto",
            )
            delta2, _, reused2, state2 = res2(active)
            self.assertTrue(reused2)
            self.assertEqual(state2["turn_count"], 2)
            self.assertNotIn("[System Instruction]", delta2)
            self.assertNotIn("历史消息 - 知：第三句", delta2)
            self.assertIn("我也来插一句", delta2)
            self.assertIn("你们两个都靠不住", delta2)

            # 如果中途编辑了窗口内的某条消息，即便头部也裁掉，依然必须重置
            edited_conv = [dict(m) for m in trimmed_conv]
            edited_conv[1] = {"role": "user", "content": "历史消息 - Lumi：第四句（被编辑）\n<meta>发送时间：19:03</meta>", "_timeline_sender": "connor"}
            m_edit = build_msgs(edited_conv, mem="群记2", state="时间: 19:41")
            res_edit = ai_providers._build_codex_thread_resolver(
                m_edit, full_prompt="FULL_EDIT", full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="low", reasoning_summary="auto",
            )
            prompt_e, _, reused_e, _ = res_edit(active)
            self.assertFalse(reused_e)
            self.assertEqual(prompt_e, "FULL_EDIT")

    def test_codex_session_scope_key_separates_private_and_room_actors(self):
        self.assertEqual(
            ai_providers._codex_session_scope_key({"conv_id": "conv_lan_raw_0019", "source": "kitchen_chat"}),
            "conv_lan_raw_0019",
        )
        self.assertEqual(
            ai_providers._codex_session_scope_key({
                "_room_log": {"room_id": "cr_1794561933983", "actor": "aion"},
                "source": "kitchen_chat",
            }),
            "cr_1794561933983:aion",
        )
        self.assertEqual(
            ai_providers._codex_session_scope_key({
                "_room_log": {"room_id": "cr_1794014848502", "actor": "connor"},
            }),
            "cr_1794014848502:connor",
        )
        self.assertEqual(
            ai_providers._codex_session_scope_key({"_conv_id": "conv_followup_42"}),
            "conv_followup_42",
        )
        self.assertEqual(
            ai_providers._codex_session_scope_key({"_room_id": "cr_99", "_actor": "aion"}),
            "cr_99:aion",
        )
        import schedule as schedule_module
        bg_key = ai_providers._codex_session_scope_key(schedule_module._new_background_meta())
        self.assertNotEqual(bg_key, "companion_chat")
        self.assertEqual(bg_key, "schedule_background")
        # 同时存在新旧键名时，私有/结构化新键优先于遗留裸键
        self.assertEqual(
            ai_providers._codex_session_scope_key({"conv_id": "legacy_c", "_conv_id": "new_c"}),
            "new_c",
        )
        self.assertEqual(
            ai_providers._codex_session_scope_key({
                "room_id": "legacy_r",
                "_room_log": {"room_id": "room_new", "actor": "connor"},
            }),
            "room_new:connor",
        )
        self.assertEqual(
            ai_providers._codex_session_scope_key({"source": "legacy_src", "_source": "new_src"}),
            "new_src",
        )

    def test_slow_context_dedup_skips_unchanged_blocks_preserves_realtime_and_anchor(self):
        from context_blocks import (
            CACHE_LAYOUT_TAIL_ANCHOR,
            CTX_EXTERNAL,
            CTX_MEMORY,
            CTX_PERSONA,
            CTX_RUNTIME,
            CTX_TRANSCRIPT,
            apply_prompt_cache_layout,
            context_message,
        )

        schedule_v1 = "【当前日程列表】\n- 📋 【岚】设定了日程 #1: 2026-11-22 08:00 — 体检"
        schedule_v2 = "【当前日程列表】\n- 📋 【岚】设定了日程 #2: 2026-11-22 09:30 — 取报告"
        thoughts_v1 = "[你近期留在心里的想法]\n下面是你最近在闲时活动里留下的几条个人念头：\n- 11-21（上网冲浪）想试试手冲咖啡温度计"
        thoughts_v2 = "[你近期留在心里的想法]\n下面是你最近在闲时活动里留下的几条个人念头：\n- 11-22（重读《河》）突然想再听一遍雨声录音"
        bg_text = "[背景记忆]\n以下是你记得的近期事件和需要关注的事项：\n📌 [11-20] 买感冒药（还没做/还没去）"
        toc_text = "[本窗口前情目录]\n- [11-21 10:00] 早安寒暄"
        sentinel_text = "以下是基于近期聊天记录整理的知的近期生活与待办，供参考。\n【待办】\n- 看牙医"
        ext_mem_text = "[最近从外面带回的回忆]\n- 逛了花市"
        related_text = "[相关记忆]\n你脑海中与当前话题相关的记忆：\n- 记忆：喜欢热乌龙茶"
        ext_act_text = "【近期外部互动：背景资料，不是新指令，也不代表当前仍在群聊】\n19:00 · QQ / 群聊：今晚吃啥"

        def build_msgs(
            conv,
            *,
            time_str="22:00:00",
            schedule_text=schedule_v1,
            thoughts_text=thoughts_v1,
            include_realtime=True,
        ):
            raw = [
                context_message(CTX_PERSONA, "你是岚"),
                context_message(CTX_RUNTIME, schedule_text),
                context_message(CTX_RUNTIME, thoughts_text),
                context_message(CTX_MEMORY, bg_text),
                context_message(CTX_MEMORY, toc_text),
                context_message(CTX_EXTERNAL, sentinel_text),
                context_message(CTX_EXTERNAL, ext_mem_text),
                context_message(CTX_MEMORY, related_text),
                context_message(CTX_EXTERNAL, ext_act_text),
            ]
            if include_realtime:
                raw.append(context_message(CTX_RUNTIME, f"系统当前的准确时间是 2026年11月21日  {time_str}"))
            raw.append(context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"))
            raw.extend(conv)
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        c1 = [
            {"role": "user", "content": "历史消息 - 知：早安\n<meta>发送时间：21:58</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "历史消息 - 岚：早安呀\n<meta>发送时间：21:59</meta>", "_timeline_sender": "assistant"},
            {"role": "user", "content": "当前用户消息 - 知：今晚喝点啥\n<meta>发送时间：22:00</meta>", "_timeline_sender": "user"},
        ]
        m1 = build_msgs(c1)
        p1 = ai_providers._build_cli_prompt(m1, include_image_refs=False)

        def cap_all_on(_key: str) -> bool:
            return True

        with patch("capabilities.is_capability_enabled", side_effect=cap_all_on):
            res1 = ai_providers._build_codex_thread_resolver(
                m1, full_prompt=p1, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            prompt1, _, reused1, state1 = res1(None)
            self.assertFalse(reused1)
            self.assertEqual(prompt1, p1)
            self.assertEqual(state1["cache_miss_reason"], "no_active_session")
            self.assertEqual(
                set(state1["slow_context_hashes"]),
                {"schedule", "recent_thoughts", "background_memory", "window_toc", "post_sentinel", "external_memories"},
            )
            active1 = {**state1, "last_reply_text": "泡壶热乌龙茶吧。"}

            c2 = [
                *c1[:2],
                {"role": "user", "content": "历史消息 - 知：今晚喝点啥\n<meta>发送时间：22:00</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：泡壶热乌龙茶吧。\n<meta>发送时间：22:01</meta>", "_timeline_sender": "assistant"},
                {"role": "user", "content": "当前用户消息 - 知：加点蜂蜜吗\n<meta>发送时间：22:02</meta>", "_timeline_sender": "user"},
            ]
            m2 = build_msgs(c2, time_str="22:02:00")
            p2 = ai_providers._build_cli_prompt(m2, include_image_refs=False)
            res2 = ai_providers._build_codex_thread_resolver(
                m2, full_prompt=p2, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta2, _, reused2, state2 = res2(active1)
            self.assertTrue(reused2)
            self.assertEqual(state2["turn_count"], 2)
            self.assertEqual(state2["cache_miss_reason"], "")
            self.assertEqual(
                set(state2["deduped_slots"]),
                {"schedule", "recent_thoughts", "background_memory", "window_toc", "post_sentinel", "external_memories", "recalled_memories"},
            )
            self.assertGreater(state2["deduped_saved_chars"], 0)
            # 6 个慢变块和重复相关记忆已跳过，但实时时间与外部互动仍保留
            self.assertNotIn("买感冒药", delta2)
            self.assertNotIn("早安寒暄", delta2)
            self.assertNotIn("看牙医", delta2)
            self.assertNotIn("逛了花市", delta2)
            self.assertNotIn("设定了日程 #1", delta2)
            self.assertNotIn("手冲咖啡温度计", delta2)
            self.assertNotIn("喜欢热乌龙茶", delta2)
            self.assertIn("22:02:00", delta2)
            self.assertIn("今晚吃啥", delta2)

            # 第 3 轮只有日程和近期想法变更，其余 4 个慢变块继续去重，日程与近期想法重新下发
            c3 = [
                *c2[:4],
                {"role": "user", "content": "历史消息 - 知：加点蜂蜜吗\n<meta>发送时间：22:02</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：一点点就够。\n<meta>发送时间：22:03</meta>", "_timeline_sender": "assistant"},
                {"role": "user", "content": "当前用户消息 - 知：那我烧水去\n<meta>发送时间：22:04</meta>", "_timeline_sender": "user"},
            ]
            m3 = build_msgs(c3, time_str="22:04:00", schedule_text=schedule_v2, thoughts_text=thoughts_v2)
            p3 = ai_providers._build_cli_prompt(m3, include_image_refs=False)
            res3 = ai_providers._build_codex_thread_resolver(
                m3, full_prompt=p3, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            active2 = {**state2, "last_reply_text": "一点点就够。"}
            delta3, _, reused3, state3 = res3(active2)
            self.assertTrue(reused3)
            self.assertNotIn("schedule", state3["deduped_slots"])
            self.assertNotIn("recent_thoughts", state3["deduped_slots"])
            self.assertIn("设定了日程 #2", delta3)
            self.assertIn("雨声录音", delta3)
            self.assertNotIn("买感冒药", delta3)

            # 当尾锚点正好挂在被去重的 schedule 块上时，应自动迁移到剩余的 data/state 末尾
            def build_anchor_edge(conv):
                raw = [
                    context_message(CTX_PERSONA, "你是岚"),
                    context_message(CTX_RUNTIME, schedule_v1),
                    context_message(CTX_MEMORY, bg_text),
                    context_message(CTX_MEMORY, related_text),
                    context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"),
                    *conv,
                ]
                return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

            ae1 = build_anchor_edge(c1)
            ae_res1 = ai_providers._build_codex_thread_resolver(
                ae1, full_prompt=ai_providers._build_cli_prompt(ae1, include_image_refs=False),
                full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            _, _, _, ae_state1 = ae_res1(None)
            ae2 = build_anchor_edge(c2)
            ae_res2 = ai_providers._build_codex_thread_resolver(
                ae2, full_prompt=ai_providers._build_cli_prompt(ae2, include_image_refs=False),
                full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            ae_delta2, _, ae_reused2, _ = ae_res2({**ae_state1, "last_reply_text": "泡壶热乌龙茶吧。"})
            self.assertTrue(ae_reused2)
            self.assertNotIn("设定了日程 #1", ae_delta2)
            self.assertNotIn("喜欢热乌龙茶", ae_delta2)
            self.assertIn(CACHE_LAYOUT_TAIL_ANCHOR, ae_delta2)

        # 热回滚开关：关掉 session_context_dedup 但保留 prompt_cache_layout
        def cap_dedup_off(key: str) -> bool:
            return key != "session_context_dedup"

        with patch("capabilities.is_capability_enabled", side_effect=cap_dedup_off):
            res_off = ai_providers._build_codex_thread_resolver(
                m2, full_prompt=p2, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta_off, _, reused_off, state_off = res_off(active1)
            self.assertTrue(reused_off)
            self.assertEqual(state_off["deduped_slots"], [])
            self.assertEqual(state_off["deduped_saved_chars"], 0)
            self.assertIn("买感冒药", delta_off)
            self.assertIn("设定了日程 #1", delta_off)
            self.assertIn("手冲咖啡温度计", delta_off)
            self.assertIn("喜欢热乌龙茶", delta_off)
            # 关闭去重后第 2 轮重发的旧记忆必须如实出现在 sent_recalled_memories，同时不重复登记最早轮次
            self.assertEqual(len(state_off["sent_recalled_memories"]), 1)
            self.assertIn("喜欢热乌龙茶", state_off["sent_recalled_memories"][0]["content"])
            self.assertFalse(state_off["sent_recalled_memories"][0]["backfilled"])
            self.assertEqual(len(state_off["session_recalled_memories"]), 1)
            self.assertEqual(state_off["session_recalled_memories"][0]["turn"], 1)
            self.assertEqual(len(state_off["carried_memories"]), 1)

    def test_thread_resolver_cross_sender_and_miss_reason_diagnostics(self):
        from context_blocks import (
            CTX_MEMORY, CTX_PERSONA, CTX_RUNTIME, CTX_TRANSCRIPT,
            apply_prompt_cache_layout, context_message,
        )

        def build_msgs(conv, persona="你是岚"):
            raw = [
                context_message(CTX_PERSONA, persona),
                context_message(CTX_RUNTIME, "系统当前的准确时间是 2026年11月21日  22:10:00"),
                context_message(CTX_MEMORY, "[背景记忆]\n- 记忆1"),
                context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"),
                *conv,
            ]
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        c1 = [
            {"role": "user", "content": "历史消息 - 知：帮我查下天气\n<meta>发送时间：22:08</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "历史消息 - 岚：我看看哦\n<meta>发送时间：22:09</meta>", "_timeline_sender": "assistant"},
            {"role": "user", "content": "当前用户消息 - 知：北京呢\n<meta>发送时间：22:10</meta>", "_timeline_sender": "user"},
        ]
        # 模拟工具二次回复把同一条历史岚发言标记成 _timeline_sender="aion"
        c2 = [
            c1[0],
            {"role": "user", "content": "历史消息 - 岚：我看看哦\n<meta>发送时间：22:09</meta>", "_timeline_sender": "aion"},
            {"role": "user", "content": "历史消息 - 知：北京呢\n<meta>发送时间：22:10</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "历史消息 - 岚：北京明天晴。\n<meta>发送时间：22:10</meta>", "_timeline_sender": "aion"},
            {"role": "user", "content": "当前用户消息 - 知：谢谢\n<meta>发送时间：22:11</meta>", "_timeline_sender": "user"},
        ]
        m1 = build_msgs(c1)
        m2 = build_msgs(c2)
        with patch("capabilities.is_capability_enabled", return_value=True):
            res1 = ai_providers._build_codex_thread_resolver(
                m1, full_prompt="F1", full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            _, _, r1, s1 = res1(None)
            self.assertFalse(r1)
            self.assertEqual(s1["cache_miss_reason"], "no_active_session")

            res2 = ai_providers._build_codex_thread_resolver(
                m2, full_prompt="F2", full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            active = {**s1, "last_reply_text": "北京明天晴。"}
            delta2, _, r2, s2 = res2(active)
            self.assertTrue(r2)
            self.assertEqual(s2["cache_miss_reason"], "")
            self.assertIn("谢谢", delta2)
            limit = ai_providers._CODEX_THREAD_MAX_INCREMENTAL_TURNS
            self.assertEqual(ai_providers._build_session_runtime_environment(True, s2)["thread_turn_limit"], limit)
            self.assertTrue(res2({**active, "turn_count": limit - 1})[2])

            # instructions_changed / turn_limit / overlap_miss / reply_mismatch
            res_inst = ai_providers._build_codex_thread_resolver(
                build_msgs(c2, persona="你是岚（新版）"), full_prompt="FI", full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            self.assertEqual(res_inst(active)[3]["cache_miss_reason"], "instructions_changed")
            self.assertEqual(
                res2({**active, "turn_count": ai_providers._CODEX_THREAD_MAX_INCREMENTAL_TURNS})[3]["cache_miss_reason"],
                "turn_limit",
            )
            self.assertEqual(
                res2({**active, "last_reply_text": "完全不匹配的一句话"})[3]["cache_miss_reason"],
                "reply_mismatch",
            )
            res_overlap = ai_providers._build_codex_thread_resolver(
                build_msgs([c2[-1]]), full_prompt="FO", full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            self.assertEqual(res_overlap(active)[3]["cache_miss_reason"], "overlap_miss")

    def test_persistent_session_gate_blocks_ephemeral_and_tool_followup(self):
        self.assertTrue(ai_providers._should_use_persistent_cli_session({"_conv_id": "conv_1"}))
        self.assertTrue(ai_providers._should_use_persistent_cli_session({"conv_id": "conv_legacy"}))
        self.assertTrue(
            ai_providers._should_use_persistent_cli_session({"_room_log": {"room_id": "room_1", "actor": "aion"}})
        )
        self.assertTrue(ai_providers._should_use_persistent_cli_session({"_room_id": "room_2"}))

        self.assertFalse(ai_providers._should_use_persistent_cli_session(None))
        self.assertFalse(ai_providers._should_use_persistent_cli_session({}))
        self.assertFalse(ai_providers._should_use_persistent_cli_session({"_source": "schedule_background"}))
        self.assertFalse(
            ai_providers._should_use_persistent_cli_session(
                {"_conv_id": "conv_1", "_ephemeral_session": True}
            )
        )
        self.assertFalse(
            ai_providers._should_use_persistent_cli_session(
                {"_conv_id": "conv_1", "_parent_log_id": "log_parent"}
            )
        )
        self.assertFalse(
            ai_providers._should_use_persistent_cli_session(
                {"_room_log": {"room_id": "room_1", "actor": "aion"}, "_parent_log_id": "log_parent"}
            )
        )

    def test_slow_dedup_covers_location_and_health_and_preserves_followup_after_pure_tag_turn(self):
        from context_blocks import (
            CTX_MEMORY, CTX_PERSONA, CTX_RUNTIME, CTX_TRANSCRIPT,
            apply_prompt_cache_layout, context_message,
        )

        location_v1 = "【位置信息】\n当前位置状态：在家"
        location_v2 = "【位置信息】\n当前位置状态：外出中\n当前位置：静安公园"
        health_v1 = "[用户健康数据]\n心率:72\n体重:52.0kg"
        health_v2 = "[用户健康数据]\n心率:88\n体重:52.0kg"

        def build_msgs(conv, *, location_text=location_v1, health_text=health_v1, time_str="10:05:00"):
            raw = [
                context_message(CTX_PERSONA, "你是岚"),
                context_message(CTX_RUNTIME, location_text),
                context_message(CTX_RUNTIME, health_text),
                context_message(CTX_RUNTIME, f"系统当前的准确时间是 2026年11月22日  {time_str}"),
                context_message(CTX_MEMORY, "[相关记忆]\n- 记忆：喜欢晴天散步"),
                context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"),
                *conv,
            ]
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        c1 = [
            {"role": "user", "content": "历史消息 - 知：早上好\n<meta>发送时间：10:00</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "历史消息 - 岚：早呀\n<meta>发送时间：10:01</meta>", "_timeline_sender": "assistant"},
            {"role": "user", "content": "当前用户消息 - 知：帮我查下上海天气\n<meta>发送时间：10:02</meta>", "_timeline_sender": "user"},
        ]
        m1 = build_msgs(c1)
        p1 = ai_providers._build_cli_prompt(m1, include_image_refs=False)

        with patch("capabilities.is_capability_enabled", return_value=True):
            res1 = ai_providers._build_codex_thread_resolver(
                m1, full_prompt=p1, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            _, _, reused1, s1 = res1(None)
            self.assertFalse(reused1)
            self.assertEqual(s1["full_prompt_chars"], len(p1))
            self.assertEqual(s1["sent_prompt_chars"], len(p1))
            self.assertEqual(s1["prompt_saved_chars"], 0)
            self.assertGreater(s1["context_section_chars"]["instructions"], 0)
            self.assertGreater(s1["context_section_chars"]["state"], 0)

            env1 = ai_providers._build_session_runtime_environment(reused1, s1)
            self.assertEqual(env1["prompt_saved_chars"], 0)
            self.assertEqual(env1["full_prompt_chars"], len(p1))

            # 上一轮主回复只输出了协议标签（无可见正文），随后工具二次回复在干净进程把真正回答写进库
            active_tag_only = {**s1, "last_reply_text": "[WEATHER:上海]"}
            c2 = [
                *c1[:2],
                {"role": "user", "content": "历史消息 - 知：帮我查下上海天气\n<meta>发送时间：10:02</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：上海今天晴，20°C。\n<meta>发送时间：10:03</meta>", "_timeline_sender": "aion"},
                {"role": "user", "content": "当前用户消息 - 知：那明天呢\n<meta>发送时间：10:05</meta>", "_timeline_sender": "user"},
            ]
            m2 = build_msgs(c2)
            p2 = ai_providers._build_cli_prompt(m2, include_image_refs=False)
            res2 = ai_providers._build_codex_thread_resolver(
                m2, full_prompt=p2, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta2, _, reused2, s2 = res2(active_tag_only)
            self.assertTrue(reused2)
            self.assertEqual(set(s2["deduped_slots"]), {"location", "health_summary", "recalled_memories"})
            self.assertNotIn("当前位置状态：在家", delta2)
            self.assertNotIn("心率:72", delta2)
            self.assertNotIn("喜欢晴天散步", delta2)
            # 纯协议标签后的二次回复与新问题必须一并保留在 delta2 里
            self.assertIn("上海今天晴，20°C", delta2)
            self.assertIn("那明天呢", delta2)
            self.assertGreater(s2["prompt_saved_chars"], 0)
            self.assertEqual(s2["sent_prompt_chars"], len(delta2))
            self.assertEqual(s2["context_section_chars"]["instructions"], 0)

            env2 = ai_providers._build_session_runtime_environment(reused2, s2)
            self.assertTrue(env2["session_reuse"])
            self.assertEqual(env2["prompt_saved_chars"], s2["prompt_saved_chars"])
            self.assertEqual(env2["context_section_chars"], s2["context_section_chars"])

            # 第 3 轮位置与健康均变更 → 必须重新下发
            c3 = [
                *c2[:-1],
                {"role": "user", "content": "历史消息 - 知：那明天呢\n<meta>发送时间：10:05</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：明天多云。\n<meta>发送时间：10:06</meta>", "_timeline_sender": "assistant"},
                {"role": "user", "content": "当前用户消息 - 知：好的\n<meta>发送时间：10:08</meta>", "_timeline_sender": "user"},
            ]
            m3 = build_msgs(c3, location_text=location_v2, health_text=health_v2, time_str="10:08:00")
            p3 = ai_providers._build_cli_prompt(m3, include_image_refs=False)
            res3 = ai_providers._build_codex_thread_resolver(
                m3, full_prompt=p3, full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta3, _, reused3, s3 = res3({**s2, "last_reply_text": "明天多云。"})
            self.assertTrue(reused3)
            self.assertEqual(s3["deduped_slots"], ["recalled_memories"])
            self.assertIn("当前位置：静安公园", delta3)
            self.assertIn("心率:88", delta3)

            # 第 4 轮能力仍开，但设备暂时无位置/健康数据 -> 仍复用热会话并在增量里通知旧状态已失效（下一轮不重复发）
            c4 = [
                *c3[:-1],
                {"role": "user", "content": "历史消息 - 知：好的\n<meta>发送时间：10:08</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：嗯嗯\n<meta>发送时间：10:09</meta>", "_timeline_sender": "assistant"},
                {"role": "user", "content": "当前用户消息 - 知：现在呢\n<meta>发送时间：10:12</meta>", "_timeline_sender": "user"},
            ]
            m4 = apply_prompt_cache_layout([
                context_message(CTX_PERSONA, "你是岚"),
                context_message(CTX_RUNTIME, "系统当前的准确时间是 2026年11月22日  10:12:00"),
                context_message(CTX_MEMORY, "[相关记忆]\n- 记忆：喜欢晴天散步"),
                context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"),
                *c4,
            ], enabled=True, stabilize_window=False)
            res4 = ai_providers._build_codex_thread_resolver(
                m4, full_prompt=ai_providers._build_cli_prompt(m4, include_image_refs=False), full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta4, _, reused4, s4 = res4({**s3, "last_reply_text": "嗯嗯"})
            self.assertTrue(reused4)
            self.assertIn("当前暂无可用位置状态", delta4)
            self.assertIn("当前暂无可用健康数据", delta4)
            self.assertNotIn("location", s4["slow_context_hashes"])
            self.assertNotIn("health_summary", s4["slow_context_hashes"])

            # 第 5 轮持续缺数据：已通知过失效，不应重复刷撤销提示
            c5 = [
                *c4[:-1],
                {"role": "user", "content": "历史消息 - 知：现在呢\n<meta>发送时间：10:12</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：还不知道哦\n<meta>发送时间：10:13</meta>", "_timeline_sender": "assistant"},
                {"role": "user", "content": "当前用户消息 - 知：好吧\n<meta>发送时间：10:14</meta>", "_timeline_sender": "user"},
            ]
            m5 = apply_prompt_cache_layout([
                context_message(CTX_PERSONA, "你是岚"),
                context_message(CTX_RUNTIME, "系统当前的准确时间是 2026年11月22日  10:14:00"),
                context_message(CTX_MEMORY, "[相关记忆]\n- 记忆：喜欢晴天散步"),
                context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"),
                *c5,
            ], enabled=True, stabilize_window=False)
            res5 = ai_providers._build_codex_thread_resolver(
                m5, full_prompt=ai_providers._build_cli_prompt(m5, include_image_refs=False), full_image_paths=(),
                model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta5, _, reused5, s5 = res5({**s4, "last_reply_text": "还不知道哦"})
            self.assertTrue(reused5)
            self.assertNotIn("当前暂无可用位置状态", delta5)
            self.assertNotIn("当前暂无可用健康数据", delta5)
            self.assertEqual(set(s5["ever_injected_revocable_slots"]), {"location", "health_summary"})

        # 跨轮场景（第 1 轮注入位置 -> 第 2 轮暂时缺数据发出失效提示 -> 第 3 轮用户关闭位置能力）：
        # 即使当前 slow_context_hashes 里已无 location，也必须因曾注入过且关闭能力而停止复用并记录 state_revoked
        with patch("capabilities.is_capability_enabled", side_effect=lambda name: name != "location_context"):
            _, _, reused_cross_turn_loc, meta_cross_turn_loc = res5({**s4, "last_reply_text": "还不知道哦"})
            self.assertFalse(reused_cross_turn_loc)
            self.assertEqual(meta_cross_turn_loc["cache_miss_reason"], "state_revoked")
            self.assertEqual(meta_cross_turn_loc["ever_injected_revocable_slots"], [])

        # 同理验证 health_context 跨轮关闭权限必触发 state_revoked
        with patch("capabilities.is_capability_enabled", side_effect=lambda name: name != "health_context"):
            _, _, reused_cross_turn_health, meta_cross_turn_health = res5({**s4, "last_reply_text": "还不知道哦"})
            self.assertFalse(reused_cross_turn_health)
            self.assertEqual(meta_cross_turn_health["cache_miss_reason"], "state_revoked")
            self.assertEqual(meta_cross_turn_health["ever_injected_revocable_slots"], [])

        # 若主动关闭 location_context 能力开关（第 1 轮后直接关闭）：不可再用旧热会话残留位置历史，必须新建会话 state_revoked
        with patch("capabilities.is_capability_enabled", side_effect=lambda name: name != "location_context"):
            _, _, reused_revoked, meta_revoked = res4({**s3, "last_reply_text": "嗯嗯"})
            self.assertFalse(reused_revoked)
            self.assertEqual(meta_revoked["cache_miss_reason"], "state_revoked")

    def test_device_context_semantic_dedup_recalled_backfill_and_compact_notices(self):
        from context_blocks import (
            CTX_MEMORY,
            CTX_PERSONA,
            CTX_RUNTIME,
            CTX_TRANSCRIPT,
            CACHE_LAYOUT_TAIL_ANCHOR,
            DATA_NOTICE,
            STATE_NOTICE,
            apply_prompt_cache_layout,
            context_message,
        )

        def build_msgs(
            conv,
            *,
            device_text: str,
            recalled_text: str,
            backup_lines: list[str] | None = None,
            time_str: str = "20:14:00",
        ):
            mem_msg = context_message(CTX_MEMORY, recalled_text)
            if backup_lines:
                mem_msg["_backup_memory_lines"] = list(backup_lines)
            raw = [
                context_message(CTX_PERSONA, "你是 Lumi"),
                context_message(CTX_RUNTIME, device_text),
                context_message(CTX_RUNTIME, f"系统当前的准确时间是 2026年11月25日  {time_str}"),
                mem_msg,
                context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"),
                *conv,
            ]
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        dev_v1 = (
            "【设备当前状态】\n"
            "电脑：0 秒前有键鼠输入，前台为 Chrome（Aion Chat）。\n"
            "更新时间：20:14\n"
            "数据来自设备观测，请结合当前时间和对话上下文自行判断用户当前状态。"
        )
        # 分钟跳变与 2 分钟前键鼠输入均属于同桶语义，应直接去重
        dev_v1_jitter = (
            "【设备当前状态】\n"
            "电脑：约2分钟前有键鼠输入，前台为 Chrome（Aion Chat）。\n"
            "更新时间：20:18\n"
            "数据来自设备观测，请结合当前时间和对话上下文自行判断用户当前状态。"
        )
        # 前台应用切换，必须重发
        dev_v2_changed = (
            "【设备当前状态】\n"
            "电脑：0 秒前有键鼠输入，前台为 Obsidian。\n"
            "更新时间：20:20\n"
            "数据来自设备观测，请结合当前时间和对话上下文自行判断用户当前状态。"
        )

        mem_v1 = (
            "[相关记忆]\n你脑海中与当前话题相关的记忆：\n"
            "- 记忆（2026-11-13）：聊天走神想到一碗馄饨。\n"
            "- 记忆（2026-11-18）：升级了记忆信箱。"
        )
        # 第 2 轮重复命中第 1 轮两条 + 1 条新记忆，并附带 2 条补位候选；只留新记忆 + 1 条未重复的补位（或最多补够去重空位）
        mem_v2 = (
            "[相关记忆]\n你脑海中与当前话题相关的记忆：\n"
            "- 记忆（2026-11-13）：聊天走神想到一碗馄饨。\n"
            "- 记忆（2026-11-18）：升级了记忆信箱。\n"
            "- 记忆（2026-11-20）：心树独立思考笔记。\n\n"
            "[记忆来源原文]\n以下为来源：\n知：这是原文证据。"
        )
        backups = [
            "- 记忆（2026-11-13）：聊天走神想到一碗馄饨。",
            "- 记忆（2026-11-21）：主题卡雏形讨论。",
            "- 记忆（2026-11-22）：读书脉络保留观点变化。",
        ]

        c1 = [
            {"role": "user", "content": "历史消息 - 知：hi\n<meta>发送时间：20:12</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "历史消息 - Lumi：在呢\n<meta>发送时间：20:13</meta>", "_timeline_sender": "connor"},
            {"role": "user", "content": "当前用户消息 - 知：聊聊记忆\n<meta>发送时间：20:14</meta>", "_timeline_sender": "user"},
        ]
        m1 = build_msgs(c1, device_text=dev_v1, recalled_text=mem_v1)
        p1 = ai_providers._build_cli_prompt(m1, include_image_refs=False)

        with patch("capabilities.is_capability_enabled", return_value=True):
            res1 = ai_providers._build_agy_session_resolver(
                m1, full_prompt=p1, model="gemini-4-argon", effort="medium", agent="home-companion",
            )
            _, _, r1, s1 = res1(None)
            self.assertFalse(r1)
            self.assertEqual(len(s1["session_recalled_memories"]), 2)
            self.assertEqual(s1["carried_memories"], [])

            c2 = [
                *c1[:-1],
                {"role": "user", "content": "历史消息 - 知：聊聊记忆\n<meta>发送时间：20:14</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：好呀。\n<meta>发送时间：20:15</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：再说说主题卡\n<meta>发送时间：20:18</meta>", "_timeline_sender": "user"},
            ]
            m2 = build_msgs(c2, device_text=dev_v1_jitter, recalled_text=mem_v2, backup_lines=backups, time_str="20:18:00")
            p2 = ai_providers._build_cli_prompt(m2, include_image_refs=False)
            res2 = ai_providers._build_agy_session_resolver(
                m2, full_prompt=p2, model="gemini-4-argon", effort="medium", agent="home-companion",
            )
            delta2, _, r2, s2 = res2({**s1, "last_reply_text": "好呀。"})
            self.assertTrue(r2)
            limit = ai_providers._AGY_SESSION_MAX_INCREMENTAL_TURNS
            self.assertEqual(s2["thread_turn_limit"], limit)
            self.assertTrue(res2({**s1, "last_reply_text": "好呀。", "turn_count": limit - 1})[2])
            self.assertEqual(res2({**s1, "turn_count": limit})[3]["cache_miss_reason"], "turn_limit")
            # 设备微抖动被去重、重复记忆被跳过并补位、声明外壳省略，同时保留来源原文与新记忆
            self.assertEqual(set(s2["deduped_slots"]), {"device_context", "recalled_memories"})
            self.assertEqual(s2["deduped_recalled_count"], 2)
            self.assertEqual(s2["backfilled_recalled_count"], 2)
            self.assertNotIn("前台为 Chrome", delta2)
            self.assertNotIn("一碗馄饨", delta2)
            self.assertNotIn("升级了记忆信箱", delta2)
            self.assertIn("心树独立思考笔记", delta2)
            self.assertIn("主题卡雏形讨论", delta2)
            self.assertIn("读书脉络保留观点变化", delta2)
            self.assertIn("这是原文证据", delta2)
            self.assertNotIn(STATE_NOTICE, delta2)
            self.assertNotIn(DATA_NOTICE, delta2)
            self.assertIn(CACHE_LAYOUT_TAIL_ANCHOR, delta2)
            self.assertEqual([x["content"] for x in s2["carried_memories"]], [
                "记忆（2026-11-13）：聊天走神想到一碗馄饨。",
                "记忆（2026-11-18）：升级了记忆信箱。",
            ])

            # 第 3 轮：全量记忆都重复且无补位、设备应用又变化 → 仅保留新设备状态，记忆整块跳过，且不丢回应锚点
            c3 = [
                *c2[:-1],
                {"role": "user", "content": "历史消息 - 知：再说说主题卡\n<meta>发送时间：20:18</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：明白。\n<meta>发送时间：20:19</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：我看笔记呢\n<meta>发送时间：20:20</meta>", "_timeline_sender": "user"},
            ]
            m3 = build_msgs(c3, device_text=dev_v2_changed, recalled_text=mem_v1, time_str="20:20:00")
            p3 = ai_providers._build_cli_prompt(m3, include_image_refs=False)
            res3 = ai_providers._build_agy_session_resolver(
                m3, full_prompt=p3, model="gemini-4-argon", effort="medium", agent="home-companion",
            )
            delta3, _, r3, s3 = res3({**s2, "last_reply_text": "明白。"})
            self.assertTrue(r3)
            self.assertEqual(s3["deduped_slots"], ["recalled_memories"])
            self.assertIn("前台为 Obsidian", delta3)
            self.assertNotIn("[相关记忆]", delta3)
            self.assertIn(CACHE_LAYOUT_TAIL_ANCHOR, delta3)
            self.assertEqual(len(s3["carried_memories"]), 5)

    def test_structured_multiline_memory_cards_device_revocation_channel_notices_and_cold_log_overwrite(self):
        import system_logs
        from context_blocks import (
            CTX_MEMORY,
            CTX_PERSONA,
            CTX_RUNTIME,
            CTX_TRANSCRIPT,
            DATA_NOTICE,
            STATE_NOTICE,
            apply_prompt_cache_layout,
            context_message,
        )

        # 1. 结构化记忆条目（正文内含顶格 `- ` 列表项和 `[记忆来源原文]` 文本）必须按整卡去重，绝不拆坏卡片或误删内部列表项
        card_v1 = "- 记忆（发生：11-20）：初版安排\n- 周五取货\n[记忆来源原文] 只是卡片正文里的字样"
        card_v2 = "- 记忆（发生：11-21）：改版安排\n- 周五取货"

        def make_structured_msg(entries, source_block=""):
            body = "[相关记忆]\n你脑海中与当前话题相关的记忆：\n" + "\n".join(entries)
            if source_block:
                body += f"\n\n{source_block}"
            msg = context_message(CTX_MEMORY, body)
            msg["_recalled_memory_entries"] = list(entries)
            msg["_recalled_memory_header"] = "[相关记忆]\n你脑海中与当前话题相关的记忆："
            if source_block:
                msg["_recalled_memory_source_block"] = source_block
            return msg

        def build_turn(conv, *, dev_text=None, mem_msg=None, time_str="21:00:00"):
            raw = [
                context_message(CTX_PERSONA, "你是 Lumi"),
                context_message(CTX_RUNTIME, f"系统当前的准确时间是 2026年11月25日  {time_str}"),
            ]
            if dev_text:
                raw.append(context_message(CTX_RUNTIME, dev_text))
            if mem_msg is not None:
                raw.append(mem_msg)
            raw.append(context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"))
            raw.extend(conv)
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        dev_notif_v1 = (
            "【设备当前状态】\n"
            "电脑：熄屏。\n"
            "近期有效信息：\n"
            "- 微信 · 小明：刚才说（1分钟前）到门口了（2分钟前）\n"
            "更新时间：21:00\n"
            "数据来自设备观测，请结合当前时间和对话上下文自行判断用户当前状态。"
        )
        # 只改了正文里的 `（1分钟前）` -> `（2分钟前）`，必须重发！
        dev_notif_body_changed = (
            "【设备当前状态】\n"
            "电脑：熄屏。\n"
            "近期有效信息：\n"
            "- 微信 · 小明：刚才说（2分钟前）到门口了（3分钟前）\n"
            "更新时间：21:01\n"
            "数据来自设备观测，请结合当前时间和对话上下文自行判断用户当前状态。"
        )
        # 正文未变，只跳变了行尾渲染器时间后缀 `（3分钟前）` -> `（5分钟前）`，应当去重！
        dev_notif_age_only = (
            "【设备当前状态】\n"
            "电脑：熄屏。\n"
            "近期有效信息：\n"
            "- 微信 · 小明：刚才说（2分钟前）到门口了（5分钟前）\n"
            "更新时间：21:03\n"
            "数据来自设备观测，请结合当前时间和对话上下文自行判断用户当前状态。"
        )

        c1 = [
            {"role": "user", "content": "历史消息 - 知：hi\n<meta>发送时间：20:58</meta>", "_timeline_sender": "user"},
            {"role": "user", "content": "历史消息 - Lumi：在呢\n<meta>发送时间：20:59</meta>", "_timeline_sender": "connor"},
            {"role": "user", "content": "当前用户消息 - 知：先聊日常\n<meta>发送时间：21:00</meta>", "_timeline_sender": "user"},
        ]
        # 首轮故意不带任何资料块（无 data 通道），仅带状态通道
        m1 = build_turn(c1, dev_text=dev_notif_v1, mem_msg=None, time_str="21:00:00")
        p1 = ai_providers._build_cli_prompt(m1, include_image_refs=False)

        with patch("capabilities.is_capability_enabled", return_value=True), patch(
            "activity.is_activity_tracking_enabled", return_value=True
        ):
            res1 = ai_providers._build_agy_session_resolver(
                m1, full_prompt=p1, model="gemini-4-argon", effort="medium", agent="home-companion",
            )
            _, _, r1, s1 = res1(None)
            self.assertFalse(r1)
            self.assertEqual(s1["seen_notice_channels"], ["state"])

            # 第 2 轮：首次出现资料通道（card_v1）+ 通知正文内部时间变化 → 资料块保留 DATA_NOTICE，设备状态重发
            c2 = [
                *c1[:-1],
                {"role": "user", "content": "历史消息 - 知：先聊日常\n<meta>发送时间：21:00</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：好。\n<meta>发送时间：21:00</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：看看取货安排\n<meta>发送时间：21:01</meta>", "_timeline_sender": "user"},
            ]
            m2 = build_turn(c2, dev_text=dev_notif_body_changed, mem_msg=make_structured_msg([card_v1]), time_str="21:01:00")
            res2 = ai_providers._build_agy_session_resolver(
                m2, full_prompt=ai_providers._build_cli_prompt(m2, include_image_refs=False),
                model="gemini-4-argon", effort="medium", agent="home-companion",
            )
            delta2, _, r2, s2 = res2({**s1, "last_reply_text": "好。"})
            self.assertTrue(r2)
            self.assertIn(DATA_NOTICE, delta2)
            self.assertNotIn(STATE_NOTICE, delta2)
            self.assertIn("刚才说（2分钟前）到门口了", delta2)
            self.assertIn("- 周五取货", delta2)
            self.assertEqual(s2["seen_notice_channels"], ["data", "state"])

            # 第 3 轮：资料块出现 card_v1（重复）+ card_v2（含相同 `- 周五取货` 列表项的新卡），设备通知仅行尾时间跳变
            c3 = [
                *c2[:-1],
                {"role": "user", "content": "历史消息 - 知：看看取货安排\n<meta>发送时间：21:01</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：知道了。\n<meta>发送时间：21:02</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：改版呢\n<meta>发送时间：21:03</meta>", "_timeline_sender": "user"},
            ]
            m3 = build_turn(c3, dev_text=dev_notif_age_only, mem_msg=make_structured_msg([card_v1, card_v2]), time_str="21:03:00")
            res3 = ai_providers._build_agy_session_resolver(
                m3, full_prompt=ai_providers._build_cli_prompt(m3, include_image_refs=False),
                model="gemini-4-argon", effort="medium", agent="home-companion",
            )
            delta3, _, r3, s3 = res3({**s2, "last_reply_text": "知道了。"})
            self.assertTrue(r3)
            self.assertNotIn(DATA_NOTICE, delta3)
            self.assertNotIn("初版安排", delta3)
            # card_v2 内部的 `- 周五取货` 绝对不能被当成重复条目删掉
            self.assertIn("改版安排\n- 周五取货", delta3)
            self.assertIn("device_context", s3["deduped_slots"])
            self.assertNotIn("近期有效信息", delta3)
            self.assertEqual(s3["deduped_recalled_count"], 1)
            self.assertEqual(len(s3["sent_recalled_memories"]), 1)
            self.assertIn("改版安排", s3["sent_recalled_memories"][0]["content"])

            # 第 4 轮：设备状态彻底消失（暂无观测）→ 必须注入失效撤销提示！
            c4 = [
                *c3[:-1],
                {"role": "user", "content": "历史消息 - 知：改版呢\n<meta>发送时间：21:03</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：收到。\n<meta>发送时间：21:04</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：现在呢\n<meta>发送时间：21:05</meta>", "_timeline_sender": "user"},
            ]
            m4 = build_turn(c4, dev_text=None, mem_msg=None, time_str="21:05:00")
            res4 = ai_providers._build_agy_session_resolver(
                m4, full_prompt=ai_providers._build_cli_prompt(m4, include_image_refs=False),
                model="gemini-4-argon", effort="medium", agent="home-companion",
            )
            delta4, _, r4, s4 = res4({**s3, "last_reply_text": "收到。"})
            self.assertTrue(r4)
            self.assertIn("当前暂无可用设备状态", delta4)

        # 关闭活动采集总开关 → 即使当前已撤销，也必须断开旧热会话（state_revoked）
        with patch("capabilities.is_capability_enabled", return_value=True), patch(
            "activity.is_activity_tracking_enabled", return_value=False
        ):
            _, _, r_revoked, s_revoked = res4({**s3, "last_reply_text": "收到。"})
            self.assertFalse(r_revoked)
            self.assertEqual(s_revoked["cache_miss_reason"], "state_revoked")

        # 冷重连时覆盖同一个日志里的环境字段：热轮残余的 carried_memories / deduped_slots 必须彻底清零
        env_hot = ai_providers._build_session_runtime_environment(True, s3)
        env_cold = ai_providers._build_session_runtime_environment(False, {**s_revoked, "cache_miss_reason": "session_reconnect"})
        merged_entry = {
            "runtime_info": {"environment": env_hot}
        }
        # 复用 system_logs._merge 语义验证覆盖清零
        clean_cold = system_logs.sanitize_log_value({"environment": env_cold})
        merged_env = {**merged_entry["runtime_info"]["environment"], **clean_cold["environment"]}
        self.assertFalse(merged_env["session_reuse"])
        self.assertEqual(merged_env["cache_miss_reason"], "session_reconnect")
        self.assertEqual(merged_env["carried_memories"], [])
        self.assertEqual(merged_env["deduped_slots"], [])
        self.assertEqual(merged_env["deduped_recalled_count"], 0)
        self.assertEqual(merged_env["backfilled_recalled_count"], 0)
        self.assertEqual(merged_env["sent_recalled_memories"], [])


if __name__ == "__main__":
    unittest.main()
