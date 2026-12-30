import asyncio
import os
import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ai_providers
import config
import memory
from routes import settings as settings_routes


def _config_overrides(command):
    return [
        command[index + 1]
        for index, value in enumerate(command[:-1])
        if value == "-c"
    ]


class SentinelRouteConfigTests(unittest.TestCase):
    def setUp(self):
        self.saved_settings = dict(config.SETTINGS)

    def tearDown(self):
        config.SETTINGS.clear()
        config.SETTINGS.update(self.saved_settings)

    def test_existing_settings_keep_using_original_route(self):
        config.SETTINGS.pop("sentinel_route", None)
        config.SETTINGS.update({
            "sentinel_base_url": "https://api.siliconflow.cn",
            "sentinel_api_key": "test-key",
            "sentinel_model": "Qwen/Qwen3.6-35B-A3B",
        })

        sentinel = config.get_sentinel_config()

        self.assertEqual(sentinel["route"], "original")
        self.assertEqual(sentinel["provider"], "openai_compatible")
        self.assertEqual(sentinel["model"], "Qwen/Qwen3.6-35B-A3B")
        self.assertEqual(sentinel["api_key"], "test-key")

    def test_luna_route_uses_codex_login_without_api_key(self):
        config.SETTINGS["sentinel_route"] = "codex_luna"

        sentinel = config.get_sentinel_config()

        self.assertEqual(sentinel["route"], "codex_luna")
        self.assertEqual(sentinel["provider"], "codex")
        self.assertEqual(sentinel["model"], "gpt-5.6-luna")
        self.assertEqual(sentinel["reasoning_effort"], "none")
        self.assertTrue(sentinel["ready"])

    def test_settings_endpoint_persists_selected_route(self):
        with patch.object(settings_routes, "save_settings") as save:
            result = asyncio.run(settings_routes.update_settings(
                settings_routes.SettingsUpdate(sentinel_route="codex_luna")
            ))

        self.assertEqual(result, {"ok": True})
        self.assertEqual(config.SETTINGS["sentinel_route"], "codex_luna")
        save.assert_called_once()


