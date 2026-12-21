"""回退与恢复前的兼容核对：目标代码版本能否安全打开这份库或备份。

旧代码不认识库里的最低读者标记，靠它自己检查不住；所以在选择回退版本或恢复备份之前，
先用本脚本对照“目标代码的结构版本”和“库要求的最低读者版本”。只读库的元数据，不读聊天内容。

用法（仓库根目录）::

    .venv\\Scripts\\python.exe scripts\\rollback_guard.py --target <提交号> --db <chat.db 路径>
    .venv\\Scripts\\python.exe scripts\\rollback_guard.py --target <提交号> --bundle <备份包.zip>

退出码：0 可以回退或恢复；2 不兼容，必须阻止；1 参数或读取错误。
"""
from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_SCHEMA_RE = re.compile(r"^SCHEMA_VERSION\s*=\s*(\d+)\s*$", re.M)


def parse_schema_version(source: str) -> int:
    found = _SCHEMA_RE.search(source)
    if not found:
        raise ValueError("database.py 里找不到 SCHEMA_VERSION")
    return int(found.group(1))


def target_schema_version(revision: str, repo_root: Path = REPO_ROOT) -> int:
    source = subprocess.run(
        ["git", "--no-optional-locks", "show", f"{revision}:aion-chat/database.py"],
        cwd=repo_root, check=True, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    ).stdout
    return parse_schema_version(source)


def database_requirements(db_path: Path) -> tuple[int, int]:
    """返回 (库要求的最低读者结构版本, 库当前 user_version)。没有标记的旧库最低读者为 0。"""
    con = sqlite3.connect(f"file:{Path(db_path).resolve().as_posix()}?mode=ro", uri=True)
    try:
        try:
            row = con.execute("SELECT value FROM schema_meta WHERE key='min_reader_schema'").fetchone()
        except sqlite3.OperationalError as exc:
            if str(exc) != "no such table: schema_meta":
                raise
            row = None
        version = con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()
    return (int(row[0]) if row else 0), int(version)


def bundle_requirements(bundle: Path) -> tuple[int, int]:
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(bundle) as archive:
        copy = Path(tmp) / "chat.db"
        with archive.open("chat.db") as src, open(copy, "wb") as dst:
            shutil.copyfileobj(src, dst)
        return database_requirements(copy)


def decide(target: int, required: int, current: int) -> tuple[bool, str]:
    if target < required:
        return False, (f"不兼容：这份数据要求结构版本不低于 {required} 的代码读取，目标代码是 {target}。"
                       "改选不低于该版本的兼容版本，或在隔离副本上按回退与恢复说明演练后另行决定。")
    if current > target:
        return True, (f"可以：目标代码 {target} 不低于最低读者 {required}；库结构版本为 {current}，"
                      "目标代码会照常执行幂等迁移，新增的表与列对它不可见。")
    return True, f"可以：目标代码 {target} 不低于最低读者 {required}。"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="回退或恢复前核对代码与数据的兼容性")
    parser.add_argument("--target", required=True, help="准备回退到的 Git 提交号或分支")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--db", type=Path, help="将被打开的 chat.db（只读）")
    source.add_argument("--bundle", type=Path, help="准备恢复的备份包")
    args = parser.parse_args(argv)
    try:
        target = target_schema_version(args.target)
        required, current = (database_requirements(args.db) if args.db else bundle_requirements(args.bundle))
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print(f"无法核对：{type(exc).__name__}: {exc}")
        return 1
    ok, message = decide(target, required, current)
    print(message)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
