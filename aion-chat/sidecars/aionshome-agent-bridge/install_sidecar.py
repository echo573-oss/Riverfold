#!/usr/bin/env python3
"""安装或撤销小家通用 Agent 委托桌面端 Antigravity Sidecar。"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys


SCRIPT_DIR = Path(__file__).resolve().parent
AION_CHAT_DIR = SCRIPT_DIR.parents[1]
REPO_ROOT = SCRIPT_DIR.parents[2]
SIDECAR_NAME = "aionshome-agent-bridge"
PROD_ENDPOINT = "http://127.0.0.1:8080"
SIDECAR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def validate_sidecar_name(name: str) -> str:
    clean = (name or "").strip()
    if not SIDECAR_NAME_RE.fullmatch(clean):
        raise ValueError(f"非法 Sidecar 名称：{name!r}（仅允许字母、数字、-、_，且需以字母或数字开头）")
    return clean


def is_linked_worktree(repo_root: Path = REPO_ROOT) -> bool:
    return (repo_root / ".git").is_file()


def detect_non_prod_reasons(
    *,
    endpoint: str,
    artifacts_dir: str,
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    reasons: list[str] = []
    norm_endpoint = (endpoint or "").strip().rstrip("/")
    if norm_endpoint != PROD_ENDPOINT:
        reasons.append(f"非正式端口({norm_endpoint or 'empty'})")
    if (artifacts_dir or "").strip():
        reasons.append("自定义 --artifacts-dir")
    if is_linked_worktree(repo_root):
        reasons.append("当前位于独立 worktree")
    return reasons


def resolve_python_exe() -> Path:
    venv_py = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return venv_py.resolve()
    return Path(sys.executable).resolve()


def build_sidecar_config(
    *,
    python_exe: Path,
    daemon_path: Path,
    artifacts_dir: Path,
    report_script: Path,
    endpoint: str,
    tier: str = "safe_creative",
    sidecar_name: str = SIDECAR_NAME,
) -> dict:
    artifacts_posix = artifacts_dir.resolve().as_posix()
    grants = [
        f"read_file({artifacts_posix})",
        f"write_file({artifacts_posix})",
        f"command({python_exe} -u {report_script})",
    ]
    if tier in ("desktop_surprise", "open_workspace"):
        # 允许可逆桌面动作或开放自主工作（具体硬保护由小家策略层和红线共同守护）
        grants.append("command(powershell)")
    if tier == "open_workspace":
        grants.extend(["read_file(*)", "write_file(*)"])

    display_name = (
        "小家自主委托桥接（Antigravity）"
        if sidecar_name == SIDECAR_NAME
        else f"小家自主委托桥接（Antigravity · {sidecar_name}）"
    )
    return {
        "display_name": display_name,
        "description": (
            f"常驻零消耗监听小家（AionsHome）自主委托队列（当前档位：{tier}），"
            "唤醒桌面端 Antigravity 执行创作、研究、多媒体或预授权桌面任务，并支持任务中止与成果回传。"
        ),
        "command": str(python_exe),
        "args": [
            "-u",
            str(daemon_path),
            "--endpoint",
            endpoint,
            "--artifacts-root",
            str(artifacts_dir.resolve()),
        ],
        "restart_policy": "always",
        "agent_permissions": {
            "workspace_uris": [artifacts_dir.resolve().as_uri()],
            "access_grants": grants,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or revoke AionsHome Antigravity Sidecar bridge")
    parser.add_argument(
        "--tier",
        choices=("safe_creative", "desktop_surprise", "open_workspace"),
        default="safe_creative",
        help="Permission tier written into sidecar.json",
    )
    parser.add_argument("--name", default=SIDECAR_NAME, help="Sidecar directory name under ~/.gemini/config/sidecars")
    parser.add_argument("--endpoint", default=PROD_ENDPOINT, help="AionsHome base URL")
    parser.add_argument("--artifacts-dir", default="", help="Custom artifacts directory")
    parser.add_argument("--dry-run", action="store_true", help="Print sidecar.json without writing")
    parser.add_argument("--revoke", action="store_true", help="Remove installed sidecar configuration")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow overwriting/revoking the production sidecar name with non-production parameters",
    )
    args = parser.parse_args(argv)

    try:
        sidecar_name = validate_sidecar_name(args.name)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    target_dir = Path.home() / ".gemini" / "config" / "sidecars" / sidecar_name
    if args.revoke:
        if sidecar_name == SIDECAR_NAME and is_linked_worktree(REPO_ROOT) and not args.force:
            print(
                f"拒绝在独立 worktree 中撤销正式 Sidecar「{SIDECAR_NAME}」；"
                "如需清理隔离测试 Sidecar 请加 --name <测试名> --revoke，如确需撤销正式配置请加 --force。",
                file=sys.stderr,
            )
            return 2
        if target_dir.exists():
            shutil.rmtree(target_dir)
            print(f"已撤销并移除 Sidecar 目录：{target_dir}")
        else:
            print(f"未找到已安装的 Sidecar：{target_dir}")
        return 0

    if not args.dry_run and sidecar_name == SIDECAR_NAME and not args.force:
        reasons = detect_non_prod_reasons(
            endpoint=args.endpoint,
            artifacts_dir=args.artifacts_dir,
            repo_root=REPO_ROOT,
        )
        if reasons:
            print(
                f"拒绝覆盖正式 Sidecar「{SIDECAR_NAME}」（检测到非正式参数：{'、'.join(reasons)}）。\n"
                "隔离联调请使用独立名称，例如：--name aionshome-agent-bridge-dev（用完 --name aionshome-agent-bridge-dev --revoke 清理）；"
                "如确需覆写正式配置请显式加 --force。",
                file=sys.stderr,
            )
            return 2

    artifacts_dir = (
        Path(args.artifacts_dir).expanduser().resolve()
        if args.artifacts_dir
        else (AION_CHAT_DIR / "data" / "agent_delegation" / "artifacts").resolve()
    )
    daemon_target = target_dir / "bridge_daemon.py"
    report_script = (AION_CHAT_DIR / "scripts" / "agent_delegation_report.py").resolve()
    cfg = build_sidecar_config(
        python_exe=resolve_python_exe(),
        daemon_path=daemon_target,
        artifacts_dir=artifacts_dir,
        report_script=report_script,
        endpoint=args.endpoint,
        tier=args.tier,
        sidecar_name=sidecar_name,
    )

    if args.dry_run:
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0

    artifacts_dir.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SCRIPT_DIR / "bridge_daemon.py", daemon_target)
    (target_dir / "sidecar.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已安装 Sidecar 到：{target_dir}")
    print("请在桌面端 Antigravity 的「自动化」打开该 Sidecar，并核对工作区与授权。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
