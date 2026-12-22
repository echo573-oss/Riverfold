"""scripts/worktree.py 与 cli_delegate 安全清理（Junction/硬链接）的回归测试。"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


worktree = _load("_test_worktree_mod", "worktree.py")
cli_delegate = _load("_test_cli_delegate_mod", "cli_delegate.py")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


class WorktreeSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="aion_wt_tool_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _init_repo(self) -> Path:
        repo = self.root / "main-repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")
        (repo / ".venv" / "Scripts").mkdir(parents=True)
        (repo / ".venv" / "Scripts" / "sentinel.txt").write_text("MUST-SURVIVE", encoding="utf-8")
        (repo / "AionApp").mkdir()
        (repo / "AionApp" / "local.properties").write_text("sdk.dir=FAKE\n", encoding="utf-8")
        aar = repo / "AionApp" / "app" / "libs" / "sherpa-onnx-1.13.8.aar"
        aar.parent.mkdir(parents=True)
        aar.write_bytes(b"fake-aar-payload")
        return repo

    def test_remove_tree_safely_preserves_junction_target(self) -> None:
        external = self.root / "external-venv"
        external.mkdir()
        sentinel = external / "keep.txt"
        sentinel.write_text("keep-me", encoding="utf-8")

        box = self.root / "box"
        box.mkdir()
        (box / "ordinary.txt").write_text("bye", encoding="utf-8")
        worktree._create_dir_link(box / ".venv", external)
        self.assertTrue(worktree.is_reparse_point(box / ".venv"))

        worktree.remove_tree_safely(box)

        self.assertFalse(os.path.lexists(box))
        self.assertTrue(sentinel.is_file())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep-me")

    def test_create_init_status_and_safe_remove(self) -> None:
        repo = self._init_repo()
        wt = self.root / "wt-1"
        self.assertEqual(
            worktree.main(["--main-repo", str(repo), "create", str(wt), "--branch", "feat/x", "--base-ref", "main"]),
            0,
        )
        self.assertTrue(worktree.is_reparse_point(wt / ".venv"))
        self.assertTrue((wt / "AionApp" / "local.properties").is_file())
        wt_aar = wt / "AionApp" / "app" / "libs" / "sherpa-onnx-1.13.8.aar"
        self.assertTrue(wt_aar.is_file())
        self.assertEqual(worktree.main(["--main-repo", str(repo), "status"]), 0)

        # 未提交改动在未传 --force 时必须拒绝删除
        (wt / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            worktree.remove_worktree(repo, str(wt), force=False)
        self.assertTrue(wt.is_dir())

        # 显式 --force 移除后，主仓库的 .venv 与 AAR 必须完好无损
        worktree.remove_worktree(repo, str(wt), force=True)
        self.assertFalse(os.path.lexists(wt))
        self.assertEqual(
            (repo / ".venv" / "Scripts" / "sentinel.txt").read_text(encoding="utf-8"),
            "MUST-SURVIVE",
        )
        self.assertEqual(
            (repo / "AionApp" / "app" / "libs" / "sherpa-onnx-1.13.8.aar").read_bytes(),
            b"fake-aar-payload",
        )

    def test_refuses_main_repo_and_unregistered_external_path(self) -> None:
        from unittest.mock import patch

        repo = self._init_repo()
        with self.assertRaises(ValueError):
            worktree.remove_worktree(repo, str(repo), force=True)
        outside = self.root / "not-a-worktree"
        outside.mkdir()
        with patch.object(worktree, "_default_temp_root", return_value=self.root / "other-temp"):
            with self.assertRaises(ValueError):
                worktree.remove_worktree(repo, str(outside), force=True)
        temp_root = self.root / "fake-temp"
        temp_root.mkdir()
        (temp_root / "keep.txt").write_text("keep", encoding="utf-8")
        with patch.object(worktree, "_default_temp_root", return_value=temp_root):
            with self.assertRaises(ValueError):
                worktree.remove_worktree(repo, str(temp_root), force=True)
        with patch.object(cli_delegate, "_default_temp_root", return_value=temp_root):
            self.assertEqual(cli_delegate.cleanup_worktree(repo, str(temp_root)), 1)
        self.assertTrue((temp_root / "keep.txt").is_file())

    def test_cli_delegate_cleanup_preserves_junction_target(self) -> None:
        repo = self._init_repo()
        wt = self.root / "wt-delegate"
        _git(repo, "worktree", "add", "--detach", str(wt), "main")
        worktree._create_dir_link(wt / ".venv", repo / ".venv")

        rc = cli_delegate.cleanup_worktree(repo, str(wt))
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.lexists(wt))
        self.assertEqual(
            (repo / ".venv" / "Scripts" / "sentinel.txt").read_text(encoding="utf-8"),
            "MUST-SURVIVE",
        )


if __name__ == "__main__":
    unittest.main()
