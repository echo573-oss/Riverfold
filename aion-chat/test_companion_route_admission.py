"""方案 C 最小安全实现专项保护：隔离陪伴线路准入、三处安全加固与跨居民隔离。

全部使用隔离临时目录、协议替身与故障注入，不联网、不调用真实外部 CLI/API、不接触真实数据目录。
"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import ai_providers
import antigravity_acp as acp
import codex_app_server
import config
import resident_admin
import resident_memory
import resident_runtime
import resident_scenes as scenes
import residents as r
from routes import chatroom as room_routes
from test_resident_direct import CHE, MAN, REGISTERED, _DirectCase
from test_resident_group import GUEST, TWIN, GroupBase, PERCEPTION, PRIVATE_MEMORY, PRIVATE_TEXT

try:
    import tomllib
except ImportError:  # pragma: no cover
    import tomli as tomllib


MIXED_MODELS = {
    "DeepSeek V4.1 Flash": {"provider": "deepseek", "model": "deepseek-flash"},
    "Codex-5.6-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"},
    "AGY ACP · Gemini Argon": {"provider": "antigravity_acp", "model": "gemini-4-argon"},
    "Kiro ACP · Claude Opus 5.5": {"provider": "kiro_acp", "model": "claude-opus-5.5"},
    "AGY · Gemini 4 Hydrogen": {"provider": "antigravity_cli", "model": "gemini-4-hydrogen"},
    "CLI-3.1pro": {"provider": "gemini_cli", "model": "gemini-3.1-pro"},
    "Coding-Dev": {"provider": "coding_agent", "model": "dev"},
}


class _FakeStdin:
    def __init__(self):
        self.messages = []
        self.closed = False

    def write(self, data: bytes):
        for line in data.decode("utf-8").splitlines():
            if line.strip():
                self.messages.append(json.loads(line))

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class _ScriptedCodexProcess:
    """最小 Codex App Server 协议替身：按收到的 JSON-RPC 请求回放指定事件序列。"""

    def __init__(self, turn_events_factory):
        self._turn_events_factory = turn_events_factory
        self.stdin = _FakeStdin()
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode = None
        self.killed = False
        self._turn_index = 0

        orig_write = self.stdin.write

        def hooked_write(data: bytes):
            before = len(self.stdin.messages)
            orig_write(data)
            for msg in self.stdin.messages[before:]:
                self._handle(msg)

        self.stdin.write = hooked_write

    def _emit(self, payload: dict):
        self.stdout.feed_data((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))

    def _handle(self, msg: dict):
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "initialize":
            self._emit({"id": req_id, "result": {"userAgent": "codex-stub/1.0"}})
        elif method == "thread/start":
            self._emit({"id": req_id, "result": {"thread": {"id": "thr-1"}, "model": "gpt-5.6-sol"}})
        elif method == "turn/start":
            self._turn_index += 1
            turn_id = f"turn-{self._turn_index}"
            self._emit({"id": req_id, "result": {"turn": {"id": turn_id}}})
            for event in self._turn_events_factory(self._turn_index, msg.get("params") or {}):
                self._emit(event)

    async def wait(self):
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()
            self.stderr.feed_eof()
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()


class CodexPreExecutionGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await codex_app_server.close_codex_sessions()

    def test_isolated_companion_disables_view_image_trims_dev_prompt_and_strips_env_secrets(self):
        cmd_full = ai_providers._build_codex_chat_command("node", "codex.js", "ws", "gpt-5.6-sol")
        cmd_iso = ai_providers._build_codex_chat_command(
            "node", "codex.js", "ws", "gpt-5.6-sol", allow_view_image=False,
        )
        overrides_full = [cmd_full[i + 1] for i in range(len(cmd_full) - 1) if cmd_full[i] == "-c"]
        overrides_iso = [cmd_iso[i + 1] for i in range(len(cmd_iso) - 1) if cmd_iso[i] == "-c"]
        self.assertTrue(tomllib.loads("\n".join(overrides_full))["features"]["view_image"])
        self.assertFalse(tomllib.loads("\n".join(overrides_iso))["features"]["view_image"])

        dev_full, _ = ai_providers._split_codex_chat_messages([{"role": "system", "content": "人设"}])
        dev_iso, _ = ai_providers._split_codex_chat_messages(
            [{"role": "system", "content": "人设"}], isolated_companion=True,
        )
        self.assertIn("持续授权你使用【系统能力】中列出的能力", dev_full)
        self.assertNotIn("持续授权", dev_iso)
        self.assertIn("不要调用任何工具", dev_iso)

        with tempfile.TemporaryDirectory(dir=r"D:\Temp" if Path(r"D:\Temp").is_dir() else None) as td:
            with patch.object(ai_providers, "_CODEX_CHAT_HOME", td), \
                    patch.object(ai_providers, "_CODEX_SCRIPT", None):
                env = ai_providers._build_codex_chat_environment({
                    "PATH": "C:\\bin",
                    "DEEPSEEK_API_KEY": "sk-secret-ds",
                    "AIONSHOME_302_API_KEY": "sk-secret-302",
                    "OPENAI_API_KEY": "sk-secret-openai",
                    "CODEX_API_KEY": "sk-secret-codex",
                    "MINIMAX_API_KEY": "sk-secret-mm",
                    "DTMAAS_API_KEY": "sk-secret-dt",
                    "AIONSHOME_DTMAAS_API_KEY": "sk-secret-dt2",
                })
        for key in ("DEEPSEEK_API_KEY", "AIONSHOME_302_API_KEY", "OPENAI_API_KEY",
                    "CODEX_API_KEY", "MINIMAX_API_KEY", "DTMAAS_API_KEY", "AIONSHOME_DTMAAS_API_KEY"):
            self.assertNotIn(key, env)

    async def test_server_approval_and_tool_requests_are_rejected_before_execution_without_retry(self):
        blocked_methods = (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "item/permissions/requestApproval",
            "item/tool/call",
            "item/tool/requestUserInput",
            "mcpServer/elicitation/request",
            "applyPatchApproval",
            "execCommandApproval",
        )
        for method in blocked_methods:
            with self.subTest(method=method):
                spawns = []

                async def spawn(*_args, **_kwargs):
                    proc = _ScriptedCodexProcess(lambda _i, _p: [
                        {"id": 77, "method": method, "params": {"command": "cat chat.db"}},
                        {"method": "item/agentMessage/delta", "params": {"delta": "不应输出"}},
                        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
                    ])
                    spawns.append(proc)
                    return proc

                with self.assertRaises(codex_app_server.CodexAppServerError) as caught:
                    async for _ in codex_app_server.stream_codex_app_server(
                        ["node", "codex.js", "app-server", "--stdio"],
                        env={}, cwd="ws", model="gpt-5.6-sol", prompt="hi",
                        image_paths=[], reasoning_summary="none",
                        session_key=f"block-{method}", spawn=spawn,
                    ):
                        pass
                self.assertEqual(caught.exception.error_code, "permission_denied")
                self.assertEqual(caught.exception.source, "native_tool_blocked")
                self.assertEqual(len(spawns), 1, "权限拒绝不得静默重试")
                replies = [m for m in spawns[0].stdin.messages if m.get("id") == 77 and "error" in m]
                self.assertEqual(len(replies), 1, "必须在执行前向服务端返回 JSON-RPC 拒绝")
                self.assertEqual(replies[0]["error"]["code"], -32601)
                self.assertTrue(spawns[0].stdin.closed)

    async def test_unauthorized_native_item_aborts_on_item_started_and_item_completed(self):
        for stage in ("item/started", "item/completed"):
            for item_type in ("commandExecution", "fileChange", "mcpToolCall", "imageView", "webSearch", "imageGeneration"):
                with self.subTest(stage=stage, item_type=item_type):
                    spawns = []

                    async def spawn(*_args, **_kwargs):
                        proc = _ScriptedCodexProcess(lambda _i, _p: [
                            {"method": stage, "params": {"item": {"id": "it1", "type": item_type, "command": "dir"}}},
                            {"method": "item/agentMessage/delta", "params": {"delta": "越界后正文"}},
                            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
                        ])
                        spawns.append(proc)
                        return proc

                    emitted = []
                    with self.assertRaises(codex_app_server.CodexAppServerError) as caught:
                        async for ev in codex_app_server.stream_codex_app_server(
                            ["node", "codex.js", "app-server", "--stdio"],
                            env={}, cwd="ws", model="gpt-5.6-sol", prompt="hi",
                            image_paths=[], reasoning_summary="none",
                            session_key=f"item-{stage}-{item_type}", spawn=spawn,
                        ):
                            if ev.kind == "text_delta":
                                emitted.append(ev.text)
                    self.assertEqual(caught.exception.error_code, "permission_denied")
                    self.assertEqual(emitted, [], "拦截后不得继续放出后续正文")
                    self.assertEqual(len(spawns), 1, "不得静默重试")
                    self.assertTrue(any(m.get("method") == "turn/interrupt" for m in spawns[0].stdin.messages))

    async def test_benign_companion_items_and_explicit_image_gen_still_succeed(self):
        async def spawn_chat(*_args, **_kwargs):
            return _ScriptedCodexProcess(lambda _i, _p: [
                {"method": "item/started", "params": {"item": {"id": "u1", "type": "userMessage"}}},
                {"method": "item/started", "params": {"item": {"id": "r1", "type": "reasoning"}}},
                {"method": "item/started", "params": {"item": {"id": "a1", "type": "agentMessage"}}},
                {"method": "item/agentMessage/delta", "params": {"delta": "正常回复"}},
                {"method": "item/completed", "params": {"item": {"id": "c1", "type": "contextCompaction"}}},
                {"method": "item/completed", "params": {"item": {"id": "a1", "type": "agentMessage", "text": "正常回复"}}},
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ])

        chunks = [
            ev.text async for ev in codex_app_server.stream_codex_app_server(
                ["node", "codex.js", "app-server", "--stdio"],
                env={}, cwd="ws", model="gpt-5.6-sol", prompt="hi",
                image_paths=[], reasoning_summary="none", spawn=spawn_chat,
            )
            if ev.kind == "text_delta"
        ]
        self.assertEqual("".join(chunks), "正常回复")

    async def test_full_chat_keeps_view_image_while_other_native_tools_stay_blocked(self):
        """复审回归：原两人完整权限聊天启动时开着 view_image（如 Lumi 查看浏览器截图），看图不能被当越界中止；
        放行看图后命令、改文件等其余原生工具照样执行前拦截。"""
        def view_then(extra):
            return lambda _i, _p: [
                {"method": "item/started", "params": {"item": {"id": "v1", "type": "imageView", "path": "shot.png"}}},
                {"method": "item/completed", "params": {"item": {"id": "v1", "type": "imageView", "path": "shot.png"}}},
                *extra,
                {"method": "item/agentMessage/delta", "params": {"delta": "看到截图了"}},
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ]

        async def spawn_view(*_args, **_kwargs):
            return _ScriptedCodexProcess(view_then([]))

        chunks = [
            ev.text async for ev in codex_app_server.stream_codex_app_server(
                ["node", "codex.js", "app-server", "--stdio"],
                env={}, cwd="ws", model="gpt-5.6-sol", prompt="hi",
                image_paths=[], reasoning_summary="none", allow_image_view=True, spawn=spawn_view,
            )
            if ev.kind == "text_delta"
        ]
        self.assertEqual("".join(chunks), "看到截图了")

        async def spawn_cmd(*_args, **_kwargs):
            return _ScriptedCodexProcess(view_then([
                {"method": "item/started", "params": {"item": {"id": "c1", "type": "commandExecution", "command": "dir"}}},
            ]))

        with self.assertRaises(codex_app_server.CodexAppServerError) as caught:
            async for _ in codex_app_server.stream_codex_app_server(
                ["node", "codex.js", "app-server", "--stdio"],
                env={}, cwd="ws", model="gpt-5.6-sol", prompt="hi",
                image_paths=[], reasoning_summary="none", allow_image_view=True, spawn=spawn_cmd,
            ):
                pass
        self.assertEqual(caught.exception.error_code, "permission_denied")

    async def test_call_codex_cli_matches_image_view_allowance_to_launch_flag(self):
        """完整权限聊天：启动开 view_image 且放行看图；隔离陪伴：启动关 view_image 且不放行。两处必须一致。"""
        captured = []

        async def fake_stream(command, **kwargs):
            overrides = [command[i + 1] for i in range(len(command) - 1) if command[i] == "-c"]
            captured.append((tomllib.loads("\n".join(overrides))["features"]["view_image"], kwargs))
            yield codex_app_server.CodexAppServerEvent("text_delta", text="好")
            yield codex_app_server.CodexAppServerEvent("completed")

        with patch.object(ai_providers, "get_codex_script", return_value="codex.js"), \
                patch.object(ai_providers, "_CODEX_COMPANION_INSTRUCTIONS_FILE", Path(__file__)), \
                patch.object(ai_providers, "stream_codex_app_server", fake_stream), \
                patch.object(ai_providers, "_build_codex_chat_environment", return_value={}), \
                patch.object(ai_providers, "get_cli_version", AsyncMock(return_value="test")), \
                patch.object(ai_providers, "record_cli_prompt", AsyncMock()):
            for meta in ({}, {"_isolated_companion": True}):
                async for _ in ai_providers.call_codex_cli([{"role": "user", "content": "hi"}], "gpt-5.6-sol", meta=meta):
                    pass
        (full_flag, full_kwargs), (iso_flag, iso_kwargs) = captured
        self.assertIs(full_flag, True)
        self.assertIs(full_kwargs["forbid_native_tools"], True)
        self.assertIs(full_kwargs["allow_image_view"], True)
        self.assertIs(iso_flag, False)
        self.assertIs(iso_kwargs["forbid_native_tools"], True)
        self.assertIs(iso_kwargs["allow_image_view"], False)


class AgyAcpIsolationTests(unittest.IsolatedAsyncioTestCase):
    def test_chat_workspace_is_always_outside_repo_and_live_data_dir(self):
        repo_root = config.BASE_DIR.parent.resolve()
        live_data = config.LIVE_DATA_DIR.resolve()
        ws_test = acp.chat_workspace()
        self.assertFalse(ws_test.is_relative_to(repo_root), ws_test)
        self.assertFalse(ws_test.is_relative_to(live_data), ws_test)
        # 模拟生产进程（_is_test_process=False）：同样必须落在仓库与真实数据目录之外。
        with tempfile.TemporaryDirectory(dir=r"D:\Temp" if Path(r"D:\Temp").is_dir() else None) as fake_local:
            with patch.object(config, "_is_test_process", return_value=False), \
                    patch.dict(os.environ, {"LOCALAPPDATA": fake_local}):
                ws_prod = acp.chat_workspace()
            self.assertEqual(ws_prod, (Path(fake_local) / "AionsHome" / "antigravity-acp").resolve())
            self.assertFalse(ws_prod.is_relative_to(repo_root))
            self.assertFalse(ws_prod.is_relative_to(live_data))
        # 即使测试里 DATA_DIR 意外指回真实目录，也不允许落进仓库。
        with tempfile.TemporaryDirectory(dir=r"D:\Temp" if Path(r"D:\Temp").is_dir() else None) as fake_local:
            with patch.object(config, "DATA_DIR", config.LIVE_DATA_DIR), \
                    patch.dict(os.environ, {"LOCALAPPDATA": fake_local}):
                ws_guard = acp.chat_workspace()
            self.assertFalse(ws_guard.is_relative_to(repo_root))
            self.assertFalse(ws_guard.is_relative_to(live_data))

    async def test_stream_actually_launches_agy_in_the_isolated_workspace(self):
        """复审补测：不只看 chat_workspace() 本身，还要确认 stream() 真用它当 cwd（生产路径分支）。"""
        seen = {}

        class _Stop(Exception):
            pass

        def prepare(ws, **_kwargs):
            seen["prepared"] = Path(ws)
            return Path(ws)

        async def spawn(*_args, **kwargs):
            seen["cwd"] = Path(kwargs["cwd"])
            raise _Stop()

        with tempfile.TemporaryDirectory(dir=r"D:\Temp" if Path(r"D:\Temp").is_dir() else None) as fake_local:
            expected = (Path(fake_local) / "AionsHome" / "antigravity-acp").resolve()
            with patch.object(config, "_is_test_process", return_value=False), \
                    patch.dict(os.environ, {"LOCALAPPDATA": fake_local}), \
                    patch.object(acp.agy, "find_binary", return_value="agy"), \
                    patch.object(acp.agy, "require_chat_permissions"), \
                    patch.object(acp.agy, "prepare_chat_workspace", side_effect=prepare), \
                    patch.object(acp.agy, "_cli_env", return_value={}), \
                    patch.object(acp.asyncio, "create_subprocess_exec", side_effect=spawn), \
                    patch.object(acp, "record_cli_prompt", new_callable=AsyncMock):
                with self.assertRaises(_Stop):
                    async for _ in acp.stream("hello", "gemini-4-argon", "low", timeout=3):
                        pass
        self.assertEqual(seen["prepared"], expected)
        self.assertEqual(seen["cwd"], expected)

    def test_acp_env_strips_provider_api_keys(self):
        with patch.object(acp.agy, "_cli_env", return_value={
            "PATH": "C:\\bin",
            "NO_COLOR": "1",
            "DEEPSEEK_API_KEY": "sk-secret-ds",
            "AIONSHOME_302_API_KEY": "sk-secret-302",
            "OPENAI_API_KEY": "sk-secret-openai",
        }):
            env = acp._acp_env()
        self.assertEqual(env, {"PATH": "C:\\bin", "NO_COLOR": "1"})

    async def test_permission_request_alone_aborts_immediately_in_text_mode(self):
        from test_antigravity_acp import _Wire

        class _PermissionOnlyWire(_Wire):
            def write(self, wire):
                req = json.loads(wire)
                self.requests.append(req)
                if req.get("method") == "session/prompt":
                    self._message(id=99, method="session/request_permission", params={})
                    return
                self.requests.pop()
                super().write(wire)

        wires = []
        with tempfile.TemporaryDirectory(dir=r"D:\Temp" if Path(r"D:\Temp").is_dir() else None) as td:
            box = Path(td)

            async def spawn(*args, **kwargs):
                w = _PermissionOnlyWire(0, workspace=Path(kwargs["cwd"]))
                wires.append(w)
                return w

            async def terminate(w):
                await w.terminate()

            with patch.object(acp.agy, "find_binary", return_value="agy"), \
                    patch.object(acp.agy, "require_chat_permissions"), \
                    patch.object(acp.agy, "prepare_chat_workspace", side_effect=lambda ws, **_: box), \
                    patch.object(acp.agy, "_cli_env", return_value={}), \
                    patch.object(acp.asyncio, "create_subprocess_exec", side_effect=spawn), \
                    patch.object(acp, "terminate_process_tree", side_effect=terminate), \
                    patch.object(acp, "record_cli_prompt", new_callable=AsyncMock):
                with self.assertRaisesRegex(acp.agy.AntigravityError, "不允许原生工具"):
                    async for _ in acp.stream("hello", "gemini-4-argon", "low", timeout=3):
                        pass
        self.assertEqual(len(wires), 1)
        self.assertIn({"jsonrpc": "2.0", "id": 99, "result": {"outcome": {"outcome": "cancelled"}}}, wires[0].requests)
        self.assertEqual(wires[0].returncode, 0)


class HotSessionRosterInvalidationTests(unittest.TestCase):
    """验证成员版本变化、退出重进、停用与同名居民替换时，Codex / AGY ACP / Kiro ACP 热会话均强制冷启动。"""

    def _messages(self, *, second_turn: bool = False):
        base = [
            {"role": "system", "content": "人设：你是测试角色", "_ctx": "persona"},
            {"role": "system", "content": "[群聊说明]\n参与者：用户、你、小满。", "_ctx": "rules"},
            {"role": "system", "content": "时间线读法", "_ctx": "transcript"},
            {"role": "user", "content": "第一句", "_timeline_sender": "user"},
        ]
        if second_turn:
            base.extend([
                {"role": "assistant", "content": "第一轮回答", "_timeline_sender": "aion"},
                {"role": "user", "content": "第二句", "_timeline_sender": "user"},
            ])
        return base

    def _run_resolver_pair(self, harness: str, sig1, sig2):
        m1 = self._messages(second_turn=False)
        m2 = self._messages(second_turn=True)

        def make(messages, roster_sig):
            if harness == "codex_cli":
                dev, rem = ai_providers._split_codex_chat_messages(messages, isolated_companion=True)
                return ai_providers._build_codex_thread_resolver(
                    rem, full_prompt="full", full_image_paths=(), model="gpt-5.6-sol",
                    effort="low", verbosity="high", reasoning_summary="none",
                    developer_instructions=dev, roster_signature=roster_sig, isolated_companion=True,
                )
            if harness == "antigravity_acp":
                return ai_providers._build_agy_session_resolver(
                    messages, full_prompt="full", model="gemini-4-argon", effort="medium",
                    agent="home-companion", allow_delta_images=True, roster_signature=roster_sig,
                )
            return ai_providers._build_cli_session_resolver(
                messages, capability_name="kiro_session_cache", max_incremental_turns=32,
                full_prompt="full", full_image_paths=(),
                sig_extra={"provider": "kiro_acp", "model": "claude-opus-5.5", "effort": "medium"},
                roster_signature=roster_sig,
            )

        r1 = make(m1, sig1)
        _, _, reused1, meta1 = r1(None)
        self.assertFalse(reused1)
        active = {**meta1, "last_reply_text": "第一轮回答"}
        r2 = make(m2, sig2)
        _, _, reused2, meta2 = r2(active)
        return reused2, meta2.get("cache_miss_reason")

    def test_all_three_harnesses_reuse_on_same_roster_and_invalidate_on_any_change(self):
        same = [3, ["user", "aion", GUEST], ["aion", GUEST]]
        cases = [
            ("成员未变可复用", same, same, True, ""),
            ("新成员加入", same, [4, ["user", "aion", GUEST, TWIN], ["aion", GUEST, TWIN]], False, "instructions_changed"),
            ("成员退出", same, [4, ["user", "aion"], ["aion"]], False, "instructions_changed"),
            ("退出后重进（名单相同但版本递增）", same, [5, ["user", "aion", GUEST], ["aion", GUEST]], False, "instructions_changed"),
            ("同名居民替换（群聊说明文字相同但 ID 与版本不同）", same, [5, ["user", "aion", TWIN], ["aion", TWIN]], False, "instructions_changed"),
            ("居民停用（未退房但 speakers 变化）", same, [3, ["user", "aion", GUEST], ["aion"]], False, "instructions_changed"),
        ]
        for harness in ("codex_cli", "antigravity_acp", "kiro_acp"):
            for label, s1, s2, expect_reuse, expect_reason in cases:
                with self.subTest(harness=harness, case=label):
                    reused, reason = self._run_resolver_pair(harness, s1, s2)
                    self.assertEqual((reused, reason), (expect_reuse, expect_reason))


class HarnessRosterSignatureWiringTests(unittest.IsolatedAsyncioTestCase):
    """复审补测：三条 Harness 的真实调用入口都把房间成员签名交给热会话解析器（只测解析器不够，接线漏掉也会复用旧会话）。"""

    SIG = [7, ["user", "aion", GUEST], ["aion", GUEST]]

    def _meta(self, actor):
        return {"_room_log": {"room_id": "room-x", "msg_id": "m1", "actor": actor}, "_roster_signature": list(self.SIG)}

    async def _drain(self, agen):
        async for _ in agen:
            pass

    async def test_codex_agy_acp_and_kiro_entries_pass_roster_signature(self):
        seen = {}
        real = ai_providers._build_cli_session_resolver

        def recording(messages, **kwargs):
            seen.setdefault(kwargs.get("capability_name"), []).append(kwargs.get("roster_signature"))
            return real(messages, **kwargs)

        async def fake_agy(*_args, **_kwargs):
            yield "text", "好"

        async def fake_kiro(*_args, **_kwargs):
            yield "text", "好"

        async def fake_codex(*_args, **_kwargs):
            yield codex_app_server.CodexAppServerEvent("text_delta", text="好")
            yield codex_app_server.CodexAppServerEvent("completed")

        msgs = [{"role": "user", "content": "你好", "_timeline_sender": "user"}]
        with patch.object(ai_providers, "_build_cli_session_resolver", side_effect=recording), \
                patch.object(ai_providers.antigravity_acp, "stream", fake_agy), \
                patch.object(ai_providers.kiro_acp, "stream", fake_kiro), \
                patch.object(ai_providers, "stream_codex_app_server", fake_codex), \
                patch.object(ai_providers, "get_codex_script", return_value="codex.js"), \
                patch.object(ai_providers, "_CODEX_COMPANION_INSTRUCTIONS_FILE", Path(__file__)), \
                patch.object(ai_providers, "_build_codex_chat_environment", return_value={}), \
                patch.object(ai_providers, "get_cli_version", AsyncMock(return_value="test")), \
                patch.object(ai_providers, "record_cli_prompt", AsyncMock()):
            await self._drain(ai_providers.call_antigravity_acp(list(msgs), "gemini-4-argon", self._meta("aion")))
            await self._drain(ai_providers._stream_kiro_acp(list(msgs), (), "claude-opus-5.5", self._meta(GUEST), timeout=5))
            await self._drain(ai_providers.call_codex_cli(list(msgs), "gpt-5.6-sol", self._meta("connor")))
        self.assertEqual(seen.get("agy_session_cache"), [self.SIG])
        self.assertEqual(seen.get("kiro_session_cache"), [self.SIG])
        self.assertEqual(seen.get("prompt_cache_layout"), [self.SIG])


class MixedRoundtableEndToEndTests(GroupBase):
    """同一扩员圆桌混用 API、Codex、AGY ACP、Kiro ACP，保持人格/隐私/热会话隔离。"""

    async def test_roundtable_mixes_all_four_isolated_companion_routes(self):
        reg = [
            {"id": GUEST, "name": "小满", "active": True, "persona": "小满的人格：爱折纸", "route": "Kiro ACP · Claude Opus 5.5"},
            {"id": TWIN, "name": "小麦", "active": True, "persona": "小麦的人格：爱画画", "route": "DeepSeek V4.1 Flash"},
        ]
        self.register(reg)
        r.reload_directory()
        await self.set_model("A", r.PRIMARY, "AGY ACP · Gemini Argon")
        await self.set_model("A", r.COMPANION, "Codex")
        captured_meta = {}
        orig_stream = self.cr.stream_ai

        async def recording_stream(messages, model, meta=None, *args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            captured_meta[actor] = dict(meta or {})
            async for chunk in orig_stream(messages, model, meta, *args, **kwargs):
                yield chunk

        cfg_codex = {"connor_name": "乙", "connor_model": "Codex", "aion_model": "AGY ACP · Gemini Argon", "reply_order": "aion"}
        with patch.dict(config.MODELS, MIXED_MODELS, clear=True), \
                patch.object(self.cr, "load_chatroom_config", lambda: cfg_codex), \
                patch.object(self.cr, "stream_ai", recording_stream):
            await self.drain(self.cr.trigger_ai_chat("A", self.cr.AiChatTrigger(rounds=1)))

        by_actor = {f["actor"]: f for f in self.frames}
        self.assertEqual(set(by_actor), {r.PRIMARY, r.COMPANION, GUEST, TWIN})
        self.assertEqual(by_actor[r.PRIMARY]["model"], "AGY ACP · Gemini Argon")
        self.assertEqual(by_actor[r.COMPANION]["model"], "Codex-5.6-Sol")
        self.assertEqual(by_actor[GUEST]["model"], "Kiro ACP · Claude Opus 5.5")
        self.assertEqual(by_actor[TWIN]["model"], "DeepSeek V4.1 Flash")

        # 每位居民的热会话隔离键独立，且全部携带 _isolated_companion=True 与 _roster_signature，无设备感知与隐私泄漏。
        scope_keys = set()
        for actor, frame in by_actor.items():
            meta = captured_meta[actor]
            self.assertIs(frame["kwargs"].get("include_device_context"), False, actor)
            self.assertIs(meta.get("_isolated_companion"), True, actor)
            self.assertIsInstance(meta.get("_roster_signature"), list, actor)
            scope_keys.add(ai_providers._codex_session_scope_key(meta))
            self.assertNotIn(PERCEPTION, frame["prompt"], actor)
            self.assertNotIn(PRIVATE_MEMORY, frame["prompt"], actor)
            self.assertNotIn(PRIVATE_TEXT, frame["prompt"], actor)
        self.assertEqual(len(scope_keys), 4)
        self.assertIn("小满的人格：爱折纸", by_actor[GUEST]["prompt"])
        self.assertNotIn("小麦的人格", by_actor[GUEST]["prompt"])
        self.assertIn("小麦的人格：爱画画", by_actor[TWIN]["prompt"])
        self.assertNotIn("小满的人格", by_actor[TWIN]["prompt"])

    async def test_lumi_codex_alias_fails_explicitly_when_no_codex_cli_model_registered(self):
        no_codex = {k: v for k, v in MIXED_MODELS.items() if v["provider"] != "codex_cli"}
        expanded = await self.cr._room_roster("A")
        with patch.dict(config.MODELS, no_codex, clear=True):
            with self.assertRaises(resident_runtime.RouteError):
                self.cr._reply_route(r.COMPANION, "Codex", expanded, False)


class NewResidentDirectAndDigestHarnessTests(_DirectCase):
    """新居民单聊与后台记忆整理全面兼容 Codex / AGY ACP / Kiro ACP / API，且拒绝未核验线路。"""

    def _write_registry(self, entries):
        (self.tmp_root / r.DIRECTORY_FILE).write_text(
            json.dumps({"residents": entries}, ensure_ascii=False), encoding="utf-8",
        )
        r.reload_directory()

    async def test_direct_chat_and_background_digest_work_across_all_admitted_harnesses(self):
        for route_key in ("Codex-5.6-Sol", "AGY ACP · Gemini Argon", "Kiro ACP · Claude Opus 5.5", "DeepSeek V4.1 Flash"):
            with self.subTest(route=route_key):
                updated = [{**entry, "route": route_key} if entry["id"] == MAN else entry for entry in REGISTERED]
                self._write_registry(updated)
                with patch.dict(config.MODELS, MIXED_MODELS, clear=True):
                    self.calls.clear()
                    dm = (await self.open_dm(MAN))["id"]
                    await self.send(dm, f"用 {route_key} 聊聊")
                    call = self.call(MAN)
                    self.assertEqual(call["key"], route_key)
                    self.assertIs(call["meta"].get("_isolated_companion"), True)
                    self.assertIsInstance(call["meta"].get("_roster_signature"), list)

                    # 后台记忆整理走同一套准入，且隔离标记 + 一次性会话 + 无设备感知。
                    captured = []

                    async def fake_stream(messages, key, meta=None, **kwargs):
                        captured.append((key, kwargs.get("include_device_context"), dict(meta or {})))
                        msg_id = (await self.messages(dm))[-1][0]
                        yield json.dumps({"memories": [{
                            "content": f"用 {route_key} 聊过",
                            "keywords": ["线路"],
                            "importance": 3,
                            "memory_type": "long_term",
                            "source_message_ids": [f"chatroom:{msg_id}"],
                        }]}, ensure_ascii=False)

                    with patch("ai_providers.stream_ai", fake_stream), \
                            patch("ai_providers._save_model_raw_response"):
                        res = await resident_memory.digest(MAN, minimum=1)
                    self.assertTrue(res["ok"], res)
                    self.assertEqual(len(captured), 1)
                    used_key, dev_ctx, digest_meta = captured[0]
                    self.assertEqual(used_key, route_key)
                    self.assertIs(dev_ctx, False)
                    self.assertIs(digest_meta.get("_isolated_companion"), True)
                    self.assertIs(digest_meta.get("_ephemeral_session"), True)

        # 隐藏/废弃/未审计线路在整理时依然显式拒绝，不调用模型。
        for bad_route in ("AGY · Gemini 4 Hydrogen", "CLI-3.1pro", "Coding-Dev", "missing-route"):
            with self.subTest(bad_route=bad_route):
                updated = [{**entry, "route": bad_route} if entry["id"] == CHE else entry for entry in REGISTERED]
                self._write_registry(updated)
                with patch.dict(config.MODELS, MIXED_MODELS, clear=True):
                    with self.assertRaises(resident_runtime.RouteError):
                        await resident_memory.digest(CHE, minimum=1)


if __name__ == "__main__":
    unittest.main()
