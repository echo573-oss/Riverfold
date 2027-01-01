"""首页主世界书多版本保存与切换的增量单元测试。"""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import persona_lab_adapters
import worldbook_versions
from routes import settings as settings_routes


class WorldbookVersionsTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmpdir.name)
        self.wb_path = self.tmp_dir / "worldbook.json"
        self.versions_path = self.tmp_dir / "worldbook_versions.json"

        self._wb_patch = patch.object(config, "WORLDBOOK_PATH", self.wb_path)
        self._wb_patch.start()

        initial_wb = {
            **config._default_worldbook(),
            "ai_name": "岚",
            "user_name": "知",
            "ai_persona": "[核心身份]\n日常版本人设",
            "ai_persona_sections": {"identity_core": "日常版本人设"},
            "user_persona": "[基础资料]\n日常用户资料",
            "user_persona_sections": {"basic_profile": "日常用户资料"},
            "creative_rules": "日常创作规则",
            "system_prompt": "日常创作规则",
            "system_prompt_enabled": True,
            "persona_evolution_enabled": True,
            "persona_micro_anchor_enabled": True,
        }
        config.save_worldbook(initial_wb)

        app = FastAPI()
        app.include_router(settings_routes.router)
        self.client = TestClient(app)

    def tearDown(self):
        self._wb_patch.stop()
        self._tmpdir.cleanup()

    def test_first_list_seeds_default_version_without_touching_worldbook(self):
        before = json.loads(self.wb_path.read_text(encoding="utf-8"))
        res = self.client.get("/api/worldbook/versions")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body["active_diverged"])
        self.assertEqual(len(body["versions"]), 1)
        self.assertEqual(body["versions"][0]["name"], worldbook_versions.DEFAULT_INITIAL_VERSION_NAME)
        self.assertTrue(body["versions"][0]["is_active"])
        self.assertEqual(body["active_version_id"], body["versions"][0]["id"])
        self.assertTrue(self.versions_path.exists())
        after = json.loads(self.wb_path.read_text(encoding="utf-8"))
        self.assertEqual(before, after)

    def test_save_as_switch_and_preserve_evolution_flags(self):
        init_state = self.client.get("/api/worldbook/versions").json()
        default_id = init_state["active_version_id"]

        # 另存为新版本（修改人设与创作规则开关）
        create_res = self.client.post("/api/worldbook/versions", json={
            "name": "精简测试版",
            "activate": True,
            "snapshot": {
                "ai_name": "岚·试",
                "user_name": "知",
                "ai_persona": "[核心身份]\n精简版人设",
                "ai_persona_sections": {"identity_core": "精简版人设"},
                "user_persona": "[基础资料]\n精简用户资料",
                "user_persona_sections": {"basic_profile": "精简用户资料"},
                "creative_rules": "精简规则",
                "system_prompt": "精简规则",
                "system_prompt_enabled": False,
                # 即使前端误带进化开关，也不应污染版本切换
                "persona_evolution_enabled": False,
                "persona_micro_anchor_enabled": False,
            },
        })
        self.assertEqual(create_res.status_code, 200)
        created = create_res.json()
        test_ver_id = created["version"]["id"]
        self.assertEqual(created["state"]["active_version_id"], test_ver_id)
        self.assertEqual(created["worldbook"]["ai_name"], "岚·试")
        self.assertFalse(created["worldbook"]["system_prompt_enabled"])
        # 保留原有全局进化开关
        self.assertTrue(created["worldbook"]["persona_evolution_enabled"])
        self.assertTrue(created["worldbook"]["persona_micro_anchor_enabled"])

        # 新建测试窗口读取正式配置，应立即检测到当下生效的「精简测试版」
        adapter = persona_lab_adapters.AionPersonaAdapter()
        formal_now = adapter.get_formal_config()
        self.assertEqual(formal_now["display_name"], "岚·试")
        self.assertIn("精简版人设", formal_now["persona_text"])

        # 切回默认版本
        switch_res = self.client.post(f"/api/worldbook/versions/{default_id}/activate", json={"auto_backup": True})
        self.assertEqual(switch_res.status_code, 200)
        switched = switch_res.json()
        self.assertIsNone(switched["backup_version"])
        self.assertEqual(switched["worldbook"]["ai_name"], "岚")
        self.assertTrue(switched["worldbook"]["system_prompt_enabled"])
        self.assertTrue(switched["worldbook"]["persona_evolution_enabled"])
        self.assertTrue(switched["worldbook"]["persona_micro_anchor_enabled"])

        formal_back = adapter.get_formal_config()
        self.assertEqual(formal_back["display_name"], "岚")
        self.assertIn("日常版本人设", formal_back["persona_text"])

    def test_switch_auto_backups_unsaved_external_worldbook_change(self):
        init_state = self.client.get("/api/worldbook/versions").json()
        default_id = init_state["active_version_id"]

        alt = self.client.post("/api/worldbook/versions", json={
            "name": "备用版",
            "activate": False,
            "snapshot": {
                "ai_name": "岚B",
                "user_name": "知",
                "ai_persona": "[核心身份]\n备用人设",
                "ai_persona_sections": {"identity_core": "备用人设"},
                "creative_rules": "备用规则",
                "system_prompt": "备用规则",
                "system_prompt_enabled": True,
            },
        }).json()["version"]["id"]

        # 模拟外部（如人格进化）直接修改了 worldbook.json
        wb = config.load_worldbook()
        wb["ai_persona"] = "[核心身份]\n进化后尚未归档的人设"
        wb["ai_persona_sections"] = {"identity_core": "进化后尚未归档的人设"}
        config.save_worldbook(wb)

        state_before = self.client.get("/api/worldbook/versions").json()
        self.assertTrue(state_before["active_diverged"])
        self.assertEqual(state_before["active_version_id"], default_id)

        # 切换到备用版时应自动备份这份未归档内容
        res = self.client.post(f"/api/worldbook/versions/{alt}/activate", json={"auto_backup": True})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertIsNotNone(body["backup_version"])
        self.assertIn("切换前备份", body["backup_version"]["name"])
        self.assertEqual(len(body["state"]["versions"]), 3)
        self.assertEqual(body["worldbook"]["ai_name"], "岚B")

        # 切回自动备份版可找回刚刚的内容
        backup_id = body["backup_version"]["id"]
        restored = self.client.post(f"/api/worldbook/versions/{backup_id}/activate").json()
        self.assertIn("进化后尚未归档的人设", restored["worldbook"]["ai_persona"])

    def test_put_worldbook_syncs_active_version_when_store_initialized(self):
        self.client.get("/api/worldbook/versions")
        put_res = self.client.put("/api/worldbook", json={
            "ai_name": "岚·新",
            "user_name": "知",
            "ai_persona": "[核心身份]\n更新后人设",
            "user_persona": "[基础资料]\n更新后用户",
            "system_prompt": "更新规则",
            "creative_rules": "更新规则",
            "system_prompt_enabled": True,
            "ai_persona_sections": {"identity_core": "更新后人设"},
            "user_persona_sections": {"basic_profile": "更新后用户"},
        })
        self.assertEqual(put_res.status_code, 200)
        body = put_res.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["versions_state"]["active_diverged"])
        self.assertEqual(body["versions_state"]["versions"][0]["ai_name"], "岚·新")

    def test_rename_delete_and_validation_guards(self):
        init_state = self.client.get("/api/worldbook/versions").json()
        default_id = init_state["active_version_id"]

        # 禁止删除正在使用中的版本
        del_active = self.client.delete(f"/api/worldbook/versions/{default_id}")
        self.assertEqual(del_active.status_code, 400)

        # 新建第二个版本（不激活）
        v2_res = self.client.post("/api/worldbook/versions", json={"name": "旧方案", "activate": False})
        self.assertEqual(v2_res.status_code, 200)
        v2_id = v2_res.json()["version"]["id"]

        # 重复名称拦截
        dup = self.client.post("/api/worldbook/versions", json={"name": "旧方案"})
        self.assertEqual(dup.status_code, 400)

        # 重命名成功与空名拦截
        bad_rename = self.client.patch(f"/api/worldbook/versions/{v2_id}", json={"name": "   "})
        self.assertEqual(bad_rename.status_code, 400)
        ok_rename = self.client.patch(f"/api/worldbook/versions/{v2_id}", json={"name": "已改名方案"})
        self.assertEqual(ok_rename.status_code, 200)
        self.assertEqual(ok_rename.json()["version"]["name"], "已改名方案")

        # 非激活版本可正常删除
        del_v2 = self.client.delete(f"/api/worldbook/versions/{v2_id}")
        self.assertEqual(del_v2.status_code, 200)
        self.assertEqual(len(del_v2.json()["state"]["versions"]), 1)

        # 删除不存在的版本返回 404
        missing = self.client.delete("/api/worldbook/versions/wbv_not_exists")
        self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
