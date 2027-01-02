import unittest
from pathlib import Path
from unittest.mock import patch

import config
import vertex_cache_diagnostics as diag
from ai_providers import StreamActivity, call_vertex, stream_ai
from routes.settings import SettingsUpdate, get_settings, update_settings


class _FakeStreamResponse:
    def __init__(self, lines, status_code=200):
        self._lines = list(lines)
        self.status_code = status_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return b""


class _FakeAsyncClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def stream(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.response


class VertexExpressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig_vertex_key = config.SETTINGS.get("vertex_key")
        self._orig_effort = config.SETTINGS.get("siwc_reasoning_effort")

    def tearDown(self):
        if self._orig_vertex_key is None:
            config.SETTINGS.pop("vertex_key", None)
        else:
            config.SETTINGS["vertex_key"] = self._orig_vertex_key
        if self._orig_effort is None:
            config.SETTINGS.pop("siwc_reasoning_effort", None)
        else:
            config.SETTINGS["siwc_reasoning_effort"] = self._orig_effort
        config.refresh_custom_models()

    async def test_cache_diagnostics_compare_sse_without_changing_usage_or_request(self):
        lines = [
            'data: {"usageMetadata":{"cachedContentTokenCount":7000,"promptTokenCount":9500}}',
            'data: {"candidates":[{"content":{"parts":[{"text":"答复"}]}}]}',
            'data: {"usageMetadata":{"cachedContentTokenCount":8200}}',
            'data: {"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":9500,"totalTokenCount":9520}}',
        ]
        client = _FakeAsyncClient(_FakeStreamResponse(lines))
        meta = {"_conv_id": "test-vertex"}
        with (patch.dict(diag._previous, clear=True),
              patch("ai_providers._vertex_endpoint", return_value=(
                  "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-4-argon:streamGenerateContent", {})),
              patch("ai_providers.httpx.AsyncClient", return_value=client),
              patch("system_logs._publish") as publish):
            output = [c async for c in call_vertex([{"role": "user", "content": "测试"}], "gemini-4-argon", meta)]
        self.assertEqual(output, ["答复"])
        self.assertEqual(meta["raw"], {"promptTokenCount": 9500, "totalTokenCount": 9520})
        self.assertNotIn("diagnostics", str(client.calls[0][1]["json"]))
        self.assertNotIn("cachedContent", client.calls[0][1]["json"])
        info = publish.call_args.args[0]["runtime_info"]["environment"]["vertex_cache_diagnostics"]
        self.assertEqual(info["usage_chunk_count"], 3)
        self.assertTrue(info["cached_field_seen"])
        self.assertEqual(info["first_cached_tokens"], 7000)
        self.assertEqual(info["max_cached_tokens"], 8200)
        self.assertIsNone(info["final_cached_tokens"])
        self.assertTrue(info["cached_field_disappeared"])

    def test_cache_diagnostics_missing_zero_and_late_count(self):
        info = diag.start({}, "model", [], [], [])
        diag.observe(info, {"promptTokenCount": 9300})
        self.assertFalse(info["cached_field_seen"])
        self.assertIsNone(info["max_cached_tokens"])
        diag.observe(info, {"cachedContentTokenCount": 0})
        self.assertTrue(info["cached_field_seen"])
        self.assertIsNone(info["first_cached_tokens"])
        self.assertEqual(info["final_cached_tokens"], 0)
        self.assertEqual(info["max_cached_tokens"], 0)
        diag.observe(info, {"cachedContentTokenCount": 4096})
        self.assertEqual(info["max_cached_tokens"], 4096)
        self.assertFalse(info["cached_field_disappeared"])

    def test_prefix_diagnostics_use_rendered_parts_and_isolate_scopes(self):
        self.enterContext(patch.dict(diag._previous, clear=True))
        clock = self.enterContext(patch.object(diag, "monotonic", return_value=1))
        scope = {"_room_log": {"room_id": "same", "actor": "aion"}}

        def dispatch(meta, system="固定", first="旧消息", media=False):
            messages = [{"role": "system", "content": system}] + [
                {"role": "user", "_timeline_sender": "user", "content": t}
                for t in (first, "未输出的私密内容", "<latest_message>新消息")]
            contents = [{"role": "user", "parts": [{"text": m["content"]}]} for m in messages[1:]]
            if media:
                contents[1]["parts"].append({"inline_data": {"data": "私密媒体"}})
            return diag.start(meta, "model", messages, [{"text": system}], contents)

        self.assertNotIn("request_gap_seconds", dispatch(scope))
        self.assertNotIn("request_gap_seconds", dispatch({"_room_log": {"room_id": "same", "actor": "connor"}}))
        self.assertNotIn("request_gap_seconds", dispatch({"_conv_id": "same"}))
        self.assertNotIn("request_gap_seconds", dispatch({**scope, "_parent_log_id": "tool"}, "工具"))
        self.assertNotIn("request_gap_seconds", dispatch({**scope, "_parent_log_id": None}, "工具"))
        self.assertNotIn("request_gap_seconds", dispatch({"_conv_id": "same", "_round_index": 1}))
        clock.return_value = 5.75
        info = dispatch(scope, media=True)
        self.assertEqual(info["request_gap_seconds"], 4.75)
        self.assertTrue(info["system_unchanged"])
        self.assertFalse(info["history_start_changed"])
        self.assertEqual(info["stable_history_count"], 1)
        self.assertEqual(info["common_prefix_chars"], len("固定旧消息"))
        self.assertNotIn("私密", repr((info, diag._previous)))
        changed = dispatch(scope, first="窗口滑动")
        self.assertTrue(changed["history_start_changed"])
        self.assertEqual(changed["common_prefix_chars"], 2)
        self.assertEqual(dispatch(scope, system="换人设")["common_prefix_chars"], 0)

    async def test_cache_diagnostics_failure_never_swallows_reply(self):
        client = _FakeAsyncClient(_FakeStreamResponse([
            'data: {"usageMetadata":{"totalTokenCount":11},"candidates":[{"content":{"parts":[{"text":"没丢"}]},"finishReason":"STOP"}]}'
        ]))
        with (patch("ai_providers._vertex_endpoint", return_value=("https://aiplatform.googleapis.com/test", {})),
              patch("ai_providers.httpx.AsyncClient", return_value=client),
              patch.object(diag, "observe", side_effect=ValueError)):
            chunks = [c async for c in call_vertex.__wrapped__([{"role": "user", "content": "测试"}], "model", {})]
        self.assertEqual(chunks, ["没丢"])

    def test_refresh_custom_models_registers_only_argon_for_express_key(self):
        missing_path = Path("D:/Temp/__nonexistent_vertex_credentials__.json")
        with patch.object(config, "VERTEX_CREDENTIALS_PATH", missing_path):
            config.SETTINGS["vertex_key"] = ""
            config.refresh_custom_models()
            self.assertNotIn("Vertex · 4 Argon", config.MODELS)
            self.assertNotIn("Vertex · 3.8 Flash", config.MODELS)

            config.SETTINGS["vertex_key"] = "AQ.test-express-key-1234"
            config.refresh_custom_models()
            self.assertIn("Vertex · 4 Argon", config.MODELS)
            self.assertEqual(config.MODELS["Vertex · 4 Argon"]["provider"], "vertex")
            self.assertEqual(config.MODELS["Vertex · 4 Argon"]["model"], "gemini-4-argon")
            self.assertNotIn("Vertex · 3.8 Flash", config.MODELS)

    async def test_call_vertex_express_mode_header_and_thinking_levels(self):
        config.SETTINGS["vertex_key"] = "AQ.secret-express-token-9999"
        lines = [
            'data: {"candidates":[{"content":{"parts":[{"text":"先想一下","thought":true}]}}]}',
            'data: {"candidates":[{"content":{"parts":[{"text":"你好世界"}]},"finishReason":"STOP"}],"usageMetadata":{"totalTokenCount":12,"thoughtsTokenCount":4}}',
        ]
        for effort, expected_level in (
            ("low", "LOW"),
            ("medium", "MEDIUM"),
            ("high", "HIGH"),
        ):
            client = _FakeAsyncClient(_FakeStreamResponse(lines))
            meta = {}
            with patch("ai_providers.httpx.AsyncClient", side_effect=lambda *a, **kw: client):
                chunks = [
                    c async for c in call_vertex.__wrapped__(
                        [{"role": "user", "content": "hi"}],
                        "gemini-4-argon",
                        meta,
                        reasoning_effort=effort,
                    )
                    if isinstance(c, str) and not isinstance(c, StreamActivity)
                ]
            self.assertEqual(chunks, ["你好世界"])
            self.assertEqual(meta["reasoning_content"], "先想一下")
            self.assertEqual(meta["total_tokens"], 12)
            args, kwargs = client.calls[0]
            url = args[1]
            self.assertEqual(
                url,
                "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-4-argon:streamGenerateContent?alt=sse",
            )
            self.assertNotIn("AQ.secret-express-token-9999", url)
            self.assertEqual(kwargs["headers"], {"x-goog-api-key": "AQ.secret-express-token-9999"})
            self.assertEqual(
                kwargs["json"]["generationConfig"]["thinkingConfig"],
                {"thinkingLevel": expected_level, "includeThoughts": True},
            )
        # xhigh 不再静默降级为 HIGH，直接返回配置错误且不发送请求
        client_bad = _FakeAsyncClient(_FakeStreamResponse(lines))
        with patch("ai_providers.httpx.AsyncClient", side_effect=lambda *a, **kw: client_bad):
            bad_chunks = [
                c async for c in call_vertex.__wrapped__(
                    [{"role": "user", "content": "hi"}],
                    "gemini-4-argon",
                    {},
                    reasoning_effort="xhigh",
                )
                if isinstance(c, str) and not isinstance(c, StreamActivity)
            ]
        self.assertEqual(len(client_bad.calls), 0)
        self.assertTrue(any("[配置错误]" in c and "xhigh" in c for c in bad_chunks))

    async def test_call_ai_forwards_reasoning_effort_to_vertex(self):
        missing_path = Path("D:/Temp/__nonexistent_vertex_credentials__.json")
        config.SETTINGS["vertex_key"] = "AQ.forward-test-key-5678"
        config.SETTINGS["siwc_reasoning_effort"] = "high"
        with patch.object(config, "VERTEX_CREDENTIALS_PATH", missing_path):
            config.refresh_custom_models()
            client = _FakeAsyncClient(_FakeStreamResponse([
                'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"totalTokenCount":5}}',
            ]))
            with patch("ai_providers.httpx.AsyncClient", side_effect=lambda *a, **kw: client):
                chunks = [
                    c async for c in stream_ai(
                        [{"role": "user", "content": "hi"}],
                        model_key="Vertex · 4 Argon",
                        meta={},
                        include_device_context=False,
                    )
                    if isinstance(c, str) and not isinstance(c, StreamActivity)
                ]
            self.assertEqual(chunks, ["ok"])
            _, kwargs = client.calls[0]
            self.assertEqual(
                kwargs["json"]["generationConfig"]["thinkingConfig"],
                {"thinkingLevel": "HIGH", "includeThoughts": True},
            )

    async def test_settings_api_saves_and_masks_vertex_key(self):
        missing_path = Path("D:/Temp/__nonexistent_vertex_credentials__.json")
        with (
            patch.object(config, "VERTEX_CREDENTIALS_PATH", missing_path),
            patch("routes.settings.save_settings"),
        ):
            await update_settings(SettingsUpdate(vertex_key="  AQ.1234567890abcd  "))
            self.assertEqual(config.SETTINGS["vertex_key"], "AQ.1234567890abcd")
            self.assertIn("Vertex · 4 Argon", config.MODELS)

            data = await get_settings()
            self.assertEqual(data["vertex_key"], "AQ.1234567890abcd")
            self.assertEqual(data["vertex_key_masked"], "AQ.1*********abcd")

    async def test_vertex_connect_error_before_response_retries_once_and_succeeds(self):
        import httpx

        class _FlakyStream:
            def __init__(self, responses):
                self._responses = list(responses)
                self.calls = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def stream(self, *args, **kwargs):
                self.calls.append((args, kwargs))
                return self._responses.pop(0)

        class _FailEnter:
            async def __aenter__(self):
                raise httpx.ConnectError("")

            async def __aexit__(self, exc_type, exc, tb):
                return False

        ok_resp = _FakeStreamResponse([
            'data: {"usageMetadata":{"totalTokenCount":5},"candidates":[{"content":{"parts":[{"text":"重连成功"}]},"finishReason":"STOP"}]}'
        ])
        client = _FlakyStream([_FailEnter(), ok_resp])
        with (
            patch("ai_providers._vertex_endpoint", return_value=("https://aiplatform.googleapis.com/test", {})),
            patch("ai_providers.httpx.AsyncClient", return_value=client),
            patch("ai_providers._GEMINI_CONNECT_RETRY_DELAY", 0),
        ):
            chunks = [c async for c in call_vertex.__wrapped__([{"role": "user", "content": "测试"}], "model", {})]
        self.assertEqual(chunks, ["重连成功"])
        self.assertEqual(len(client.calls), 2)

    async def test_vertex_connect_error_raises_after_single_retry_and_never_retries_mid_stream(self):
        import httpx

        class _FailEnter:
            async def __aenter__(self):
                raise httpx.ConnectError("refused")

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _MidStreamFail(_FakeStreamResponse):
            async def aiter_lines(self):
                yield 'data: {"candidates":[{"content":{"parts":[{"text":"半句"}]}}]}'
                raise httpx.ConnectError("dropped mid-stream")

        client_twice = _FakeAsyncClient(_FailEnter())
        with (
            patch("ai_providers._vertex_endpoint", return_value=("https://aiplatform.googleapis.com/test", {})),
            patch("ai_providers.httpx.AsyncClient", return_value=client_twice),
            patch("ai_providers._GEMINI_CONNECT_RETRY_DELAY", 0),
        ):
            with self.assertRaises(httpx.ConnectError):
                _ = [c async for c in call_vertex.__wrapped__([{"role": "user", "content": "测试"}], "model", {})]
        self.assertEqual(len(client_twice.calls), 2)

        client_mid = _FakeAsyncClient(_MidStreamFail([]))
        with (
            patch("ai_providers._vertex_endpoint", return_value=("https://aiplatform.googleapis.com/test", {})),
            patch("ai_providers.httpx.AsyncClient", return_value=client_mid),
            patch("ai_providers._GEMINI_CONNECT_RETRY_DELAY", 0),
        ):
            received = []
            with self.assertRaises(httpx.ConnectError):
                async for c in call_vertex.__wrapped__([{"role": "user", "content": "测试"}], "model", {}):
                    received.append(c)
        self.assertEqual(received, ["半句"])
        self.assertEqual(len(client_mid.calls), 1)


if __name__ == "__main__":
    unittest.main()
