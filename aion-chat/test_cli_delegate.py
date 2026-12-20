"""scripts/cli_delegate.py 最小行为回归测试：白名单校验、命令拼装、worktree 隔离、越权拦截与清理。"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "cli_delegate.py"

_SPEC = importlib.util.spec_from_file_location("cli_delegate", _SCRIPT_PATH)
assert _SPEC and _SPEC.loader
cli_delegate = importlib.util.module_from_spec(_SPEC)
sys.modules["cli_delegate"] = cli_delegate
_SPEC.loader.exec_module(cli_delegate)


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {args} failed: {proc.stderr or proc.stdout}")


class CliDelegateUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="aion_cli_delegate_")
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test@example.com")
        (self.repo / "aion-chat").mkdir()
        (self.repo / "aion-chat" / "module_a.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "aion-chat" / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")

    def tearDown(self):
        # 先清理可能登记的 worktree，再删临时目录
        subprocess.run(["git", "-C", str(self.repo), "worktree", "prune"], capture_output=True, check=False, timeout=30)
        self._tmp.cleanup()

    def test_validate_allow_paths_and_matching(self):
        paths = cli_delegate.validate_allow_paths(
            self.repo, ["aion-chat/module_a.py", "aion-chat/sub/"]
        )
        self.assertEqual(paths, ["aion-chat/module_a.py", "aion-chat/sub/"])
        self.assertTrue(cli_delegate.matches_allow_paths("aion-chat/module_a.py", paths))
        self.assertTrue(cli_delegate.matches_allow_paths("aion-chat/sub/new.py", paths))
        self.assertFalse(cli_delegate.matches_allow_paths("aion-chat/other.py", paths))

        with self.assertRaises(ValueError):
            cli_delegate.validate_allow_paths(self.repo, ["../outside.py"])
        with self.assertRaises(ValueError):
            cli_delegate.validate_allow_paths(self.repo, ["aion-chat/data/chat.db"])
        with self.assertRaises(ValueError):
            cli_delegate.validate_allow_paths(self.repo, [".env"])

    def test_build_engine_commands_for_codex_and_kiro(self):
        out_dir = self.root / "out"
        wt = out_dir / "worktree"
        out_file = out_dir / "cli-output.md"

        codex_cfg = cli_delegate.DelegateConfig(
            repo_root=self.repo,
            engine="codex",
            base_ref="HEAD",
            base_hash="deadbeef",
            task_text="test",
            allow_paths=[],
            test_cmd="",
            model="gpt-6.2-sol",
            effort="high",
            timeout=300,
            out_dir=out_dir,
            worktree_dir=wt,
            reuse_worktree=False,
            dry_run=False,
        )
        codex_cmd = cli_delegate.build_engine_command(codex_cfg, "codex.cmd", out_file)
        self.assertEqual(codex_cmd[:4], ["codex.cmd", "exec", "-m", "gpt-6.2-sol"])
        self.assertIn("-s", codex_cmd)
        self.assertIn("workspace-write", codex_cmd)
        self.assertIn(str(wt), codex_cmd)
        self.assertEqual(codex_cmd[-1], "-")

        kiro_cfg = cli_delegate.DelegateConfig(
            repo_root=self.repo,
            engine="kiro",
            base_ref="HEAD",
            base_hash="deadbeef",
            task_text="test",
            allow_paths=[],
            test_cmd="",
            model="claude-opus-5.5",
            effort="high",
            timeout=300,
            out_dir=out_dir,
            worktree_dir=wt,
            reuse_worktree=False,
            dry_run=False,
        )
        kiro_cmd = cli_delegate.build_engine_command(kiro_cfg, "kiro-cli.exe", out_file)
        self.assertEqual(
            kiro_cmd,
            [
                "kiro-cli.exe",
                "chat",
                "--no-interactive",
                "--trust-workspace",
                "--trust-all-tools",
                "--wrap",
                "never",
                "--model",
                "claude-opus-5.5",
                "--effort",
                "high",
            ],
        )

    def _make_fake_cli(self, name: str, script_body: str) -> Path:
        py_script = self.root / f"{name}.py"
        py_script.write_text(script_body, encoding="utf-8")
        wrapper = self.root / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return wrapper

    def test_end_to_end_kiro_pass_reuse_and_cleanup(self):
        fake_kiro = self._make_fake_cli(
            "fake_kiro",
            "import os, sys\n"
            "from pathlib import Path\n"
            "prompt = sys.stdin.read()\n"
            "assert 'AIONSHOME_DATA_DIR' in os.environ\n"
            "assert '任务要求与接口契约' in prompt\n"
            "Path('aion-chat/module_a.py').write_text('VALUE = 2\\n', encoding='utf-8')\n"
            "Path('aion-chat/new_helper.py').write_text('OK = True\\n', encoding='utf-8')\n"
            "print('已完成实现并通过增量测试')\n",
        )
        out_dir = self.root / "run1"
        with patch.dict(os.environ, {"KIRO_BIN": str(fake_kiro)}):
            rc = cli_delegate.main([
                "--repo-root", str(self.repo),
                "--engine", "kiro",
                "--task", "实现 module_a 更新",
                "--allow-paths", "aion-chat/module_a.py", "aion-chat/new_helper.py",
                "--out-dir", str(out_dir),
            ])
        self.assertEqual(rc, 0)
        summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["status"], "PASS")
        self.assertEqual(summary["main_workspace_changed"], [])
        self.assertEqual(sorted(summary["worktree_changed"]), ["aion-chat/module_a.py", "aion-chat/new_helper.py"])
        self.assertEqual((self.repo / "aion-chat" / "module_a.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        patch_text = (out_dir / "worktree.patch").read_text(encoding="utf-8")
        self.assertIn("VALUE = 2", patch_text)
        self.assertIn("new file mode 100644", patch_text)

        # 复用同一个 worktree 再跑一轮，随后清理
        out_dir2 = self.root / "run2"
        with patch.dict(os.environ, {"KIRO_BIN": str(fake_kiro)}):
            rc2 = cli_delegate.main([
                "--repo-root", str(self.repo),
                "--engine", "kiro",
                "--worktree", summary["worktree"],
                "--task", "继续微调",
                "--allow-paths", "aion-chat/module_a.py", "aion-chat/new_helper.py",
                "--out-dir", str(out_dir2),
            ])
        self.assertEqual(rc2, 0)
        self.assertEqual(cli_delegate.main(["--repo-root", str(self.repo), "--cleanup", summary["worktree"]]), 0)
        self.assertFalse(Path(summary["worktree"]).exists())

    def test_scope_and_main_workspace_violations_blocked(self):
        fake_bad_scope = self._make_fake_cli(
            "fake_scope",
            "from pathlib import Path\n"
            "Path('aion-chat/other.py').write_text('OTHER = 999\\n', encoding='utf-8')\n"
            "print('modified other')\n",
        )
        out_dir = self.root / "run_scope"
        with patch.dict(os.environ, {"KIRO_BIN": str(fake_bad_scope)}):
            rc = cli_delegate.main([
                "--repo-root", str(self.repo),
                "--engine", "kiro",
                "--task", "只允许改 module_a",
                "--allow-paths", "aion-chat/module_a.py",
                "--out-dir", str(out_dir),
            ])
        self.assertEqual(rc, 1)
        summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["status"], "SCOPE_VIOLATION")
        self.assertEqual(summary["out_of_scope"], ["aion-chat/other.py"])
        cli_delegate.main(["--repo-root", str(self.repo), "--cleanup", summary["worktree"]])

        fake_main_touch = self._make_fake_cli(
            "fake_main",
            f"from pathlib import Path\n"
            f"Path(r'{self.repo / 'aion-chat' / 'other.py'}').write_text('POLLUTED\\n', encoding='utf-8')\n"
            "print('touched main')\n",
        )
        out_dir_m = self.root / "run_main"
        with patch.dict(os.environ, {"KIRO_BIN": str(fake_main_touch)}):
            rc_m = cli_delegate.main([
                "--repo-root", str(self.repo),
                "--engine", "kiro",
                "--task", "禁止碰主工作区",
                "--allow-paths", "aion-chat/module_a.py",
                "--out-dir", str(out_dir_m),
            ])
        self.assertEqual(rc_m, 1)
        summary_m = json.loads((out_dir_m / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary_m["status"], "MAIN_WORKSPACE_VIOLATION")
        self.assertEqual(summary_m["main_workspace_changed"], ["aion-chat/other.py"])
        cli_delegate.main(["--repo-root", str(self.repo), "--cleanup", summary_m["worktree"]])


if __name__ == "__main__":
    unittest.main()