class SentinelLunaDispatchTests(unittest.TestCase):
    def test_image_status_is_replaced_before_waiting_for_chat_model(self):
        prepared = [{"role": "user", "content": "[图片内容：午饭]"}]

        async def provider(*args, request_timeout=120):
            yield "回复正文"

        async def collect():
            return [chunk async for chunk in ai_providers.stream_ai(
                [{"role": "user", "content": "吃完了"}],
                "unit-non-vision", include_device_context=False,
            )]

        with (
            patch.dict(ai_providers.MODELS, {"unit-non-vision": {
                "provider": "custom_openai", "model": "unit-model", "vision": False,
            }}),
            patch.object(ai_providers, "_messages_have_images", return_value=True),
            patch.object(ai_providers, "_sentinel_describe_images", AsyncMock(return_value=prepared)),
            patch.object(ai_providers, "call_custom_openai", provider),
        ):
            chunks = asyncio.run(collect())

        self.assertIn("识别图片", chunks[0])
        self.assertTrue(chunks[1].startswith(ai_providers.CLI_STATUS_PREFIX))
        self.assertIn("等待模型回复", chunks[1])
        self.assertEqual(chunks[-1], "回复正文")

    def test_vision_call_dispatches_to_codex_luna(self):
        call = AsyncMock(return_value='{"call_core": false}')
        sentinel = {
            "provider": "codex",
            "model": "gpt-5.6-luna",
            "reasoning_effort": "none",
        }

        with patch.object(ai_providers, "call_codex_sentinel", call, create=True):
            result = asyncio.run(
                memory._call_sentinel_vision(
                    sentinel,
                    "巡逻提示词",
                    "ZmFrZS1qcGVn",
                    "image/jpeg",
                    timeout=37,
                )
            )

        self.assertEqual(result, '{"call_core": false}')
        call.assert_awaited_once_with(
            "巡逻提示词",
            model="gpt-5.6-luna",
            image_b64="ZmFrZS1qcGVn",
            mime_type="image/jpeg",
            timeout=37,
        )

    def test_codex_sentinel_command_strips_base_instructions_and_toggles_view_image(self):
        command = ai_providers._build_codex_sentinel_command("node", "codex.js")
        parsed = tomllib.loads("\n".join(_config_overrides(command)))
        self.assertEqual(parsed["model_reasoning_effort"], "none")
        self.assertEqual(parsed["model_verbosity"], "low")
        self.assertEqual(parsed["model_reasoning_summary"], "none")
        self.assertEqual(
            parsed["model_instructions_file"],
            str(ai_providers._CODEX_SENTINEL_INSTRUCTIONS_FILE),
        )
        self.assertTrue(ai_providers._CODEX_SENTINEL_INSTRUCTIONS_FILE.is_file())
        self.assertTrue(parsed["model_catalog_json"].endswith("companion-models.json"))
        self.assertFalse(parsed["features"]["shell_tool"])
        self.assertFalse(parsed["features"]["multi_agent"])
        self.assertFalse(parsed["features"]["multi_agent_v2"])
        self.assertFalse(parsed["features"]["code_mode"])
        self.assertFalse(parsed["features"]["view_image"])
        self.assertEqual(parsed["web_search"], "disabled")
        self.assertFalse(parsed["include_apps_instructions"])
        self.assertFalse(parsed["include_environment_context"])

        vision_cmd = ai_providers._build_codex_sentinel_command(
            "node", "codex.js", allow_view_image=True
        )
        vision_parsed = tomllib.loads("\n".join(_config_overrides(vision_cmd)))
        self.assertTrue(vision_parsed["features"]["view_image"])
        self.assertFalse(vision_parsed["features"]["shell_tool"])

    def test_call_codex_sentinel_preserves_image_view_only_when_image_present(self):
        calls = []

        async def fake_stream(command, **kwargs):
            calls.append((command, kwargs))
            yield ai_providers.CodexAppServerEvent("text_delta", text='{"ok": true}')

        with (
            patch.object(ai_providers, "get_codex_script", return_value="codex.js"),
            patch.object(ai_providers, "_build_codex_chat_environment", return_value={}),
            patch.object(ai_providers, "get_cli_version", AsyncMock(return_value="0.1")),
            patch.object(ai_providers, "stream_codex_app_server", side_effect=fake_stream),
        ):
            txt_out = asyncio.run(ai_providers.call_codex_sentinel("纯文本分类", model="gpt-6-luna"))
            img_out = asyncio.run(
                ai_providers.call_codex_sentinel(
                    "看图分类",
                    model="gpt-6-luna",
                    image_b64="ZmFrZS1qcGVn",
                    mime_type="image/jpeg",
                )
            )

        self.assertEqual(txt_out, '{"ok": true}')
        self.assertEqual(img_out, '{"ok": true}')
        self.assertEqual(len(calls), 2)
        txt_parsed = tomllib.loads("\n".join(_config_overrides(calls[0][0])))
        self.assertFalse(txt_parsed["features"]["view_image"])
        self.assertTrue(calls[0][1]["forbid_native_tools"])
        self.assertFalse(calls[0][1]["allow_image_view"])
        self.assertEqual(calls[0][1]["image_paths"], [])

        img_parsed = tomllib.loads("\n".join(_config_overrides(calls[1][0])))
        self.assertTrue(img_parsed["features"]["view_image"])
        self.assertTrue(calls[1][1]["forbid_native_tools"])
        self.assertTrue(calls[1][1]["allow_image_view"])
        self.assertEqual(len(calls[1][1]["image_paths"]), 1)

    def test_dtmaas_ds_flash_sentinel_route_and_steward_default_priority(self):
        config.SETTINGS["sentinel_route"] = "codex_luna_6"
        config.SETTINGS["dtmaas_key"] = "sk-dtmaas-sentinel"
        config.SETTINGS.pop("steward_sentinel_route", None)

        # 全局哨兵保持原选 codex_luna_6，而事务整理默认优先 DTMaaS DeepSeek V4.1 Flash (low)。
        global_cfg = config.get_sentinel_config()
        self.assertEqual(global_cfg["route"], "codex_luna_6")
        steward_cfg = config.get_steward_sentinel_config()
        self.assertEqual(steward_cfg["route"], "dtmaas_ds_flash")
        self.assertEqual(steward_cfg["provider"], "dtmaas")
        self.assertEqual(steward_cfg["model"], "deepseek-v4.1-flash-1214")
        self.assertEqual(steward_cfg["reasoning_effort"], "low")
        self.assertTrue(steward_cfg["ready"])

        # 无 DTMaaS Key 时，未显式指定的事务整理自动回落到全局哨兵。
        config.SETTINGS["dtmaas_key"] = ""
        with patch.dict(os.environ, {"AIONSHOME_DTMAAS_API_KEY": "", "DTMAAS_API_KEY": ""}, clear=False):
            self.assertEqual(config.get_steward_sentinel_config()["route"], "codex_luna_6")

        # 全局哨兵也支持显式选择 dtmaas_ds_flash，且 _call_sentinel_text 正确拼 URL 与 reasoning_effort=low。
        config.SETTINGS["dtmaas_key"] = "sk-dtmaas-sentinel"
        config.SETTINGS["sentinel_route"] = "dtmaas_ds_flash"
        ds_cfg = config.get_sentinel_config()
        self.assertEqual(ds_cfg["model"], "deepseek-v4.1-flash-1214")

        posted = []

        class FakeResp:
            status_code = 200

            def json(self):
                return {"choices": [{"message": {"content": '{"items":[]}'}}]}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, json=None, headers=None):
                posted.append((url, json, headers))
                return FakeResp()

        with patch.object(memory, "acquire_http_client", return_value=FakeClient()):
            res = asyncio.run(memory._call_sentinel_text(ds_cfg, "测试", timeout=15))

        self.assertEqual(res, '{"items":[]}')
        self.assertEqual(posted[0][0], "https://maas-api.antdigital.com/v1/chat/completions")
        self.assertEqual(posted[0][1]["model"], "deepseek-v4.1-flash-1214")
        self.assertEqual(posted[0][1]["reasoning_effort"], "low")
        self.assertNotIn("enable_thinking", posted[0][1])


if __name__ == "__main__":
    unittest.main()
