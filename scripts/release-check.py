#!/usr/bin/env python
"""一键本地发布门禁；不发布，不访问正式数据库。"""
from __future__ import annotations

import datetime
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import time
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_DIRS = {
    "data", "uploads", "attachments", ".attachments", ".codex-attachments",
    "aionshome-image-staging", "screenshots", "obvault", "diaryinbox", "diaries",
    "backups", "logs", ".venv", "secrets", "credentials",
}
PRIVATE_NAME = re.compile(
    r"^(?:id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|(?:credentials|secrets?)(?:[._-].*)?"
    r"|(?:19|20)\d{2}[-_.]\d{2}[-_.]\d{2}(?:[ _-](?:日记|diary|journal))?\.md)$"
    r"|\.(?:pem|key|p12|pfx|ppk|jks|keystore|sqlite3?|db|log)(?:[.-].*)?$",
    re.IGNORECASE,
)


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def git_index(root: Path) -> dict[str, tuple[str, str]]:
    raw = subprocess.check_output(
        ["git", "ls-files", "--stage", "-z"], cwd=root, timeout=30,
    )
    index = {}
    for row in raw.decode("utf-8").split("\0"):
        if not row:
            continue
        meta, rel = row.split("\t", 1)
        mode, oid, stage = meta.split()
        if stage != "0":
            raise RuntimeError("Git 暂存区有未解决的合并冲突")
        index[rel] = (mode, oid)
    if not index:
        raise RuntimeError("Git 暂存区没有跟踪文件")
    return index


def safe_paths(root: Path, index, guard) -> tuple[set[str], list[str]]:
    """先过路径和文件类型白名单；不打开已知私有路径或跳转链接。"""
    blocked = {item.path for item in guard.check_forbidden_paths(rel.lower() for rel in index)}
    safe, issues = set(), []
    for rel, (mode, _) in index.items():
        lower = rel.lower()
        # 预装玩法和占位符是守卫已允许的跟踪文件，但扫描器不读 data/ 的内容。
        if lower.startswith("aion-chat/data/") and lower not in blocked:
            continue
        path = root / rel
        if lower in blocked or PRIVATE_DIRS.intersection(lower.split("/")[:-1]) or PRIVATE_NAME.search(path.name):
            issues.append(f"{rel}：敏感路径或文件名（未读内容）")
        elif mode not in {"100644", "100755"} or path.resolve() != path or not path.is_file():
            issues.append(f"{rel}：跟踪文件缺失或不是本仓库内的普通文件")
        else:
            safe.add(rel)
    return safe, issues


def index_blobs(root: Path, objects):
    """只把已筛选的代码 blob 送给 Git，不读取其他暂存对象。"""
    with subprocess.Popen(
        ["git", "cat-file", "--batch"], cwd=root,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as git:
        try:
            for oid in objects:
                git.stdin.write(oid.encode("ascii") + b"\n")
                git.stdin.flush()
                header = git.stdout.readline().split()
                if len(header) != 3 or header[0] != oid.encode("ascii") or header[1] != b"blob":
                    raise RuntimeError("无法读取 Git 暂存的代码内容")
                size = int(header[2])
                data = git.stdout.read(size)
                if len(data) != size or git.stdout.read(1) != b"\n":
                    raise RuntimeError("Git 暂存内容读取不完整")
                yield data
            git.stdin.close()
            if git.wait(timeout=10) != 0:
                raise RuntimeError("Git 暂存内容读取失败")
        finally:
            if git.poll() is None:
                git.kill()


def credential_findings(data: bytes, patterns) -> set[tuple[int, str]]:
    if b"\x00" in data:  # 允许仓库里的非文本资源留在文件名检查范围内。
        return set()
    return {
        (number, label)
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), start=1)
        for label, pattern in patterns if pattern.search(line)
    }


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=10, check=False,
            )
        except Exception:
            pass


