"""digest 锚点的原子写与损坏回退。

锚点文件被写坏过一次：读取失败若当成「从未总结过」，整张 messages 表会重新
进入 digest 取数范围，造成大面积重复总结。所以这里锁定两条行为——
写入不留半截文件，读取损坏时回退到上一份备份值。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config


def _temp_dir():
    # 跟随项目约定：测试临时目录优先走非系统盘，避免占满 C 盘
    return tempfile.TemporaryDirectory(dir=config._preferred_test_temp_dir())


class DigestAnchorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _temp_dir()
        self.root = Path(self.tmp.name)
        self.anchor = self.root / "digest_anchor.json"
        self.backup = self.root / "digest_anchor.json.bak"
        patcher = patch.multiple(
            config,
            DIGEST_ANCHOR_PATH=self.anchor,
            DIGEST_ANCHOR_BACKUP_PATH=self.backup,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_round_trip(self):
        config.save_digest_anchor(1234.5)
        self.assertEqual(config.load_digest_anchor(), 1234.5)

    def test_save_keeps_previous_value_as_backup(self):
        config.save_digest_anchor(100.0)
        config.save_digest_anchor(200.0)
        self.assertEqual(config.load_digest_anchor(), 200.0)
        backup = json.loads(self.backup.read_text(encoding="utf-8"))
        self.assertEqual(backup["last_digest_ts"], 100.0)

    def test_corrupted_primary_falls_back_to_backup(self):
        config.save_digest_anchor(100.0)
        config.save_digest_anchor(200.0)
        self.anchor.write_text("{ 这不是合法 JSON", encoding="utf-8")
        self.assertEqual(config.load_digest_anchor(), 100.0)

    def test_truncated_primary_falls_back_to_backup(self):
        config.save_digest_anchor(100.0)
        config.save_digest_anchor(200.0)
        self.anchor.write_text('{"last_digest_ts": 20', encoding="utf-8")
        self.assertEqual(config.load_digest_anchor(), 100.0)

    def test_no_backup_and_corrupted_primary_returns_zero(self):
        self.assertEqual(config.load_digest_anchor(), 0.0)
        self.anchor.write_text("{ 这不是合法 JSON", encoding="utf-8")
        self.assertEqual(config.load_digest_anchor(), 0.0)

    def test_missing_field_and_nonfinite_progress_fall_back_but_explicit_zero_wins(self):
        self.backup.write_text('{"last_digest_ts": 100}', encoding="utf-8")
        for raw in ('{}', '[]', '{"last_digest_ts":true}', '{"last_digest_ts":"NaN"}', '{"last_digest_ts":1e999}'):
            self.anchor.write_text(raw, encoding="utf-8")
            self.assertEqual(config.load_digest_anchor(), 100, raw)
        self.anchor.write_text('{"last_digest_ts":0}', encoding="utf-8")
        self.assertEqual(config.load_digest_anchor(), 0)

    def test_save_leaves_no_temp_file_and_primary_is_parsable(self):
        config.save_digest_anchor(42.0)
        self.assertFalse((self.root / "digest_anchor.json.tmp").exists())
        self.assertTrue(self.anchor.exists())
        json.loads(self.anchor.read_text(encoding="utf-8"))

    def test_backup_write_also_leaves_no_temp_file(self):
        config.save_digest_anchor(1.0)
        config.save_digest_anchor(2.0)
        self.assertFalse((self.root / "digest_anchor.json.bak.tmp").exists())


class AtomicWriteJsonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _temp_dir()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_atomic_write_roundtrip_and_no_leftover_tmp(self):
        target = self.root / "nested" / "cfg.json"
        config.atomic_write_json(target, {"a": 1, "中文": "测试"})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1, "中文": "测试"})
        config.atomic_write_json(target, {"a": 2})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 2})
        leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_atomic_write_preserves_original_on_error_and_cleans_tmp(self):
        target = self.root / "cfg.json"
        config.atomic_write_json(target, {"ok": True})

        with self.assertRaises(TypeError):
            config.atomic_write_json(target, {"bad": object()})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.endswith(".tmp")], [])

        with patch("config.os.replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                config.atomic_write_json(target, {"ok": False})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.endswith(".tmp")], [])

    def test_config_save_helpers_write_atomically_without_tmp_files(self):
        settings_path = self.root / "settings.json"
        worldbook_path = self.root / "worldbook.json"
        status_path = self.root / "chat_status.json"
        index_path = self.root / "chats" / "_index.json"
        cam_path = self.root / "cam_config.json"

        with patch.multiple(
            config,
            SETTINGS_PATH=settings_path,
            WORLDBOOK_PATH=worldbook_path,
            CHAT_STATUS_PATH=status_path,
            INDEX_PATH=index_path,
            CAM_CONFIG_PATH=cam_path,
        ):
            config.save_settings({"model": "sol"})
            config.save_worldbook({"ai_name": "岚"})
            config.save_chat_status("在客厅")
            config.save_file_index({"c1": {"title": "t1"}})
            config.save_cam_config({"monitor_enabled": False})

        self.assertEqual(json.loads(settings_path.read_text(encoding="utf-8"))["model"], "sol")
        self.assertEqual(json.loads(worldbook_path.read_text(encoding="utf-8"))["ai_name"], "岚")
        self.assertEqual(json.loads(status_path.read_text(encoding="utf-8"))["status"], "在客厅")
        self.assertEqual(json.loads(index_path.read_text(encoding="utf-8"))["c1"]["title"], "t1")
        self.assertFalse(json.loads(cam_path.read_text(encoding="utf-8"))["monitor_enabled"])
        self.assertEqual(list(self.root.rglob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
