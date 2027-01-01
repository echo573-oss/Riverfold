"""蚂蚁数科 DTMaaS 模型接入增量测试（隔离临时目录 + 模拟 SSE，不发外网）。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP_BASE = Path(r"D:\Temp") if Path(r"D:\Temp").exists() else Path(tempfile.gettempdir())
if not os.environ.get("AIONSHOME_DATA_DIR"):
    os.environ["AIONSHOME_DATA_DIR"] = tempfile.mkdtemp(prefix="aionshome_dtmaas_", dir=str(_TMP_BASE))
_TMP_ROOT = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
_REAL_DATA_DIR = (Path(__file__).resolve().parent / "data").resolve()

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import ai_providers
import capabilities
import config
import database
import document_attachments
import native_working_memory as wm
import persona_lab_adapters  # noqa: F401
import persona_lab_autochat
import persona_lab_core
import resident_runtime
from fastapi import FastAPI
from fastapi.testclient import TestClient
from homecoming import snapshot as homecoming_snapshot
from routes.settings import router as settings_router


def _assert_test_isolation():
    for label, p in (
        ("DATA_DIR", config.DATA_DIR),
        ("config.DB_PATH", config.DB_PATH),
        ("database.DB_PATH", database.DB_PATH),
    ):
        resolved = Path(p).resolve()
        assert not resolved.is_relative_to(_REAL_DATA_DIR), f"{label} 指向真实数据目录: {resolved}"
        assert resolved.is_relative_to(_TMP_ROOT), f"{label} 未位于隔离临时目录: {resolved}"


_assert_test_isolation()

EXPECTED_DTMAAS_MODELS = {
    "DTMaaS · DeepSeek V4 Pro": "deepseek-v4-pro-0813",
    "DTMaaS · GLM-5.4": "glm-5.4",
    "DTMaaS · GLM-5.2": "glm-5.2",
    "DTMaaS · Qwen4-Max": "qwen4-max",
}


class _FakeStreamResp:
    def __init__(self, lines: list[str], status_code: int = 200):
        self.status_code = status_code
        self._lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return b"upstream error"


class _FakeHttpClient:
    def __init__(self, resp: _FakeStreamResp):
        self._resp = resp
        self.calls: list[tuple[str, str, dict, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def stream(self, method: str, url: str, json=None, headers=None):
        self.calls.append((method, url, json or {}, headers or {}))
        return self._resp


class TestDtmaasModels(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _assert_test_isolation()
        self._case_dir = Path(tempfile.mkdtemp(prefix="case_dtmaas_", dir=str(_TMP_ROOT)))
        self._orig_data_dir = config.DATA_DIR
        self._orig_config_db = config.DB_PATH
        self._orig_db_path = database.DB_PATH
        config.DATA_DIR = self._case_dir
        config.DB_PATH = self._case_dir / "chat.db"
        database.DB_PATH = config.DB_PATH
        wm.clear()
        await database.init_db()

        self._orig_settings = dict(config.SETTINGS)
        self._orig_models = dict(config.MODELS)
        config.SETTINGS[capabilities.CAPABILITY_SETTINGS_KEY] = {}
        config.refresh_custom_models()

    async def asyncTearDown(self):
        wm.clear()
        config.SETTINGS.clear()
        config.SETTINGS.update(self._orig_settings)
        config.MODELS.clear()
        config.MODELS.update(self._orig_models)
        config.DATA_DIR = self._orig_data_dir
        config.DB_PATH = self._orig_config_db
        database.DB_PATH = self._orig_db_path
        shutil.rmtree(self._case_dir, ignore_errors=True)

    async def test_dtmaas_models_registered_visible_and_supported_everywhere(self):
        visible = dict(config.iter_visible_models())
        self.assertNotIn(config.DEFAULT_MODEL, EXPECTED_DTMAAS_MODELS)

        for key, model_id in EXPECTED_DTMAAS_MODELS.items():
            self.assertIn(key, config.MODELS)
            self.assertIn(key, visible)
            cfg = config.MODELS[key]
            self.assertEqual(cfg["provider"], "dtmaas")
            self.assertEqual(cfg["model"], model_id)
            self.assertTrue(wm._model_uses_working_memory(cfg))
            self.assertEqual(resident_runtime.require_scene_route(key), key)
            self.assertEqual(document_attachments.model_context_tokens(key), 128_000)

            caps = persona_lab_core.get_model_lab_capabilities(key)
            self.assertTrue(caps["allowed_in_lab"])
            self.assertFalse(caps["supports"]["base_instructions"])
            self.assertFalse(caps["supports"]["verbosity"])
            self.assertFalse(caps["supports"]["reasoning_effort"])
            self.assertTrue(caps["supports"]["temperature"])
            self.assertTrue(caps["supports"]["max_tokens"])

        win = await persona_lab_core.create_lab_window("aion", config_overrides={"model_key": "DTMaaS · GLM-5.4"})
        self.assertEqual(win["config_snapshot"]["model_id"], "glm-5.4")
        auto_cfg = persona_lab_autochat.normalize_auto_chat_config({
            "agent_model_key": "DTMaaS · DeepSeek V4 Pro",
            "max_rounds": 3,
        })
        self.assertEqual(auto_cfg["agent_model_key"], "DTMaaS · DeepSeek V4 Pro")
        self.assertIn("dtmaas_key", homecoming_snapshot._SECRET_SETTING_KEYS)

    async def test_dtmaas_missing_key_streaming_and_env_fallback(self):
        config.SETTINGS["dtmaas_key"] = ""
        with patch.dict(os.environ, {"AIONSHOME_DTMAAS_API_KEY": "", "DTMAAS_API_KEY": ""}, clear=False):
            out = [
                c async for c in ai_providers.stream_ai(
                    [{"role": "user", "content": "hi"}],
                    "DTMaaS · DeepSeek V4 Pro",
                    meta={},
                    include_device_context=False,
                )
            ]
            self.assertTrue(any("未配置蚂蚁数科 DTMaaS API Key" in str(x) for x in out))

        # 设置页 Key 生效并命中 OpenAI 兼容端点，不注入未文档化的 reasoning_effort
        config.SETTINGS["dtmaas_key"] = "sk-dtmaas-test-key"
        fake_client = _FakeHttpClient(_FakeStreamResp([
            'data: {"id":"dt1","model":"deepseek-v4-pro-0813","choices":[{"delta":{"reasoning_content":"先分析"},"finish_reason":null}]}',
            'data: {"id":"dt1","model":"deepseek-v4-pro-0813","choices":[{"delta":{"content":"你好"},"finish_reason":"stop"}],"usage":{"prompt_tokens":120,"completion_tokens":18,"total_tokens":138,"prompt_tokens_details":{"cached_tokens":64}}}',
            "data: [DONE]",
        ]))
        meta: dict = {}
        with (
            patch.dict(os.environ, {"AIONSHOME_DTMAAS_BASE_URL": ""}, clear=False),
            patch.object(ai_providers, "acquire_http_client", return_value=fake_client),
            patch("system_logs._publish"),
            patch("system_logs.save_log"),
        ):
            chunks = [
                c async for c in ai_providers.stream_ai(
                    [{"role": "user", "content": "测试"}],
                    "DTMaaS · DeepSeek V4 Pro",
                    meta=meta,
                    temperature=0.7,
                    max_tokens=512,
                    include_device_context=False,
                )
            ]
        text_chunks = [c for c in chunks if isinstance(c, str) and not c.startswith(ai_providers.CLI_STATUS_PREFIX)]
        self.assertEqual("".join(text_chunks), "你好")
        self.assertEqual(meta.get("reasoning_content"), "先分析")
        self.assertEqual(meta.get("prompt_tokens"), 120)
        self.assertEqual(meta.get("completion_tokens"), 18)
        self.assertEqual(meta.get("cached_tokens"), 64)
        self.assertEqual(len(fake_client.calls), 1)
        _method, url, payload, headers = fake_client.calls[0]
        self.assertEqual(url, "https://maas-api.antdigital.com/v1/chat/completions")
        self.assertEqual(payload["model"], "deepseek-v4-pro-0813")
        self.assertEqual(payload["temperature"], 0.7)
        self.assertEqual(payload["max_tokens"], 512)
        self.assertNotIn("reasoning_effort", payload)
        self.assertEqual(headers["Authorization"], "Bearer sk-dtmaas-test-key")

        # 环境变量兜底 + GLM-5.2 路由校验
        config.SETTINGS["dtmaas_key"] = ""
        glm_client = _FakeHttpClient(_FakeStreamResp([
            'data: {"id":"dt2","model":"glm-5.2","choices":[{"delta":{"content":"GLM OK"},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]))
        with (
            patch.dict(os.environ, {"AIONSHOME_DTMAAS_API_KEY": "sk-dtmaas-env-key"}, clear=False),
            patch.object(ai_providers, "acquire_http_client", return_value=glm_client),
            patch("system_logs._publish"),
            patch("system_logs.save_log"),
        ):
            glm_chunks = [
                c async for c in ai_providers.stream_ai(
                    [{"role": "user", "content": "测试"}],
                    "DTMaaS · GLM-5.2",
                    meta={},
                    include_device_context=False,
                )
            ]
        glm_text = [c for c in glm_chunks if isinstance(c, str) and not c.startswith(ai_providers.CLI_STATUS_PREFIX)]
        self.assertEqual("".join(glm_text), "GLM OK")
        self.assertEqual(glm_client.calls[0][2]["model"], "glm-5.2")
        self.assertEqual(glm_client.calls[0][3]["Authorization"], "Bearer sk-dtmaas-env-key")

    def test_settings_api_models_list_and_html_binding(self):
        app = FastAPI()
        app.include_router(settings_router)
        client = TestClient(app)

        with patch("routes.settings.save_settings"):
            put_res = client.put("/api/settings", json={"dtmaas_key": "  sk-dtmaas-roundtrip-8888  "})
        self.assertEqual(put_res.status_code, 200)
        get_res = client.get("/api/settings")
        self.assertEqual(get_res.status_code, 200)
        data = get_res.json()
        self.assertEqual(data["dtmaas_key"], "sk-dtmaas-roundtrip-8888")
        self.assertIn("***", data["dtmaas_key_masked"])
        self.assertNotIn("roundtrip", data["dtmaas_key_masked"])

        models_res = client.get("/api/models")
        self.assertEqual(models_res.status_code, 200)
        returned_keys = {row["key"]: row["provider"] for row in models_res.json()}
        for key in EXPECTED_DTMAAS_MODELS:
            self.assertEqual(returned_keys.get(key), "dtmaas")

        settings_html = (_APP_DIR / "static" / "settings.html").read_text(encoding="utf-8")
        self.assertIn('id="dtmaasKeyInput"', settings_html)
        self.assertIn("s.dtmaas_key", settings_html)
        self.assertIn("dtmaas_key:", settings_html)


if __name__ == "__main__":
    unittest.main()