def _git_meta(root: Path) -> tuple[str, str, int]:
    commit = "unknown"
    dirty = "unknown"
    staged = 0
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        if head.returncode == 0 and head.stdout.strip():
            commit = head.stdout.strip()
        st = subprocess.run(
            ["git", "status", "--porcelain"], cwd=root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        if st.returncode == 0:
            lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
            dirty = "true" if lines else "false"
            staged = sum(1 for ln in lines if len(ln) >= 2 and ln[0] not in (" ", "?"))
    except Exception:
        pass
    return commit, dirty, staged


def check_private(root: Path, index, sources: list[str], issues, guard) -> bool:
    patterns = guard.API_KEY_PATTERNS
    found = list(issues)
    with_blobs = index_blobs(root, (index[rel][1] for rel in sources))
    for rel, staged in zip(sources, with_blobs, strict=True):
        target = root / rel
        findings = credential_findings(staged, patterns)
        if target.is_file():
            working = target.read_bytes()
            if working.replace(b"\r\n", b"\n") != staged:
                findings.update(credential_findings(working, patterns))
        else:
            found.append(f"{rel}：跟踪文件在工作区缺失（仅检查暂存版本）")
        for number, label in sorted(findings):
            found.append(f"{rel}:{number}：疑似 {label}（不显示内容）")
    for item in found:
        print(f"  {item}")
    print(f"  检查 {len(index)} 个跟踪路径、{len(sources)} 个代码文件的工作区和暂存版本。")
    return not found


def check_static(bump, safe: set[str]) -> bool:
    versions, usage, missing = bump.scan(tracked=safe)
    if not versions:
        raise RuntimeError("没有实际检查到静态资源版本声明")
    issues = [f"引用未跟踪、缺失或不在安全范围：{item}" for item in sorted(set(missing))]
    for rel, pages in sorted(usage.items()):
        expected_hash = versions[rel].rsplit("-", 1)[-1]
        declared = set().union(*pages.values())
        # 日期沿用声明值；以实际内容哈希为准，同时拒绝未标版本或多套声明。
        if len(declared) != 1 or not re.fullmatch(rf"\d{{8}}-{expected_hash}", next(iter(declared))):
            issues.append(f"{rel}：版本声明不一致（内容哈希 {expected_hash}；{', '.join(sorted(pages))}）")
    for item in issues:
        print(f"  {item}")
    print(f"  核对 {len(versions)} 个资源的 ?v= 声明。")
    return not issues


FAST_TIMEOUT_SECONDS = 1800


def check_fast() -> bool:
    # Gradle 常驻进程可能继承 stdout；用临时文件而非管道等待快测报告。
    temp_root = Path(ROOT.anchor) / "Temp"
    cmd = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(ROOT / "scripts" / "run-tests.ps1"), "-Profile", "fast",
    ]
    with tempfile.TemporaryFile(dir=temp_root if temp_root.is_dir() else None) as output:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT)
        try:
            returncode = proc.wait(timeout=FAST_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc.pid)
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            output.seek(0)
            report = output.read().decode("utf-8", errors="replace")
            if report.strip():
                print(report.rstrip())
            print(f"  快测 fast 超过 {FAST_TIMEOUT_SECONDS}s 超时，已终止进程树并按失败处理。")
            return False
        output.seek(0)
        report = output.read().decode("utf-8", errors="replace")
    print(report.rstrip())
    return returncode == 0 and any(
        line.startswith("RESULT: PASS (") for line in report.splitlines()
    )


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

    @cache
    def scan_scope():
        guard = load_script("guard-check")
        index = git_index(ROOT)
        safe, issues = safe_paths(ROOT, index, guard)
        # 此门禁只读源码与配置文本；不读文档/日记/日志、图片或附件内容。
        extensions = guard.TEXT_EXTENSIONS - {".md", ".txt", ".jsonl"}
        sources = sorted(rel for rel in safe if Path(rel).suffix.lower() in extensions or Path(rel).name == ".env.example")
        if not sources:
            raise RuntimeError("没有可检查的跟踪代码")
        return guard, index, safe, sources, issues

    def guard_check():
        guard, _, _, sources, _ = scan_scope()
        violations, debt = guard.run_checks(
            ROOT, sources, all_mode=True, baseline_path=ROOT / guard.DEFAULT_BASELINE_REL,
            include_static=False,
        )
        for item in violations:
            print(f"  [{item.rule}] {item.path}:{item.line} — {item.fix_hint}")
        print(f"  {len(sources)} 个代码文件，{len(violations)} 处新增违规，命中历史欠账 {debt} 条。")
        return not violations

    def private_check():
        guard, index, _, sources, issues = scan_scope()
        return check_private(ROOT, index, sources, issues, guard)

    def fast_check():
        if scan_scope()[4]:
            raise RuntimeError("跟踪路径未通过安全检查；不让快测间接打开这些文件")
        return check_fast()

    rows = []
    started_at = datetime.datetime.now().astimezone().isoformat()
    total = time.perf_counter()
    for title, check in (
        ("守卫检查", guard_check),
        ("静态资源版本", lambda: check_static(load_script("bump-static-versions"), scan_scope()[2])),
        ("私有路径与凭据", private_check),
        ("快测 fast", fast_check),
    ):
        print(f"\n== {title} ==")
        start = time.perf_counter()
        try:
            ok = check()
        except Exception as exc:
            print(f"  检查未完成：{exc}")
            ok = False
        rows.append((title, ok, time.perf_counter() - start))

    print("\n检查项 | 结果 | 耗时")
    for title, ok, elapsed in rows:
        status = "PASS 通过" if ok else "FAIL 失败/未完成"
        if not ok and sys.stdout.isatty():
            status = f"\033[31m{status}\033[0m"
        print(f"{title} | {status} | {elapsed:.2f}s")
    passed = all(ok for _, ok, _ in rows)
    commit, dirty, staged = _git_meta(ROOT)
    exit_code = 0 if passed else 1
    print(
        f"META: commit={commit} dirty={dirty} staged={staged} "
        f"started={started_at} exit={exit_code}"
    )
    print(f"RESULT: {'PASS' if passed else 'FAIL'} ({time.perf_counter() - total:.2f}s)")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
