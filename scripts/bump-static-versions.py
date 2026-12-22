#!/usr/bin/env python
"""统一 static/ 资源在 HTML / JS 里的 ?v= 版本号。

背景：项目约定「改了 static/ 下的 js / css，要顺手 bump 引用处的 ?v= 版本号」，
否则浏览器和 Android WebView 会继续吃缓存里的旧文件。但手工 bump 极易漏：

- 同一个资源在十几个页面里各写一个版本号，改一处、漏其余，浏览器会当成不同资源，
  于是出现「我改了 common.js，有的页面变了有的没变」。
- 共享资源（common.js / common.css / theme.js）干脆没有版本号，无从 bump。

本脚本按「内容哈希 + 最后提交日期」为每个资源算一个版本号，并写回所有引用处，
保证同一个资源在任何地方都是同一个版本号。默认改写；--check 只体检不改。

版本号为什么带内容哈希：只带日期的话，同一天改两次文件，版本号不变，
第二次改动就不会让浏览器重新拉取——这正是「改了没生效」的另一种形态。
哈希让版本号随内容精确变化。

扫描范围包括 HTML 与 JS/CSS：JS 里也会运行时引用 static 资源
（theme.js 动态插入 theme.css、common.js 动态 import home-popups.js），
这些引用同样要带一致的版本号，否则同一个文件会同时以两个 URL 被浏览器缓存。

用法：
    python scripts/bump-static-versions.py            # 写回所有引用处
    python scripts/bump-static-versions.py --check    # 只体检，不一致时退出码 1
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = REPO_ROOT / "aion-chat" / "static"
STATIC_PREFIX = "/static/"
HASH_LENGTH = 6

# 只匹配本仓库 static/ 下的本地资源引用。
# 末尾的负向前瞻很关键：否则 "samples.json" 里的 ".js" 会被当成 js 后缀，
# 把 .json 引用错改成 .js?v=xxx。
URL_RE = re.compile(
    r"(?P<path>/static/[A-Za-z0-9_\-./]*?\.(?:js|css))(?![A-Za-z0-9_])(?P<query>\?[A-Za-z0-9_\-.&=]*)?"
)
ASSET_SUFFIXES = (".js", ".css")
MAX_ROUNDS = 3


def run_git(args: list[str]) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _last_commit_dates() -> dict[str, str]:
    """一次性拿到 static/ 下各文件最后一次提交日期。

    逐个文件跑 git log 太慢（上百个资源就是上百次子进程），
    这里用一次 git log --name-only 解析出完整映射。
    """
    output = run_git([
        "log", "--format=%x00%cd", "--date=format:%Y%m%d", "--name-only", "--",
        "aion-chat/static",
    ])
    dates: dict[str, str] = {}
    current_date = ""
    for line in output.splitlines():
        if line.startswith("\x00"):
            current_date = line[1:].strip()
            continue
        name = line.strip()
        if not name or not current_date:
            continue
        # git log 按时间倒序，第一次出现的就是最后一次提交
        dates.setdefault(name, current_date)
    return dates


def _dirty_files() -> set[str]:
    """static/ 下有未提交改动的文件（含未跟踪）。"""
    output = run_git(["status", "--porcelain", "--", "aion-chat/static"])
    dirty: set[str] = set()
    for line in output.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip().strip('"')
        if " -> " in path:  # 重命名
            path = path.split(" -> ", 1)[1]
        dirty.add(path)
    return dirty


def asset_date(rel_path: str, dates: dict[str, str], dirty: set[str]) -> str:
    """资源版本号里的日期部分：最后提交日期；未提交改动则用今天。"""
    if rel_path in dirty:
        return time.strftime("%Y%m%d")
    committed = dates.get(rel_path)
    if committed:
        return committed
    target = REPO_ROOT / rel_path
    if target.is_file():
        return time.strftime("%Y%m%d", time.localtime(target.stat().st_mtime))
    return time.strftime("%Y%m%d")


def _normalized_asset_bytes(target: Path) -> bytes:
    """统一将 CRLF 规范化为 LF 后再算哈希，避免 Windows/Linux 与 core.autocrlf 差异造成误报。"""
    return target.read_bytes().replace(b"\r\n", b"\n")


def asset_version(rel_path: str, dates: dict[str, str], dirty: set[str]) -> str:
    """版本号 = 日期 + 内容哈希前缀，例如 20261121-a1b2c3。"""
    target = REPO_ROOT / rel_path
    digest = hashlib.sha256(_normalized_asset_bytes(target)).hexdigest()[:HASH_LENGTH]
    return f"{asset_date(rel_path, dates, dirty)}-{digest}"


def apply_version(url: str, version: str) -> str:
    """把 URL 里的 v 参数替换成指定版本号；没有就补上；其它参数原样保留。"""
    path, sep, query = url.partition("?")
    if not sep:
        return f"{path}?v={version}"
    parts: list[str] = []
    replaced = False
    for part in query.split("&"):
        if not part:
            continue
        if part.split("=", 1)[0] == "v":
            if not replaced:
                parts.append(f"v={version}")
                replaced = True
            continue
        parts.append(part)
    if not replaced:
        parts.append(f"v={version}")
    return path + "?" + "&".join(parts)


def collect_scannable_files() -> list[Path]:
    """需要扫描的源文件。"""
    files: list[Path] = []
    for pattern in ("*.html", "*.js", "*.css"):
        files.extend(sorted(STATIC_DIR.glob(pattern)))
    return files


def rel_for(path: str) -> str:
    return "aion-chat" + STATIC_PREFIX + path[len(STATIC_PREFIX):]


def scan(*, tracked: set[str] | None = None) -> tuple[dict[str, str], dict[str, dict[str, set[str]]], list[str]]:
    """返回 (资源->版本号, 资源->{来源文件: 版本号集合}, 引用了但文件不存在的资源)。"""
    versions: dict[str, str] = {}
    usage: dict[str, dict[str, set[str]]] = {}
    missing: list[str] = []
    dates = _last_commit_dates()
    dirty = _dirty_files()
    for source in collect_scannable_files():
        if tracked is not None and source.relative_to(REPO_ROOT).as_posix() not in tracked:
            continue
        content = source.read_bytes().decode("utf-8")
        for match in URL_RE.finditer(content):
            path = match.group("path")
            if not path.endswith(ASSET_SUFFIXES):
                continue
            rel = rel_for(path)
            if (tracked is not None and rel not in tracked) or not (REPO_ROOT / rel).is_file():
                missing.append(f"{source.name} -> {path}")
                continue
            if rel not in versions:
                versions[rel] = asset_version(rel, dates, dirty)
            current = {
                part[2:] for part in (match.group("query") or "").lstrip("?").split("&")
                if part.startswith("v=")
            }
            usage.setdefault(rel, {}).setdefault(source.name, set()).update(current or {""})
    return versions, usage, missing


def rewrite(versions: dict[str, str]) -> int:
    changed_files = 0
    for source in collect_scannable_files():
        original = source.read_bytes().decode("utf-8")

        def replace(match: re.Match[str]) -> str:
            path = match.group("path")
            if not path.endswith(ASSET_SUFFIXES):
                return match.group(0)
            version = versions.get(rel_for(path))
            if not version:
                return match.group(0)
            return apply_version(path + (match.group("query") or ""), version)

        updated = URL_RE.sub(replace, original)
        if updated != original:
            source.write_bytes(updated.encode("utf-8"))
            changed_files += 1
    return changed_files


def report(versions: dict[str, str], usage: dict[str, dict[str, set[str]]], missing: list[str]) -> list[str]:
    problems: list[str] = []
    if missing:
        problems.append("以下引用指向不存在的文件：")
        problems.extend(f"  - {item}" for item in sorted(set(missing)))
    for rel, per_page in sorted(usage.items()):
        expected = versions.get(rel, "")
        stale = sorted(
            name for name, values in per_page.items() if values != {expected}
        )
        if stale:
            detail = ", ".join(
                f"{name}={sorted(per_page[name])[0]}" for name in stale
            )
            problems.append(f"{rel}: 版本号过期或缺失（应为 {expected}；{detail}）")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description="统一 static/ 资源的 ?v= 版本号")
    parser.add_argument("--check", action="store_true", help="只体检，不一致时退出码 1")
    args = parser.parse_args()

    if not STATIC_DIR.is_dir():
        print(f"找不到静态目录：{STATIC_DIR}", file=sys.stderr)
        return 2

    if args.check:
        versions, usage, missing = scan()
        problems = report(versions, usage, missing)
        if problems:
            print("版本号问题：")
            for item in problems:
                print(f"  {item}" if item.startswith("  ") else f"- {item}")
            print(f"\n共 {len([p for p in problems if not p.startswith('  ')])} 处问题。"
                  "运行 scripts/bump-static-versions.py 修正。")
            return 1
        print(f"版本号一致（共 {len(versions)} 个资源）。")
        return 0

    total_changed = 0
    rounds = 0
    for rounds in range(1, MAX_ROUNDS + 1):
        versions, usage, missing = scan()
        changed = rewrite(versions)
        total_changed += changed
        if changed == 0:
            break

    versions, usage, missing = scan()
    problems = report(versions, usage, missing)
    print(f"已更新 {total_changed} 个文件（{rounds} 轮），覆盖 {len(versions)} 个资源的版本号。")
    if problems:
        print("仍有以下问题：")
        for item in problems:
            print(f"  {item}" if item.startswith("  ") else f"- {item}")
        return 1
    print("全部引用版本号已一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
