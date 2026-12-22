#!/usr/bin/env python
"""Riverfold 独立 git worktree 统一管理脚本（创建 / 初始化 / 状态 / 安全清理）。

设计重点：
1. 纯标准库实现，优先兼容 Windows（NTFS Junction 与硬链接）并保持 POSIX 可用。
2. 任何清理路径都先逐层摘除 Junction / 符号链接本身（不递归进入目标目录），
   彻底避免 Python 3.11 Windows 下 shutil.rmtree 顺着 .venv 联接误删主仓库依赖。
3. 严禁删除主仓库、未登记且不在临时目录内的路径；存在未提交改动时默认拒绝移除（需显式 --force）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_TEMP_ROOT = Path("D:/Temp")
SHARED_VENV_RELS = (
    ".venv",
    "AionsHome-Visitor-Lounge/.venv",
)
COPIED_FILE_RELS = (
    "AionApp/local.properties",
)
HARDLINK_OR_COPY_RELS = (
    "AionApp/app/libs/sherpa-onnx-1.13.8.aar",
)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _run_git(repo_root: Path, args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def is_reparse_point(path: Path) -> bool:
    """判断路径本身是否为符号链接或 Windows NTFS Junction / 重解析点。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(attrs & reparse_flag)


def unlink_reparse_point(path: Path) -> None:
    """仅摘除符号链接 / NTFS Junction 本体，绝不删除目标目录内容。"""
    if not is_reparse_point(path):
        raise ValueError(f"拒绝按重解析点删除普通路径：{path}")
    try:
        os.unlink(path)
    except OSError:
        # Windows 上 NTFS 目录联接（Junction）需通过 rmdir 摘除链接本体。
        os.rmdir(path)


def detach_reparse_points(root: Path) -> list[Path]:
    """扫描并安全摘除目录树内所有符号链接 / NTFS Junction，不跟随进入目标。"""
    detached: list[Path] = []
    if not os.path.lexists(root):
        return detached
    if is_reparse_point(root):
        unlink_reparse_point(root)
        return [root]
    if not root.is_dir():
        return detached

    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            entry_path = Path(entry.path)
            if is_reparse_point(entry_path):
                unlink_reparse_point(entry_path)
                detached.append(entry_path)
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry_path)
            except OSError:
                continue
    return detached


