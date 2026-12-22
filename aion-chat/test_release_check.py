"""门禁只用临时文件和 Git 暂存区验证反例。"""
import hashlib
import importlib.util
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def gate():
    path = Path(__file__).resolve().parents[1] / "scripts" / "release-check.py"
    spec = importlib.util.spec_from_file_location("release_check_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_detects_staged_only_secret_and_never_reads_private_paths(gate, tmp_path, capsys, monkeypatch):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, timeout=30)

    git("init", "-q")
    code = tmp_path / "app.py"
    fixture_secret = "sk-" + "A" * 25
    code.write_text(f'token = "{fixture_secret}"', encoding="utf-8")
    git("add", "app.py")
    code.write_text("token = None", encoding="utf-8")
    journal = tmp_path / "DiaryInbox" / "sample.md"
    journal.parent.mkdir()
    journal.write_text("测试占位", encoding="utf-8")
    (tmp_path / "2026-12-02.md").touch()
    (tmp_path / "2026-12-02-release-plan.md").touch()
    git("add", "DiaryInbox/sample.md", "2026-12-02.md", "2026-12-02-release-plan.md")

    guard = gate.load_script("guard-check")
    index = gate.git_index(tmp_path)
    safe, issues = gate.safe_paths(tmp_path, index, guard)
    assert safe == {"app.py", "2026-12-02-release-plan.md"}
    original = Path.read_bytes

    def only_code(path):
        assert path == code
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", only_code)
    assert not gate.check_private(tmp_path, index, ["app.py"], issues, guard)
    output = capsys.readouterr().out
    assert "DiaryInbox/sample.md" in output
    assert "2026-12-02.md" in output
    assert "app.py:1" in output
    assert fixture_secret not in output


def test_static_rejects_a_stale_duplicate_next_to_valid_reference(gate, tmp_path, monkeypatch):
    bump = gate.load_script("bump-static-versions")
    static = tmp_path / "aion-chat" / "static"
    static.mkdir(parents=True)
    monkeypatch.setattr(bump, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(bump, "STATIC_DIR", static)
    monkeypatch.setattr(bump, "_last_commit_dates", dict)
    monkeypatch.setattr(bump, "_dirty_files", set)
    js = b"const value = 1;"
    (static / "demo.js").write_bytes(js)
    page = static / "demo.html"
    valid = f'<script src="/static/demo.js?v=20261202-{hashlib.sha256(js).hexdigest()[:6]}"></script>'
    page.write_text(valid, encoding="utf-8")
    safe = {"aion-chat/static/demo.js", "aion-chat/static/demo.html"}
    assert gate.check_static(bump, safe)
    page.write_text(valid + '<script src="/static/demo.js"></script>', encoding="utf-8")
    assert not gate.check_static(bump, safe)
    page.write_text(valid + '<script src="/static/missing.js"></script>', encoding="utf-8")
    assert not gate.check_static(bump, safe)


@pytest.mark.parametrize(("code", "stdout", "expected"), [
    (0, "RESULT: PASS (1.00s)\n", True),
    (0, "", False),
    (1, "RESULT: PASS (1.00s)\n", False),
])
def test_fast_requires_exit_code_and_actual_result(gate, monkeypatch, code, stdout, expected):
    class FakeProc:
        pid = 12345

        def __init__(self, args, *, stdout: object, **_):
            assert args[-2:] == ["-Profile", "fast"]
            stdout.write(report.encode("utf-8"))

        def wait(self, timeout=None):
            return code

    report = stdout
    monkeypatch.setattr(gate.subprocess, "Popen", FakeProc)
    assert gate.check_fast() is expected


def test_fast_timeout_kills_process_tree_and_fails(gate, monkeypatch, capsys):
    killed = []

    class HangingProc:
        pid = 54321

        def __init__(self, args, *, stdout: object, **_):
            stdout.write(b"partial output\n")

        def wait(self, timeout=None):
            if timeout == gate.FAST_TIMEOUT_SECONDS:
                raise subprocess.TimeoutExpired("fast", timeout)
            return 1

        def kill(self):
            killed.append("kill")

    monkeypatch.setattr(gate.subprocess, "Popen", HangingProc)
    monkeypatch.setattr(gate, "_kill_process_tree", lambda pid: killed.append(("tree", pid)))
    assert gate.check_fast() is False
    assert ("tree", 54321) in killed
    out = capsys.readouterr().out
    assert "partial output" in out
    assert "超时" in out
