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
        self.orig_album_dir = config.ALBUM_DIR
        config.DATA_DIR = Path(self.tmp.name)
        config.ALBUM_DIR = Path(self.tmp.name) / "album"
        bridge._RECENT_LOGS.clear()
        self.orig_cap = capabilities.is_capability_enabled("external_widget_bridge")
        self.orig_image_gen = config.SETTINGS.get("image_gen_enabled", False)

    def tearDown(self) -> None:
        capabilities.set_capability_enabled("external_widget_bridge", self.orig_cap)
        config.SETTINGS["image_gen_enabled"] = self.orig_image_gen
        config.DATA_DIR = self.orig_data_dir
        config.ALBUM_DIR = self.orig_album_dir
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
        self.assertIn("不超过 60 字", msgs_on[0]["content"])
        self.assertIn("不超过 120 字符", msgs_on[0]["content"])
        self.assertIn("知的手机", msgs_on[0]["content"])
        self.assertNotIn("敏的手机", msgs_on[0]["content"])

    async def test_ai_lock_wallpaper_generation_and_strict_gates(self) -> None:
        import io
        import json
        from PIL import Image
        import album

        img_buf = io.BytesIO()
        Image.new("RGB", (120, 260), (90, 140, 200)).save(img_buf, format="JPEG")
        fake_jpeg = img_buf.getvalue()

        generated_calls: list[tuple[str, bool, str]] = []

        async def fake_generator(prompt: str, *, is_selfie: bool = False, source_identity: str = "") -> str:
            generated_calls.append((prompt, is_selfie, source_identity))
            return await album.save_generated_image(
                fake_jpeg,
                prompt=prompt,
                model="test-img",
                actor=source_identity,
                kind="selfie" if is_selfie else "draw",
            )

        uploaded_files: list[bytes] = []
        sent_deliveries: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/assets":
                uploaded_files.append(request.read())
                return httpx.Response(201, json={"asset_id": "ast_lock_1"})
            if request.url.path == "/v1/cards":
                payload = json.loads(request.read().decode("utf-8"))
                self.assertEqual(payload["asset_id"], "ast_lock_1")
                self.assertEqual(payload["fit_mode"], "cover")
                return httpx.Response(201, json={"card_id": "crd_lock_1"})
            if request.url.path == "/v1/deliveries":
                payload = json.loads(request.read().decode("utf-8"))
                sent_deliveries.append(payload)
                return httpx.Response(201, json={"delivery_id": "dlv_lock_1", "revision": 1, "status": "server_accepted"})
            return httpx.Response(404)

        capabilities.set_capability_enabled("external_widget_bridge", True)
        bridge.save_bridge_config({
            "enabled": True,
            "server_url": "http://127.0.0.1:8765",
            "token": "tok_lock",
            "targets": [
                {"id": "zhi", "label": "知的手机", "device_id": "dev_zhi", "channel_id": "widget:aion", "ai_auto_enabled": True, "ai_lock_enabled": False},
                {"id": "husband", "label": "敏的手机", "device_id": "dev_min", "channel_id": "widget:aion", "ai_auto_enabled": False, "ai_lock_enabled": False},
            ],
        })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            # 1) image_gen_enabled=False 时剥离标记且不生图不推送
            config.SETTINGS["image_gen_enabled"] = False
            out1 = await bridge.process_external_widget_commands(
                "给你画张新壁纸【换锁屏:清晨窗台的小猫】", "aion",
                http_client=client, image_generator=fake_generator,
            )
            await bridge.drain_background_tasks()
            self.assertEqual(out1, "给你画张新壁纸")
            self.assertEqual(len(generated_calls), 0)

            # 2) image_gen_enabled=True 但 ai_lock_enabled=False 时仍不生图不推送
            config.SETTINGS["image_gen_enabled"] = True
            self.assertNotIn("[手机锁屏壁纸]", bridge.build_external_widget_prompt("aion"))
            out2 = await bridge.process_external_widget_commands(
                "试试看【换锁屏:晚霞海面】", "aion",
                http_client=client, image_generator=fake_generator,
            )
            await bridge.drain_background_tasks()
            self.assertEqual(out2, "试试看")
            self.assertEqual(len(generated_calls), 0)

            # 3) 只给知的手机开启 ai_lock_enabled=True -> 提示词出现锁屏能力、敏的手机不被列出且不能被投递
            bridge.save_bridge_config({
                "targets": [
                    {"id": "zhi", "label": "知的手机", "device_id": "dev_zhi", "channel_id": "widget:aion", "ai_auto_enabled": True, "ai_lock_enabled": True},
                    {"id": "husband", "label": "敏的手机", "device_id": "dev_min", "channel_id": "widget:aion", "ai_auto_enabled": False, "ai_lock_enabled": False},
                ],
            })
            prompt_text = bridge.build_external_widget_prompt("aion")
            self.assertIn("[手机锁屏壁纸]", prompt_text)
            self.assertIn("【换锁屏:画面描述】", prompt_text)

            # 试图推敏的手机 -> 被拦
            out3 = await bridge.process_external_widget_commands(
                "【换锁屏:敏的手机|海边】好呀", "aion",
                http_client=client, image_generator=fake_generator,
            )
            await bridge.drain_background_tasks()
            self.assertEqual(out3, "好呀")
            self.assertEqual(len(generated_calls), 0)

            # 正常触发【换锁屏自拍:...】 -> 异步生图、上传资产、仅推给知的手机 lock_wallpaper
            out4 = await bridge.process_external_widget_commands(
                "换好啦【换锁屏自拍:阳光下的微笑自拍】", "aion",
                http_client=client, image_generator=fake_generator,
            )
            await bridge.drain_background_tasks()
            self.assertEqual(out4, "换好啦")
            self.assertEqual(len(generated_calls), 1)
            self.assertTrue(generated_calls[0][1])  # is_selfie=True
            self.assertIn("竖屏 9:20", generated_calls[0][0])
            self.assertEqual(len(uploaded_files), 1)
            self.assertEqual(len(sent_deliveries), 1)
            self.assertEqual(sent_deliveries[0]["target_device_id"], "dev_zhi")
            self.assertEqual(sent_deliveries[0]["channel_id"], "lock_wallpaper")

    async def test_auto_channel_splits_lan_and_lumi_independently(self) -> None:
        import json

        sent: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/cards":
                return httpx.Response(201, json={"card_id": "crd_split"})
            if request.url.path == "/v1/deliveries":
                sent.append(json.loads(request.read().decode("utf-8")))
                return httpx.Response(201, json={"delivery_id": f"dlv_{len(sent)}", "revision": len(sent), "status": "server_accepted"})
            return httpx.Response(404)

        capabilities.set_capability_enabled("external_widget_bridge", True)
        bridge.save_bridge_config({
            "enabled": True,
            "server_url": "http://127.0.0.1:8765",
            "token": "tok_split",
            "targets": [
                {"id": "zhi", "label": "知的手机", "device_id": "dev_zhi", "channel_id": "auto", "ai_auto_enabled": True, "ai_lock_enabled": False},
            ],
        })
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await bridge.process_external_widget_commands("晚安【桌面小纸条:来自岚的晚安】", "aion", http_client=client)
            await bridge.process_external_widget_commands("早安【桌面小纸条:来自Lumi的早安】", "connor", http_client=client)
        self.assertEqual([s["channel_id"] for s in sent], ["widget:aion", "widget:connor"])

    async def test_autonomy_post_action_followup_supports_note_and_lock(self) -> None:
        from unittest.mock import AsyncMock, patch
        import autonomy

        capabilities.set_capability_enabled("external_widget_bridge", True)
        config.SETTINGS["image_gen_enabled"] = True
        bridge.save_bridge_config({
            "enabled": True,
            "server_url": "http://127.0.0.1:8765",
            "token": "tok_follow",
            "targets": [
                {"id": "zhi", "label": "知的手机", "device_id": "dev_zhi", "channel_id": "auto", "ai_auto_enabled": True, "ai_lock_enabled": True},
            ],
        })

        captured_prompts: list[str] = []
        dispatched: list[tuple[str, str]] = []

        async def fake_ask(_actor, instruction, **_kwargs):
            captured_prompts.append(instruction)
            if len(captured_prompts) == 1:
                return {"followup_action": "widget_note", "message": "【桌面小纸条:刚翻完旧日记，想到你啦】"}
            return {"followup_action": "lock_wallpaper", "message": "雨后初晴的窗台与远山"}

        async def fake_process(raw_cmd: str, actor_id: str, **_kwargs):
            dispatched.append((actor_id, raw_cmd))
            return ""

        with patch.object(autonomy, "check_wake_delivery", AsyncMock(return_value={"private_chat": True, "role_chat": True})), \
             patch.object(autonomy, "_ask_actor_json", side_effect=fake_ask), \
             patch.object(autonomy, "append_idle_event", AsyncMock(return_value={})), \
             patch.object(bridge, "process_external_widget_commands", side_effect=fake_process):
            res1 = await autonomy._maybe_post_action_chat("aion", "diary_browse", {"read_diary_id": "d1", "read_diary_title": "秋夜"})
            res2 = await autonomy._maybe_post_action_chat("connor", "diary_browse", {"read_diary_id": "d2", "read_diary_title": "海风"})

        self.assertEqual(res1["mode"], "widget_note")
        self.assertEqual(res2["mode"], "lock_wallpaper")
        self.assertIn("想留一句不必立刻回应的话，可以写【桌面小纸条:内容】", captured_prompts[0])
        self.assertIn("想把这次活动留下的画面带到她身边，可以用【换锁屏:画面描述】", captured_prompts[0])
        self.assertEqual(dispatched[0], ("aion", "【桌面小纸条:刚翻完旧日记，想到你啦】"))
        self.assertEqual(dispatched[1], ("connor", "【换锁屏:雨后初晴的窗台与远山】"))

    async def test_save_aion_private_message_skips_widget_commands_for_idempotent_delivery(self) -> None:
        import time
        from unittest.mock import AsyncMock, patch
        import autonomy
        import database

        await database.init_db()
        now = time.time()
        async with database.get_db() as db:
            await db.execute(
                "INSERT OR REPLACE INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
                ("conv_widget_merge", "合并回归", config.DEFAULT_MODEL, now, now),
            )
            await db.commit()

        called_contents: list[str] = []

        async def fake_process(content: str, actor_id: str, **_kwargs) -> str:
            called_contents.append(f"{actor_id}:{content}")
            return content

        with patch.object(autonomy, "check_wake_delivery", AsyncMock(return_value=None)), \
             patch.object(autonomy, "_with_link_previews", AsyncMock(return_value=[])), \
             patch.object(autonomy.manager, "broadcast", AsyncMock(return_value=None)), \
             patch.object(autonomy.manager, "any_tts_enabled", return_value=False), \
             patch.object(bridge, "process_external_widget_commands", side_effect=fake_process):
            # 带 delivery_id 的幂等投递（如委托交付）不得再次执行外部小纸条副作用指令
            await autonomy._save_aion_private_message(
                "委托作品已送达 【桌面小纸条:不应触发】",
                auto_tts=False,
                target_conversation="conv_widget_merge",
                delivery_id="msg_dlg_delivery_1",
            )
            self.assertEqual(called_contents, [])

            # 普通闲时私聊（无 delivery_id）仍正常触发外部小纸条指令处理
            await autonomy._save_aion_private_message(
                "刚想到你 【桌面小纸条:晚安】",
                auto_tts=False,
                target_conversation="conv_widget_merge",
            )
            self.assertEqual(called_contents, ["aion:刚想到你 【桌面小纸条:晚安】"])


if __name__ == "__main__":
    unittest.main()
