"""外部手机桌面小纸条桥接（路径 3）隔离单测与路由测试。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

_TMP_DIR = tempfile.TemporaryDirectory(prefix="aionshome-ext-widget-test-")
os.environ["AIONSHOME_DATA_DIR"] = _TMP_DIR.name

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import capabilities
import config
import external_widget_bridge as bridge
import widget_control
from routes.external_widget_bridge import router as bridge_router


class ExternalWidgetBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ext-widget-case-")
        self.orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self.tmp.name)
        bridge._RECENT_LOGS.clear()
        self.orig_cap = capabilities.is_capability_enabled("external_widget_bridge")

    def tearDown(self) -> None:
        capabilities.set_capability_enabled("external_widget_bridge", self.orig_cap)
        config.DATA_DIR = self.orig_data_dir
        self.tmp.cleanup()

    def test_url_security_and_token_masking(self) -> None:
        # 拒绝公网明文 HTTP，放行局域网 / Tailscale / HTTPS
        with self.assertRaises(ValueError):
            bridge.validate_server_url("http://public-widget.example.com")
        self.assertEqual(bridge.validate_server_url("http://192.168.3.162:8765/"), "http://192.168.3.162:8765")
        self.assertEqual(bridge.validate_server_url("http://100.64.1.2:8765"), "http://100.64.1.2:8765")
        self.assertEqual(bridge.validate_server_url("https://widget.example.com/"), "https://widget.example.com")

        bridge.save_bridge_config({
            "enabled": True,
            "server_url": "http://127.0.0.1:8765",
            "token": "super_secret_token_9999",
        })
        pub = bridge.public_bridge_config()
        self.assertTrue(pub["has_token"])
        self.assertNotIn("token", pub)
        self.assertNotIn("super_secret_token_9999", str(pub))
        self.assertEqual(pub["token_hint"], "...9999")

    async def test_ai_command_respects_switch_and_target_isolation(self) -> None:
        sent_deliveries: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/cards":
                return httpx.Response(201, json={"card_id": "crd_1"})
            if request.url.path == "/v1/deliveries":
                body = request.read().decode("utf-8")
                import json
                payload = json.loads(body)
                sent_deliveries.append(payload)
                return httpx.Response(201, json={"delivery_id": "dlv_1", "revision": 1, "status": "server_accepted"})
            return httpx.Response(404)

        bridge.save_bridge_config({
            "enabled": True,
            "server_url": "http://127.0.0.1:8765",
            "token": "tok_abc",
            "targets": [
                {"id": "zhi", "label": "知的手机", "device_id": "dev_zhi", "channel_id": "widget:aion", "ai_auto_enabled": True},
                {"id": "husband", "label": "敏的手机", "device_id": "dev_husb", "channel_id": "widget:aion", "ai_auto_enabled": False},
            ],
        })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            # 1) 能力总开关关闭时：剥离标记但不发任何请求
            capabilities.set_capability_enabled("external_widget_bridge", False)
            cleaned = await bridge.process_external_widget_commands("晚安呀【桌面小纸条:记得早点睡】", "aion", http_client=client)
            self.assertEqual(cleaned, "晚安呀")
            self.assertEqual(len(sent_deliveries), 0)

            # 2) 开启能力开关：默认只推给 ai_auto_enabled=True 的手机，绝不推给未开启的老公手机
            capabilities.set_capability_enabled("external_widget_bridge", True)
            cleaned2 = await bridge.process_external_widget_commands("早安【桌面小纸条:今天也要开心】", "aion", http_client=client)
            self.assertEqual(cleaned2, "早安")
            self.assertEqual(len(sent_deliveries), 1)
            self.assertEqual(sent_deliveries[0]["target_device_id"], "dev_zhi")
            self.assertEqual(sent_deliveries[0]["channel_id"], "widget:aion")

            # 3) 即使 AI 显式写敏的手机，只要 ai_auto_enabled=False 就拒绝发送
            sent_deliveries.clear()
            cleaned3 = await bridge.process_external_widget_commands("【桌面小纸条:敏的手机|不该发出去】你好", "connor", http_client=client)
            self.assertEqual(cleaned3, "你好")
            self.assertEqual(len(sent_deliveries), 0)

    async def test_manual_edit_and_dual_phone_push(self) -> None:
        sent: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json
            if request.url.path == "/v1/cards":
                return httpx.Response(201, json={"card_id": "crd_dual"})
            if request.url.path == "/v1/deliveries":
                payload = json.loads(request.read().decode("utf-8"))
                sent.append(payload)
                return httpx.Response(
                    201,
                    json={"delivery_id": f"dlv_{len(sent)}", "revision": len(sent), "status": "server_accepted"},
                )
            return httpx.Response(404)

        bridge.save_bridge_config({
            "enabled": True,
            "server_url": "http://127.0.0.1:8765",
            "token": "tok_dual",
            "targets": [
                {"id": "zhi", "label": "知的手机", "device_id": "dev_zhi", "channel_id": "widget:aion", "ai_auto_enabled": True},
                {"id": "husband", "label": "敏的手机", "device_id": "dev_husb", "channel_id": "widget:couple", "ai_auto_enabled": False},
            ],
        })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            res = await bridge.push_note(
                "晚上一起吃火锅！",
                target_ids=["zhi", "husband"],
                source="manual_ui",
                ai_auto_only=False,
                http_client=client,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["results"]), 2)
        self.assertEqual([s["target_device_id"] for s in sent], ["dev_zhi", "dev_husb"])
        self.assertEqual([s["channel_id"] for s in sent], ["widget:aion", "widget:couple"])

    def test_routes_config_and_validation(self) -> None:
        app = FastAPI()
        app.include_router(bridge_router)
        client = TestClient(app)

        r0 = client.get("/api/external-widget/config")
        self.assertEqual(r0.status_code, 200)
        self.assertEqual(len(r0.json()["targets"]), 2)

        r_bad = client.put("/api/external-widget/config", json={"server_url": "http://example.com"})
        self.assertEqual(r_bad.status_code, 400)

        r_ok = client.put(
            "/api/external-widget/config",
            json={
                "enabled": True,
                "server_url": "http://192.168.3.162:8765",
                "token": "tok_secret_1234",
                "targets": [
                    {"id": "zhi", "label": "知的手机", "device_id": "dev_1", "channel_id": "widget:aion", "ai_auto_enabled": True},
                    {"id": "husband", "label": "敏的手机", "device_id": "dev_2", "channel_id": "widget:aion", "ai_auto_enabled": True},
                ],
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        cfg = r_ok.json()["config"]
        self.assertTrue(cfg["has_token"])
        self.assertNotIn("token", cfg)

    async def test_widget_control_pipeline_strips_external_tag(self) -> None:
        capabilities.set_capability_enabled("external_widget_bridge", False)
        out = await widget_control.process_widget_control_commands(
            "嗯嗯好的【桌面小纸条:测试剥离】", "aion"
        )
        self.assertEqual(out, "嗯嗯好的")

    def test_default_labels_prompt_length_and_autonomy_injection(self) -> None:
        default_cfg = bridge.public_bridge_config()
        self.assertEqual([t["label"] for t in default_cfg["targets"]], ["知的手机", "敏的手机"])

        bridge.save_bridge_config({
            "enabled": True,
            "server_url": "http://127.0.0.1:8765",
            "token": "tok_auto",
            "targets": [
                {"id": "zhi", "label": "知的手机", "device_id": "dev_zhi", "channel_id": "widget:aion", "ai_auto_enabled": True},
                {"id": "husband", "label": "敏的手机", "device_id": "dev_min", "channel_id": "widget:aion", "ai_auto_enabled": False},
            ],
        })
        import autonomy

        capabilities.set_capability_enabled("external_widget_bridge", False)
        msgs_off: list[dict] = []
        autonomy._append_external_widget_ability(msgs_off, "aion")
        self.assertEqual(msgs_off, [])

        capabilities.set_capability_enabled("external_widget_bridge", True)
        msgs_on: list[dict] = []
        autonomy._append_external_widget_ability(msgs_on, "aion")
        self.assertEqual(len(msgs_on), 1)
        self.assertEqual(msgs_on[0]["role"], "system")
        self.assertIn("60 字以内", msgs_on[0]["content"])
        self.assertIn("120 字符以内", msgs_on[0]["content"])
        self.assertIn("知的手机", msgs_on[0]["content"])
        self.assertNotIn("敏的手机", msgs_on[0]["content"])


if __name__ == "__main__":
    unittest.main()
