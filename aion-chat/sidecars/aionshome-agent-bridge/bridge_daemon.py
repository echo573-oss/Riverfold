#!/usr/bin/env python3
"""常驻零 Token 桥接 Sidecar：连接小家（AionsHome）与桌面端 Antigravity。

特性：
- 轮询本机回环接口 /api/agent-delegation/bridge/poll（不消耗模型 Token）
- 自动附带与 endpoint 一致的 Origin 头，通过小家本机回环强校验
- 支持派发新任务（create）、返工（revise）、安全展示（open_display）与真实中止运行中任务（cancel）
- 通过配置/启动参数获取作品目录路径，不写死绝对路径
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.error
from urllib.parse import unquote, urlsplit
import urllib.request
from urllib.request import url2pathname
import webbrowser


BASE_DIR = Path(__file__).resolve().parent
BRIDGE_LOG = BASE_DIR / "bridge.log"
DEFAULT_ENDPOINT = os.environ.get("AIONSHOME_ENDPOINT", "").strip() or "http://127.0.0.1:8080"
DEFAULT_EXECUTOR_ID = os.environ.get("AIONSHOME_EXECUTOR_ID", "").strip() or "antigravity_desktop"
ALLOWED_OPEN_SUFFIXES = {
    ".html", ".htm", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg",
    ".pdf", ".mp4", ".webm", ".mp3", ".wav", ".m4a", ".ogg", ".txt",
}

POLL_INTERVAL_SECONDS = 2.0
OFFLINE_BACKOFF_SECONDS = 5.0
MAX_LOG_BYTES = 200 * 1024
KEEP_LOG_LINES = 500
UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)


def _origin_for_endpoint(endpoint: str) -> str:
    parsed = urlsplit((endpoint or "").strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return DEFAULT_ENDPOINT


def _file_uri_to_path(uri: str) -> Path | None:
    parsed = urlsplit((uri or "").strip())
    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return None
    local_str = url2pathname(unquote(parsed.path or ""))
    return Path(local_str).resolve() if local_str else None


def resolve_artifacts_root(
    explicit: str | Path | None = None,
    *,
    base_dir: Path | None = None,
) -> Path:
    """从参数、环境变量、sidecar.json 或仓库默认布局解析作品根目录。"""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()

    env_val = os.environ.get("AIONSHOME_DELEGATION_ARTIFACTS_ROOT", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()

    effective_base = (base_dir or BASE_DIR).resolve()
    sidecar_cfg = effective_base / "sidecar.json"
    if sidecar_cfg.is_file():
        try:
            data = json.loads(sidecar_cfg.read_text(encoding="utf-8"))
            uris = (data.get("agent_permissions") or {}).get("workspace_uris") or []
            if isinstance(uris, list) and uris:
                uri_path = _file_uri_to_path(str(uris[0]))
                if uri_path is not None:
                    return uri_path
        except (OSError, ValueError, TypeError):
            pass

    if len(effective_base.parents) >= 3 and (effective_base.parents[2] / "aion-chat").is_dir():
        return (effective_base.parents[2] / "aion-chat" / "data" / "agent_delegation" / "artifacts").resolve()

    return (effective_base / "artifacts").resolve()


ARTIFACTS_ROOT: Path = resolve_artifacts_root()
# 记录运行中任务对应的外部会话 ID，便于真正执行取消中止
_ACTIVE_SESSIONS: dict[str, str] = {}


def append_log(message: str) -> None:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{now_str}] {message}\n"
    try:
        if BRIDGE_LOG.exists() and BRIDGE_LOG.stat().st_size > MAX_LOG_BYTES:
            existing = BRIDGE_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
            trimmed = existing[-(KEEP_LOG_LINES - 1) :]
            BRIDGE_LOG.write_text("\n".join(trimmed) + "\n" + line, encoding="utf-8")
            return
        with BRIDGE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def resolve_agentapi_cmd() -> list[str]:
    which_path = shutil.which("agentapi")
    if which_path:
        candidate = Path(which_path)
    else:
        default_name = "agentapi.bat" if os.name == "nt" else "agentapi"
        candidate = Path.home() / ".gemini" / "antigravity" / "bin" / default_name

    if candidate.suffix.lower() in (".bat", ".cmd") and candidate.exists():
        text = candidate.read_text(encoding="utf-8", errors="replace")
        match = re.search(r'"([^"]*language_server\.exe)"', text, flags=re.IGNORECASE)
        if match:
            ls_exe = Path(match.group(1))
            if ls_exe.exists():
                return [str(ls_exe), "agentapi"]
    return [str(candidate)]


def parse_conversation_id(stdout: str) -> str:
    raw = (stdout or "").strip()
    if not raw:
        return ""
    for line in [raw] + raw.splitlines():
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            for key in ("conversationId", "conversation_id", "id"):
                val = str(data.get(key) or "").strip()
                if val:
                    return val
    match = UUID_RE.search(raw)
    return match.group(0) if match else ""


def post_json(url: str, payload: dict, *, endpoint: str = DEFAULT_ENDPOINT, timeout: float = 10.0) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Origin": _origin_for_endpoint(endpoint),
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else {}


def _run_agentapi(cmd: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def is_safe_open_target(target: str, *, artifacts_root: Path | None = None) -> bool:
    clean = (target or "").strip()
    if not clean:
        return False
    parsed = urlsplit(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https"):
        return bool(parsed.netloc)
    if scheme != "file":
        return False
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return False
    local_str = url2pathname(unquote(parsed.path or ""))
    if not local_str:
        return False
    root = (artifacts_root or ARTIFACTS_ROOT).resolve()
    try:
        resolved = Path(local_str).resolve()
        return (
            resolved.is_file()
            and resolved.is_relative_to(root)
            and resolved.suffix.lower() in ALLOWED_OPEN_SUFFIXES
        )
    except OSError:
        return False


def abort_running_task(
    task_id: str,
    *,
    session_id: str = "",
    reason: str = "",
    endpoint: str = DEFAULT_ENDPOINT,
    executor_id: str = DEFAULT_EXECUTOR_ID,
) -> tuple[bool, str]:
    """尝试中止对应会话，区分中止成功与仅送达请求。"""
    conv_id = (session_id or _ACTIVE_SESSIONS.get(task_id) or "").strip()
    agentapi = resolve_agentapi_cmd()
    ok = False
    detail = ""

    if conv_id:
        # 先尝试标准取消子命令；若当前版本不支持则发送紧急停止指令中止会话执行
        stop_attempts = [
            agentapi + ["cancel-conversation", conv_id],
            agentapi + ["stop-conversation", conv_id],
            agentapi + [
                "send-message",
                "--as-user",
                conv_id,
                f"【紧急中止指令】任务 {task_id} 已被取消（原因：{reason or '用户取消'}）。"
                "请立即停止一切后续工具调用、文件修改和桌面操作，不要继续执行，也不要回传成果。",
            ],
        ]
        for cmd in stop_attempts:
            try:
                proc = _run_agentapi(cmd, timeout=15)
                if proc.returncode == 0:
                    ok = "send-message" not in cmd
                    detail = "执行器已确认中止" if ok else "已送达中止请求，未确认停止"
                    break
                detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            except Exception as exc:
                detail = str(exc)
    else:
        detail = "未知执行器会话，未确认停止"

    _ACTIVE_SESSIONS.pop(task_id, None)
    ack_url = f"{endpoint.rstrip('/')}/api/agent-delegation/bridge/cancelled"
    try:
        post_json(
            ack_url,
            {
                "task_id": task_id,
                "executor_id": executor_id,
                "ok": ok,
                "detail": detail[:500],
            },
            endpoint=endpoint,
        )
    except Exception as exc:
        append_log(f"CANCEL_ACK_FAILED task={task_id} err={exc}")

    append_log(f"CANCEL_EXECUTED task={task_id} ok={ok} conv={conv_id or '-'} detail={detail}")
    return ok, detail


def dispatch_job(
    job: dict,
    *,
    endpoint: str = DEFAULT_ENDPOINT,
    executor_id: str = DEFAULT_EXECUTOR_ID,
    artifacts_root: Path | None = None,
) -> tuple[bool, str, str]:
    task_id = str(job.get("task_id") or "").strip()
    action = str(job.get("action") or "create").strip()
    title = str(job.get("title") or "小家委托").strip()

    if action == "cancel":
        session_id = str(job.get("external_session_id") or job.get("agy_conversation_id") or "").strip()
        ok, detail = abort_running_task(
            task_id,
            session_id=session_id,
            reason=str(job.get("reason") or ""),
            endpoint=endpoint,
            executor_id=executor_id,
        )
        return ok, session_id, "" if ok else detail

    if action == "open_display":
        target = str(job.get("target") or "").strip()
        if not is_safe_open_target(target, artifacts_root=artifacts_root):
            append_log(f"OPEN_DISPLAY_REJECTED task={task_id} target={target}")
            return False, "", "unsafe open target"
        try:
            # autoraise=False 尽量不抢占用户当前窗口焦点
            opened = bool(webbrowser.open(target, new=2, autoraise=False))
            append_log(f"OPEN_DISPLAY_OK task={task_id} opened={opened} target={target}")
            return True, "", ""
        except Exception as exc:
            append_log(f"OPEN_DISPLAY_FAILED task={task_id} err={exc}")
            return False, "", str(exc)

    conv_id = str(job.get("external_session_id") or job.get("agy_conversation_id") or "").strip()
    prompt = str(job.get("prompt") or "").replace("{bridge_endpoint}", endpoint.rstrip("/"))

    agentapi = resolve_agentapi_cmd()
    ok = False
    error = ""
    returned_conv_id = conv_id

    try:
        if action == "revise" and conv_id:
            cmd = agentapi + ["send-message", "--as-user", conv_id, prompt]
            proc = _run_agentapi(cmd)
            ok = proc.returncode == 0
            if not ok:
                error = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        else:
            cmd = agentapi + [
                "new-conversation",
                f"--title=小家委托：{title[:30]}",
                "--",
                prompt,
            ]
            proc = _run_agentapi(cmd)
            if proc.returncode == 0:
                ok = True
                parsed = parse_conversation_id(proc.stdout)
                if parsed:
                    returned_conv_id = parsed
            else:
                error = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
    except Exception as exc:
        ok = False
        error = str(exc)

    if ok and returned_conv_id:
        _ACTIVE_SESSIONS[task_id] = returned_conv_id

    ack_url = f"{endpoint.rstrip('/')}/api/agent-delegation/bridge/dispatched"
    try:
        post_json(
            ack_url,
            {
                "task_id": task_id,
                "executor_id": executor_id,
                "ok": ok,
                "external_session_id": returned_conv_id,
                "error": error[:1000],
            },
            endpoint=endpoint,
        )
    except Exception as exc:
        append_log(f"ACK_FAILED task={task_id} err={exc}")

    if ok:
        append_log(f"DISPATCH_OK task={task_id} action={action} conv={returned_conv_id or '-'}")
    else:
        append_log(f"DISPATCH_FAILED task={task_id} action={action} err={error}")
    return ok, returned_conv_id, error


def poll_once(*, endpoint: str = DEFAULT_ENDPOINT, executor_id: str = DEFAULT_EXECUTOR_ID) -> bool:
    global ARTIFACTS_ROOT
    poll_url = f"{endpoint.rstrip('/')}/api/agent-delegation/bridge/poll"
    resp = post_json(poll_url, {"executor_id": executor_id}, endpoint=endpoint)
    if isinstance(resp, dict) and resp.get("artifacts_root"):
        try:
            ARTIFACTS_ROOT = Path(str(resp["artifacts_root"])).resolve()
        except OSError:
            pass
    job = resp.get("job") if isinstance(resp, dict) else None
    if isinstance(job, dict) and job.get("task_id"):
        dispatch_job(job, endpoint=endpoint, executor_id=executor_id, artifacts_root=ARTIFACTS_ROOT)
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    global ARTIFACTS_ROOT
    parser = argparse.ArgumentParser(description="AionsHome -> Desktop Antigravity delegation bridge daemon")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="AionsHome base URL")
    parser.add_argument("--executor-id", default=DEFAULT_EXECUTOR_ID, help="Registered executor ID")
    parser.add_argument("--artifacts-root", default="", help="Allowed artifacts directory for open_display")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    parser.add_argument("--check-agentapi", action="store_true", help="Print resolved agentapi command and exit")
    args = parser.parse_args(argv)

    if args.artifacts_root:
        ARTIFACTS_ROOT = resolve_artifacts_root(args.artifacts_root)

    if args.check_agentapi:
        cmd = resolve_agentapi_cmd()
        print(json.dumps({"cmd": cmd, "exists": Path(cmd[0]).exists()}, ensure_ascii=False))
        return 0 if Path(cmd[0]).exists() else 1

    if args.once:
        try:
            poll_once(endpoint=args.endpoint, executor_id=args.executor_id)
            return 0
        except Exception as exc:
            print(f"Poll failed: {exc}", file=sys.stderr)
            return 1

    append_log(f"BRIDGE_STARTED executor={args.executor_id}")
    last_offline_log = 0.0
    while True:
        try:
            had_job = poll_once(endpoint=args.endpoint, executor_id=args.executor_id)
            time.sleep(0.3 if had_job else POLL_INTERVAL_SECONDS)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            now = time.time()
            if now - last_offline_log >= 60.0:
                append_log(f"POLL_WAIT err={exc}")
                last_offline_log = now
            time.sleep(OFFLINE_BACKOFF_SECONDS)
        except Exception as exc:
            append_log(f"POLL_UNEXPECTED err={exc}")
            time.sleep(OFFLINE_BACKOFF_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
