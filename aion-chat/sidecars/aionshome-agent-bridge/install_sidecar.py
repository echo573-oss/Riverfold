#!/usr/bin/env python3
"""安装或撤销小家通用 Agent 委托桌面端 Antigravity Sidecar。"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys


SCRIPT_DIR = Path(__file__).resolve().parent
AION_CHAT_DIR = SCRIPT_DIR.parents[1]
REPO_ROOT = SCRIPT_DIR.parents[2]
SIDECAR_NAME = "aionshome-agent-bridge"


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

    return {
        "display_name": "小家自主委托桥接（Antigravity）",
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
    parser.add_argument("--endpoint", default="http://127.0.0.1:8080", help="AionsHome base URL")
    parser.add_argument("--artifacts-dir", default="", help="Custom artifacts directory")
    parser.add_argument("--dry-run", action="store_true", help="Print sidecar.json without writing")
    parser.add_argument("--revoke", action="store_true", help="Remove installed sidecar configuration")
    args = parser.parse_args(argv)

    target_dir = Path.home() / ".gemini" / "config" / "sidecars" / SIDECAR_NAME
    if args.revoke:
        if target_dir.exists():
            shutil.rmtree(target_dir)
            print(f"已撤销并移除 Sidecar 目录：{target_dir}")
        else:
            print(f"未找到已安装的 Sidecar：{target_dir}")
        return 0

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