def _clear_readonly(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def remove_tree_safely(target: Path) -> None:
    """安全删除目录树：先摘除所有 Junction / symlink，绝不顺着联接误删外部目录。"""
    if not os.path.lexists(target):
        return
    if is_reparse_point(target):
        unlink_reparse_point(target)
        return
    if target.is_file():
        _clear_readonly(target)
        target.unlink()
        return

    detach_reparse_points(target)
    for dirpath, dirnames, filenames in os.walk(target, topdown=False, followlinks=False):
        base = Path(dirpath)
        for name in filenames:
            fp = base / name
            if is_reparse_point(fp):
                unlink_reparse_point(fp)
            else:
                _clear_readonly(fp)
                fp.unlink()
        for name in dirnames:
            dp = base / name
            if is_reparse_point(dp):
                unlink_reparse_point(dp)
            else:
                _clear_readonly(dp)
                dp.rmdir()
    _clear_readonly(target)
    target.rmdir()


def list_registered_worktrees(repo_root: Path) -> list[dict[str, str]]:
    """解析 git worktree list --porcelain，返回登记的工作树列表。"""
    proc = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(f"读取 worktree 列表失败：{detail}")
    items: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            if current.get("worktree"):
                items.append(current)
            current = {}
            continue
        key, _, val = line.partition(" ")
        current[key] = val.strip()
    if current.get("worktree"):
        items.append(current)
    return items


def is_registered_worktree(repo_root: Path, target: Path) -> bool:
    for item in list_registered_worktrees(repo_root):
        if _same_path(Path(item["worktree"]), target):
            return True
    return False


def resolve_main_repo(start: Path) -> Path:
    """从主仓库或任意 linked worktree 反查主仓库根目录。"""
    proc = _run_git(start, ["rev-parse", "--git-common-dir"])
    if proc.returncode != 0:
        return start.resolve()
    common_dir = Path(proc.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (start / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    if common_dir.name == ".git":
        return common_dir.parent
    return start.resolve()


def _create_dir_link(link: Path, target: Path) -> None:
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise RuntimeError(f"创建 Junction 失败（{link} -> {target}）：{detail}")
    else:
        os.symlink(target, link, target_is_directory=True)


def ensure_shared_dir_link(link: Path, target: Path) -> str:
    if not target.is_dir():
        return f"跳过（主仓库缺少 {target.name}）"
    if os.path.lexists(link):
        if is_reparse_point(link):
            resolved_link = link.resolve()
            if _same_path(resolved_link, target):
                return "已链接"
            raise RuntimeError(f"已有联接指向其他位置：{link} -> {resolved_link}（预期 {target}）")
        raise RuntimeError(f"目标已存在真实目录/文件，拒绝覆盖：{link}")
    link.parent.mkdir(parents=True, exist_ok=True)
    _create_dir_link(link, target)
    return "已创建联接"


def ensure_copied_file(dst: Path, src: Path) -> str:
    if not src.is_file():
        return "跳过（主仓库未提供）"
    if os.path.lexists(dst):
        return "已存在"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return "已复制"


def ensure_hardlink_or_copy(dst: Path, src: Path) -> str:
    if not src.is_file():
        return "跳过（主仓库未提供）"
    if os.path.lexists(dst):
        if dst.is_file() and dst.stat().st_size == src.stat().st_size:
            return "已存在"
        raise RuntimeError(f"目标文件已存在且大小不同，拒绝覆盖：{dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
        return "已硬链接"
    except OSError:
        shutil.copy2(src, dst)
        return "已复制"


def _default_temp_root() -> Path:
    if DEFAULT_TEMP_ROOT.exists():
        return DEFAULT_TEMP_ROOT
    return Path(tempfile.gettempdir())


def init_worktree(main_repo: Path, worktree: Path) -> list[tuple[str, str]]:
    main_res = main_repo.resolve()
    wt_res = worktree.resolve()
    if _same_path(main_res, wt_res):
        raise ValueError("无需对主仓库执行 worktree init。")
    if not is_registered_worktree(main_res, wt_res):
        raise ValueError(f"目标不是主仓库已登记的 git worktree：{wt_res}")

    results: list[tuple[str, str]] = []
    for rel in SHARED_VENV_RELS:
        status = ensure_shared_dir_link(wt_res / rel, main_res / rel)
        results.append((rel, status))
    for rel in COPIED_FILE_RELS:
        status = ensure_copied_file(wt_res / rel, main_res / rel)
        results.append((rel, status))
    for rel in HARDLINK_OR_COPY_RELS:
        status = ensure_hardlink_or_copy(wt_res / rel, main_res / rel)
        results.append((rel, status))
    return results


def _worktree_is_dirty(wt_path: Path) -> bool:
    proc = _run_git(wt_path, ["status", "--porcelain"])
    if proc.returncode != 0:
        return True
    return bool(proc.stdout.strip())


def remove_worktree(main_repo: Path, raw_target: str, *, force: bool = False) -> None:
    main_res = main_repo.resolve()
    target = Path(raw_target).resolve()
    if _same_path(main_res, target):
        raise ValueError("严禁删除主仓库目录本身。")

    registered = is_registered_worktree(main_res, target)
    temp_root = _default_temp_root().resolve()
    try:
        target.relative_to(temp_root)
        under_temp = not _same_path(target, temp_root)
    except ValueError:
        under_temp = False

    if not registered and not under_temp:
        raise ValueError(f"目标既不是已登记的 git worktree，也不在临时目录 {temp_root} 下：{target}")

    if registered and target.exists() and not force and _worktree_is_dirty(target):
        raise RuntimeError(f"worktree 存在未提交或未跟踪改动，已拒绝移除（如确认丢弃请加 --force）：{target}")

    if target.exists():
        # 先摘除所有联接，防止 git worktree remove 或后续清理触碰主仓库 .venv。
        detached = detach_reparse_points(target)
        for link in detached:
            print(f"[worktree] 已安全摘除联接：{link}")

    if registered:
        cmd = ["worktree", "remove"]
        if force:
            cmd.append("--force")
        cmd.append(str(target))
        proc = _run_git(main_res, cmd, timeout=120)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            raise RuntimeError(f"git worktree remove 失败：{detail}")

    if os.path.lexists(target):
        remove_tree_safely(target)

    _run_git(main_res, ["worktree", "prune"])


def print_status(main_repo: Path) -> int:
    worktrees = list_registered_worktrees(main_repo)
    for item in worktrees:
        wt_path = Path(item["worktree"])
        branch = item.get("branch", "").removeprefix("refs/heads/") or "(detached)"
        head = item.get("HEAD", "")[:7]
        exists = wt_path.exists()
        dirty = "dirty" if (exists and _worktree_is_dirty(wt_path)) else ("clean" if exists else "missing")
        venv_state = "ok"
        if exists:
            venv_path = wt_path / ".venv"
            if is_reparse_point(venv_path):
                venv_state = "junction"
            elif venv_path.is_dir():
                venv_state = "dir"
            else:
                venv_state = "missing"
        else:
            venv_state = "missing"
        aar_state = "ok" if (exists and (wt_path / "AionApp/app/libs/sherpa-onnx-1.13.8.aar").is_file()) else "missing"
        print(f"{wt_path} | {head} [{branch}] | {dirty} | .venv={venv_state} | aar={aar_state}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Riverfold 独立 git worktree 统一管理脚本")
    parser.add_argument("--main-repo", default="", help="主仓库根目录（默认自动反查）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="只读列出所有 worktree 与关键依赖状态")

    p_create = sub.add_parser("create", help="创建新分支 worktree 并自动初始化环境")
    p_create.add_argument("path", help="新 worktree 目标路径")
    p_create.add_argument("--branch", required=True, help="新分支名")
    p_create.add_argument("--base-ref", default="origin/main", help="基线提交（默认 origin/main）")

    p_init = sub.add_parser("init", help="为已有 worktree 初始化共享依赖联接与本地文件")
    p_init.add_argument("path", help="已登记的 worktree 路径")

    p_rm = sub.add_parser("remove", help="安全移除指定 worktree（先摘联接，绝不误删主仓库 .venv）")
    p_rm.add_argument("path", help="待移除的 worktree 路径")
    p_rm.add_argument("--force", action="store_true", help="允许移除存在未提交改动的 worktree")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    start = Path(args.main_repo).resolve() if args.main_repo else Path(__file__).resolve().parents[1]
    main_repo = Path(args.main_repo).resolve() if args.main_repo else resolve_main_repo(start)

    try:
        if args.command == "status":
            return print_status(main_repo)
        if args.command == "create":
            wt_path = Path(args.path).resolve()
            proc = _run_git(main_repo, ["worktree", "add", "-b", args.branch, str(wt_path), args.base_ref], timeout=120)
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip()
                raise RuntimeError(f"创建 worktree 失败：{detail}")
            print(f"[worktree] 已创建：{wt_path}（分支 {args.branch}，基线 {args.base_ref}）")
            for rel, status in init_worktree(main_repo, wt_path):
                print(f"  - {rel}: {status}")
            return 0
        if args.command == "init":
            wt_path = Path(args.path).resolve()
            for rel, status in init_worktree(main_repo, wt_path):
                print(f"  - {rel}: {status}")
            return 0
        if args.command == "remove":
            remove_worktree(main_repo, args.path, force=bool(args.force))
            print(f"[worktree] 已安全移除：{Path(args.path).resolve()}")
            return 0
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
