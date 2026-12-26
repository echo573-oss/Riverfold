#!/usr/bin/env python3
"""将外部执行器的任务成果或失败原因回传给小家（AionsHome）。"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
from urllib.parse import urlsplit
import urllib.request


DEFAULT_ENDPOINT = "http://127.0.0.1:8080"


def _origin_for_endpoint(endpoint: str) -> str:
    parsed = urlsplit(endpoint.strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return DEFAULT_ENDPOINT


def submit_report(
    *,
    task_id: str,
    status: str,
    summary: str,
    image: str = "",
    artifact_dir: str = "",
    url: str = "",
    files: list[str] | None = None,
    endpoint: str = DEFAULT_ENDPOINT,
    timeout: float = 15.0,
    round_num: int = 1,
    claim_generation: int | None = None,
    quota_reset_at: float | None = None,
    claim: bool = False,
    resume_in_window: bool = False,
) -> dict:
    base = endpoint.rstrip("/")
    target = f"{base}/api/agent-delegation/tasks/{task_id}/report"
    payload = {
        "status": status,
        "round_num": round_num,
        "quota_reset_at": quota_reset_at,
        "summary": summary,
        "image_path": image,
        "artifact_dir": artifact_dir,
        "url": url,
        "files": list(files or []),
    }
    if resume_in_window:
        target = f"{base}/api/agent-delegation/tasks/{task_id}/resume-in-window"
        payload = {"round_num": round_num}
    elif claim or claim_generation is not None:
        target = f"{base}/api/agent-delegation/tasks/{task_id}/claim-generation"
        payload = {"round_num": round_num, "quote": claim_generation}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        target,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Origin": _origin_for_endpoint(base),
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else {"ok": True}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send external Agent delegation report back to AionsHome."
    )
    parser.add_argument("--round", type=int, default=1, dest="round_num")
    parser.add_argument("--task-id", required=True, help="Delegation task ID (e.g. dlg_...)")
    parser.add_argument(
        "--status",
        choices=("done", "failed", "needs_login", "needs_window", "quota_exhausted"),
        default="done",
        help="Execution result status",
    )
    parser.add_argument("--summary", help="Concise result summary")
    parser.add_argument("--quota-reset-at", type=float, help="Confirmed next quota reset, Unix seconds")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--claim-generation", type=int, nargs="?", default=argparse.SUPPRESS,
                        help="申请一次生成；视频必填页面报价，音乐可不带报价")
    action.add_argument("--resume-in-window", action="store_true", help="在打开的原会话中继续，返回新轮次")

    parser.add_argument("--image", default="", help="Optional absolute path to preview screenshot")
    parser.add_argument("--artifact-dir", default="", help="Optional output folder path")
    parser.add_argument("--url", default="", help="Optional related URL")
    parser.add_argument(
        "--file",
        dest="files",
        action="append",
        default=[],
        help="Optional generated file path (repeatable)",
    )
    parser.add_argument(
        "--endpoint",
        default=DEFAULT_ENDPOINT,
        help=f"AionsHome base URL (default: {DEFAULT_ENDPOINT})",
    )
    args = parser.parse_args(argv)
    claim = hasattr(args, "claim_generation")
    if not claim and not args.resume_in_window and not args.summary:
        parser.error("--summary is required for reports")

    try:
        result = submit_report(
            task_id=args.task_id,
            status=args.status,
            summary=args.summary,
            image=args.image,
            artifact_dir=args.artifact_dir,
            url=args.url,
            files=args.files,
            endpoint=args.endpoint,
            round_num=args.round_num,
            claim_generation=getattr(args, "claim_generation", None),
            claim=claim,
            resume_in_window=args.resume_in_window,
            quota_reset_at=args.quota_reset_at,
        )
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        print(f"HTTP {exc.code}: {detail}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"Report failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
