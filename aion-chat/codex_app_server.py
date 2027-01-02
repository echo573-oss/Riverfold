"""Request-scoped Codex App Server client over newline-delimited stdio JSON-RPC."""

from __future__ import annotations

from generation_control import terminate_process_tree
from system_logs import build_tool_execution, current_log_id, record_tool_execution, update_runtime_info

import asyncio
from collections import deque
import contextlib
import json
import logging
import subprocess
import time
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable


log = logging.getLogger(__name__)
_TEXT_BATCH_CHARS = 24
_TEXT_BATCH_SECONDS = 0.05
_DEFAULT_THREAD_IDLE_TTL_SECONDS = 1800.0
_MISMATCH_DRAIN_WAIT_SECONDS = 2.0
_CLOSE_PIPE_TIMEOUT_SECONDS = 1.0
_CLOSE_PROCESS_WAIT_SECONDS = 1.5
# 陪伴聊天只允许纯对话/思考/上下文压缩事件；其余原生工具（命令、改文件、MCP、读图等）一律越界拦截。
_ALLOWED_COMPANION_ITEM_TYPES = frozenset({
    "agentMessage", "reasoning", "userMessage", "contextCompaction", "hookPrompt",
})
# 仅放行非工具类的底层认证协议请求；其余服务端主动请求（含全部审批/工具调用）执行前即拒绝并中止。
_NON_TOOL_SERVER_REQUESTS = frozenset({
    "account/chatgptAuthTokens/refresh", "attestation/generate",
})


class CodexAppServerError(RuntimeError):
    """A bounded, user-safe App Server transport or turn failure."""

    def __init__(
        self,
        message: str = "",
        *,
        recoverable_disconnect: bool = False,
        error_code: str | int | None = None,
        error_type: object = None,
        error_codes: tuple[str, ...] | list[str] = (),
        source: str = "",
    ):
        super().__init__(message)
        self.recoverable_disconnect = bool(recoverable_disconnect)
        self.error_code = error_code
        self.error_type = error_type
        self.error_codes = tuple(
            str(c) for c in (error_codes or ()) if c is not None and str(c).strip()
        )
        self.source = source


_EXPLICIT_REJECTION_CODES = {
    "400", "401", "402", "403", "429",
    "usagelimitexceeded", "usage_limit_exceeded",
    "ratelimitexceeded", "rate_limit_exceeded",
    "quota_exceeded", "resource_exhausted",
    "unauthorized", "unauthenticated", "forbidden", "permission_denied",
    "policy_violation", "safety", "content_filter",
    "invalid_request", "invalidrequest",
    "contextwindowexceeded", "context_window_exceeded",
}

_EXPLICIT_REJECTION_MARKERS = (
    "quota", "rate limit", "rate_limit", "usage limit", "too many requests",
    "resource_exhausted", "429", "401", "403",
    "unauthorized", "unauthenticated", "forbidden", "permission denied",
    "policy", "safety", "content filter", "content_filter",
    "refused", "rejected", "blocked", "billing", "insufficient", "credit",
    "invalid_request", "invalid request", "context window",
    "额度", "配额", "限流",
)

_RECOVERABLE_THREAD_CODES = {
    "thread_not_found", "unknown_thread", "no_such_thread",
    "thread_closed", "thread_expired", "session_expired",
}

_RECOVERABLE_THREAD_ERROR_MARKERS = (
    "thread not found",
    "unknown thread",
    "no such thread",
    "thread closed",
    "thread expired",
    "session expired",
)

_CODEX_CODE_KEYS = {
    "code", "error_code", "errorcode",
    "status", "status_code", "statuscode",
    "http_status", "httpstatus", "http_status_code", "httpstatuscode",
    "type", "error_type", "errortype", "reason", "codexerrorinfo",
}
_CODEX_CONTAINER_KEYS = {
    "error", "data", "detail", "details", "cause",
    "inner", "meta", "metadata", "info", "response",
    "codexerrorinfo", "codex_error_info",
}


def _collect_error_tokens(value: object) -> list[str]:
    tokens: list[str] = []
    if value is None or isinstance(value, bool):
        return tokens
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).strip().lower() == "message":
                continue
            tokens.extend(_collect_error_tokens(k))
            tokens.extend(_collect_error_tokens(v))
        return tokens
    if isinstance(value, (list, tuple)):
        for item in value:
            tokens.extend(_collect_error_tokens(item))
        return tokens
    norm = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if norm:
        tokens.append(norm)
    return tokens


def _collect_codex_error_codes(*payloads: object, max_depth: int = 6) -> tuple[str, ...]:
    """递归收集外层及所有嵌套层错误码，确保内层拒绝码不被外层通用码覆盖。"""
    collected: list[str] = []
    seen: set[str] = set()

    def _add_token(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            collected.append(tok)

    def _walk(obj: object, depth: int) -> None:
        if depth > max_depth or obj is None:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                nk = str(k).strip().lower().replace("-", "_").replace(" ", "_")
                if nk == "message":
                    continue
                if nk in _CODEX_CODE_KEYS:
                    if isinstance(v, (dict, list, tuple)):
                        for tok in _collect_error_tokens(v):
                            _add_token(tok)
                    elif not isinstance(v, bool):
                        _add_token(str(v).strip().lower().replace("-", "_").replace(" ", "_"))
                if (nk in _CODEX_CONTAINER_KEYS or nk in _CODEX_CODE_KEYS) and isinstance(v, (dict, list, tuple)):
                    _walk(v, depth + 1)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                if isinstance(item, (dict, list, tuple)):
                    _walk(item, depth + 1)

    for payload in payloads:
        _walk(payload, 0)
    return tuple(collected)


def _all_codex_error_tokens(error: CodexAppServerError) -> list[str]:
    return (
        _collect_error_tokens(error.error_code)
        + _collect_error_tokens(error.error_type)
        + _collect_error_tokens(error.error_codes)
    )


def _is_explicit_codex_rejection(error: CodexAppServerError) -> bool:
    tokens = _all_codex_error_tokens(error)
    if any(tok in _EXPLICIT_REJECTION_CODES for tok in tokens):
        return True
    lowered = str(error or "").lower()
    return any(marker in lowered for marker in _EXPLICIT_REJECTION_MARKERS)


def _is_recoverable_thread_error(error: Exception) -> bool:
    if isinstance(error, (EOFError, BrokenPipeError, OSError)):
        return True
    if not isinstance(error, CodexAppServerError):
        return False
    if error.recoverable_disconnect:
        return True
    if _is_explicit_codex_rejection(error):
        return False
    if error.source not in ("", "rpc:turn/start", "server_error"):
        return False
    tokens = _all_codex_error_tokens(error)
    if any(tok in _RECOVERABLE_THREAD_CODES for tok in tokens):
        return True
    lowered = str(error or "").lower()
    return any(marker in lowered for marker in _RECOVERABLE_THREAD_ERROR_MARKERS)


@dataclass(frozen=True)
class CodexAppServerEvent:
    kind: str
    text: str = ""
    usage: dict | None = None
    image: dict | None = None


def build_codex_app_server_command(
    node: str,
    script: str,
    overrides: list[str] | tuple[str, ...] = (),
) -> list[str]:
    command = [node, script]
    for override in overrides:
        command.extend(["-c", override])
    command.extend(["app-server", "--stdio"])
    return command


async def _write_json(stdin, message: dict) -> None:
    stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
    await stdin.drain()


async def _read_json_line(stdout) -> dict:
    while True:
        raw = await stdout.readline()
        if not raw:
            raise EOFError("Codex App Server closed its output stream")
        try:
            message = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict):
            return message


async def _request(
    process,
    request_id: int,
    method: str,
    params: dict,
    pending: list[dict],
) -> dict:
    await _write_json(
        process.stdin,
        {"method": method, "id": request_id, "params": params},
    )
    while True:
        message = await _read_json_line(process.stdout)
        if message.get("id") != request_id:
            pending.append(message)
            continue
        error = message.get("error")
        if error:
            if isinstance(error, dict):
                detail = error.get("message") or str(error)
                err_data = error.get("data") if isinstance(error.get("data"), dict) else {}
                err_code = error.get("code") if error.get("code") is not None else err_data.get("code")
                err_type = (
                    error.get("type")
                    or error.get("codexErrorInfo")
                    or err_data.get("type")
                    or err_data.get("codexErrorInfo")
                )
                err_codes = _collect_codex_error_codes(error)
            else:
                detail = str(error)
                err_code = None
                err_type = None
                err_codes = ()
            raise CodexAppServerError(
                f"{method} failed: {detail}",
                error_code=err_code,
                error_type=err_type,
                error_codes=err_codes,
                source=f"rpc:{method}",
            )
        result = message.get("result")
        return result if isinstance(result, dict) else {}


async def _capture_stderr(stderr, limit: int = 64 * 1024) -> str:
    collected = bytearray()
    while len(collected) < limit:
        chunk = await stderr.read(min(8192, limit - len(collected)))
        if not chunk:
            break
        collected.extend(chunk)
    return collected.decode("utf-8", errors="replace").strip()


async def _close_process(process, *, interrupt_turn: tuple[str, str] | None) -> None:
    force_terminate = False
    try:
        if interrupt_turn and process.returncode is None and getattr(process, "stdin", None) is not None:
            thread_id, turn_id = interrupt_turn
            try:
                await asyncio.wait_for(
                    _write_json(
                        process.stdin,
                        {
                            "method": "turn/interrupt",
                            "id": 99_999,
                            "params": {"threadId": thread_id, "turnId": turn_id},
                        },
                    ),
                    timeout=_CLOSE_PIPE_TIMEOUT_SECONDS,
                )
            except Exception:
                force_terminate = True

        if getattr(process, "stdin", None) is not None:
            with contextlib.suppress(Exception):
                process.stdin.close()
            wait_closed = getattr(process.stdin, "wait_closed", None)
            if wait_closed is not None:
                try:
                    await asyncio.wait_for(wait_closed(), timeout=_CLOSE_PIPE_TIMEOUT_SECONDS)
                except TimeoutError:
                    force_terminate = True
                except Exception:
                    pass

        if process.returncode is None:
            if not force_terminate:
                try:
                    await asyncio.wait_for(process.wait(), timeout=_CLOSE_PROCESS_WAIT_SECONDS)
                except TimeoutError:
                    force_terminate = True
            if force_terminate and process.returncode is None:
                try:
                    await asyncio.wait_for(
                        terminate_process_tree(process),
                        timeout=_CLOSE_PROCESS_WAIT_SECONDS,
                    )
                except (TimeoutError, Exception):
                    pass
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError, Exception):
                        process.kill()
                    with contextlib.suppress(TimeoutError, Exception):
                        await asyncio.wait_for(process.wait(), timeout=_CLOSE_PROCESS_WAIT_SECONDS)
        else:
            with contextlib.suppress(TimeoutError, Exception):
                await asyncio.wait_for(process.wait(), timeout=_CLOSE_PROCESS_WAIT_SECONDS)
    except BaseException:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError, Exception):
                process.kill()
        raise


def _final_agent_text(message: dict) -> str:
    if message.get("method") != "item/completed":
        return ""
    item = (message.get("params") or {}).get("item") or {}
    if item.get("type") != "agentMessage":
        return ""
    return str(item.get("text") or "")


async def _drain_stderr(stderr, tail: deque[str] | None = None, limit_lines: int = 40) -> None:
    while True:
        chunk = await stderr.readline()
        if not chunk:
            break
        if tail is not None:
            text = chunk.decode("utf-8", errors="replace").rstrip()
            if text:
                tail.append(text)
                while len(tail) > limit_lines:
                    tail.popleft()


async def _stream_turn_events(
    process,
    *,
    pending: list[dict],
    image_results: bool = False,
    forbid_native_tools: bool = True,
    allow_image_view: bool = False,
    turn_out: dict | None = None,
) -> AsyncIterator[CodexAppServerEvent]:
    assembled_text = ""
    text_buffer = ""
    last_text_flush = time.monotonic()
    final_text = ""
    reasoning_started = False
    # 启动参数里开着 view_image 的完整权限聊天（原两人）保留看图工具；隔离陪伴关掉 view_image 且不放行。
    allowed_items = (
        _ALLOWED_COMPANION_ITEM_TYPES
        | ({"imageGeneration"} if image_results else frozenset())
        | ({"imageView"} if allow_image_view else frozenset())
    )

    while True:
        message = pending.pop(0) if pending else await _read_json_line(process.stdout)
        method = str(message.get("method") or "")
        params = message.get("params") or {}

        if "id" in message and method:
            if getattr(process, "stdin", None) is not None:
                with contextlib.suppress(Exception):
                    await _write_json(process.stdin, {
                        "id": message["id"],
                        "error": {
                            "code": -32601,
                            "message": "Companion chat forbids native tools and approval requests",
                        },
                    })
            if forbid_native_tools and method not in _NON_TOOL_SERVER_REQUESTS:
                err_msg = f"Codex 陪伴模式不允许原生工具或权限请求，已停止：{method}"
                if current_log_id():
                    record_tool_execution(build_tool_execution(
                        call_id=str(message.get("id") or ""),
                        mechanism="cli_native",
                        tool_name=method,
                        raw_command=message,
                        parsed_action="blocked_server_request",
                        arguments=params,
                        status="error",
                        error=err_msg,
                    ))
                raise CodexAppServerError(
                    err_msg,
                    error_code="permission_denied",
                    source="native_tool_blocked",
                )
            continue

        if image_results and method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            if item.get("type") == "imageGeneration":
                kind = "image_started" if method == "item/started" else "image"
                yield CodexAppServerEvent(kind, image=item)
                continue

        if forbid_native_tools and method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            item_type = str(item.get("type") or "")
            if item_type and item_type not in allowed_items:
                tool_name = str(item.get("tool") or item.get("command") or item_type)
                err_msg = f"Codex 陪伴模式出现未授权原生工具调用，已停止：{tool_name}"
                if current_log_id():
                    record_tool_execution(build_tool_execution(
                        call_id=item.get("id") or None,
                        mechanism="cli_native",
                        tool_name=tool_name,
                        raw_command=item,
                        parsed_action=f"blocked_{method.split('/')[-1]}:{item_type}",
                        arguments=item.get("arguments") or item.get("input") or item.get("command"),
                        status="error",
                        error=err_msg,
                    ))
                raise CodexAppServerError(
                    err_msg,
                    error_code="permission_denied",
                    source="native_tool_blocked",
                )

        if method == "item/agentMessage/delta":
            delta = str(params.get("delta") or "")
            if delta:
                assembled_text += delta
                text_buffer += delta
                now = time.monotonic()
                if (
                    len(text_buffer) >= _TEXT_BATCH_CHARS
                    or now - last_text_flush >= _TEXT_BATCH_SECONDS
                ):
                    yield CodexAppServerEvent("text_delta", text=text_buffer)
                    text_buffer = ""
                    last_text_flush = now
                else:
                    # Keep the idle watchdog alive while tiny fragments are
                    # coalesced into fewer downstream UI/TTS updates.
                    yield CodexAppServerEvent("activity")
            continue

        if method == "item/reasoning/summaryPartAdded":
            if reasoning_started:
                yield CodexAppServerEvent("reasoning_delta", text="\n\n")
            yield CodexAppServerEvent("activity")
            continue

        if method == "item/reasoning/summaryTextDelta":
            delta = str(params.get("delta") or "")
            if delta:
                reasoning_started = True
                yield CodexAppServerEvent("reasoning_delta", text=delta)
            continue

        compacted = method == "thread/compacted" or (
            method == "item/completed" and (params.get("item") or {}).get("type") == "contextCompaction"
        )
        if turn_out is not None and (compacted or method == "thread/tokenUsage/updated"):
            if any(params.get(k) and turn_out.get(k) and params[k] != turn_out[k]
                   for k in ("threadId", "turnId")):
                continue
            if compacted:
                turn_out["compacted"] = True

        if method == "thread/tokenUsage/updated":
            token_usage = params.get("tokenUsage") or {}
            if turn_out is not None:
                # last 是最近一次请求，不是压缩后的驻留量；total 是累计量，不能补作占用。
                last = token_usage.get("last")
                tokens = last.get("inputTokens") if isinstance(last, dict) else None
                window = token_usage.get("modelContextWindow")
                turn_out["last_input"] = tokens if type(tokens) is int and tokens >= 0 else None
                turn_out["window"] = window if type(window) is int and window > 0 else None
            usage = token_usage.get("last") or token_usage.get("total") or token_usage
            if isinstance(usage, dict):
                yield CodexAppServerEvent("usage", usage=usage)
            yield CodexAppServerEvent("activity")
            continue

        completed_text = _final_agent_text(message)
        if completed_text:
            final_text = completed_text

        if method == "item/completed" and current_log_id():
            item = params.get("item") or {}
            item_type = str(item.get("type") or "")
            if item_type and item_type not in ("agentMessage", "reasoning", "userMessage", "imageGeneration"):
                item_status = "error" if (item.get("status") in ("failed", "error") or item.get("error")) else "success"
                err_obj = item.get("error")
                err_text = err_obj.get("message") if isinstance(err_obj, dict) else (str(err_obj) if err_obj else None)
                tool_name = item.get("tool") or item.get("command") or item_type
                record_tool_execution(build_tool_execution(
                    call_id=item.get("id") or None,
                    mechanism="cli_native",
                    tool_name=str(tool_name),
                    raw_command=item,
                    parsed_action=item_type,
                    arguments=item.get("arguments") or item.get("input") or item.get("command"),
                    result=item.get("output") or item.get("aggregatedOutput") or item.get("result") or item.get("status"),
                    status=item_status,
                    error=err_text,
                ))

        if method == "error":
            if params.get("willRetry") is True:
                yield CodexAppServerEvent("activity")
                continue
            error = params.get("error") or params
            if isinstance(error, dict):
                detail = error.get("message") or str(error)
                err_code = error.get("code")
                err_type = error.get("type") or error.get("codexErrorInfo")
                err_codes = _collect_codex_error_codes(params, error)
            else:
                detail = str(error)
                err_code = None
                err_type = None
                err_codes = _collect_codex_error_codes(params)
            raise CodexAppServerError(
                detail or "Codex App Server error",
                error_code=err_code,
                error_type=err_type,
                error_codes=err_codes,
                source="server_error",
            )

        if method == "turn/completed":
            turn = params.get("turn") or {}
            status = str(turn.get("status") or "")
            if status != "completed":
                error = turn.get("error") or {}
                if isinstance(error, dict):
                    detail = error.get("message") or str(error)
                    err_code = error.get("code")
                    err_type = error.get("type") or error.get("codexErrorInfo")
                    err_codes = _collect_codex_error_codes(turn, error)
                else:
                    detail = str(error)
                    err_code = None
                    err_type = None
                    err_codes = _collect_codex_error_codes(turn)
                raise CodexAppServerError(
                    detail or f"Codex turn {status or 'failed'}",
                    error_code=err_code,
                    error_type=err_type,
                    error_codes=err_codes,
                    source="turn_failed",
                )
            resolved_final = final_text or assembled_text
            if final_text.startswith(assembled_text):
                suffix = final_text[len(assembled_text):]
                if suffix:
                    assembled_text += suffix
                    text_buffer += suffix
            if text_buffer:
                yield CodexAppServerEvent("text_delta", text=text_buffer)
                text_buffer = ""
            if turn_out is not None:
                turn_out["completed"] = True
                turn_out["final_text"] = resolved_final
            yield CodexAppServerEvent("completed")
            break

        if method:
            yield CodexAppServerEvent("activity")


async def _initialize_process(process, pending: list[dict], next_id: int = 1) -> tuple[dict, int]:
    init_result = await _request(
        process,
        next_id,
        "initialize",
        {
            "clientInfo": {
                "name": "aionshome_chat",
                "title": "AionsHome Chat",
                "version": "1.0.0",
            }
        },
        pending,
    )
    await _write_json(process.stdin, {"method": "initialized", "params": {}})
    return init_result, next_id + 1


async def _start_ephemeral_thread(
    process,
    pending: list[dict],
    request_id: int,
    *,
    model: str,
    cwd: str,
    developer_instructions: str | None = None,
) -> dict:
    thread_params = {
        "model": model,
        "cwd": cwd,
        "approvalPolicy": "never",
        "sandbox": "read-only",
        "ephemeral": True,
    }
    if developer_instructions:
        thread_params["developerInstructions"] = developer_instructions
    return await _request(
        process,
        request_id,
        "thread/start",
        thread_params,
        pending,
    )


def _record_thread_runtime(
    init_result: dict | None,
    thread_result: dict | None,
    thread_id: str,
    runtime_meta: dict | None = None,
    **extra,
) -> None:
    if isinstance(runtime_meta, dict) and isinstance(thread_result, dict):
        if thread_result.get("model"):
            runtime_meta["response_model"] = str(thread_result["model"])
        if thread_result.get("modelProvider"):
            runtime_meta["response_provider"] = str(thread_result["modelProvider"])
    if not current_log_id():
        return
    env_info = {
        "user_agent": init_result.get("userAgent") if isinstance(init_result, dict) else None,
        "thread_id": thread_id,
        "model_provider": thread_result.get("modelProvider") if isinstance(thread_result, dict) else None,
    }
    env_info.update({k: v for k, v in extra.items() if v is not None})
    update_runtime_info({
        "response_model": thread_result.get("model") if isinstance(thread_result, dict) else None,
        "environment": {k: v for k, v in env_info.items() if v not in (None, "")},
    })


class _CodexSessionWorker:
    """Persistent App Server subprocess + single active ephemeral thread."""

    def __init__(self, command: tuple[str, ...], cwd: str, env: dict):
        self.command = command
        self.cwd = cwd
        self.env = dict(env)
        self.process = None
        self.stderr_task: asyncio.Task | None = None
        self.stderr_tail: deque[str] = deque()
        self.init_result: dict = {}
        self.initialized: bool = False
        self.thread_result: dict = {}
        self.thread_id: str = ""
        self.thread_meta: dict | None = None
        self.last_used_at: float = time.monotonic()
        self.next_request_id: int = 1
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self._active_turns: int = 0
        self._idle_event: asyncio.Event | None = None
        self._idle_event_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _get_idle_event(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._idle_event is None or self._idle_event_loop is not loop:
            self._idle_event = asyncio.Event()
            if not self.is_busy():
                self._idle_event.set()
            self._idle_event_loop = loop
        return self._idle_event

    def _begin_turn(self) -> None:
        self._active_turns += 1
        if self._idle_event is not None:
            self._idle_event.clear()

    def _end_turn(self) -> None:
        self._active_turns = max(0, self._active_turns - 1)
        if self._idle_event is not None and not self.is_busy():
            self._idle_event.set()

    async def wait_idle(self, timeout: float | None = None) -> bool:
        if not self.is_busy():
            return True
        try:
            await asyncio.wait_for(self._get_idle_event().wait(), timeout=timeout)
        except TimeoutError:
            return not self.is_busy()
        return not self.is_busy()

    def is_busy(self) -> bool:
        return self._active_turns > 0 or (self._lock is not None and self._lock.locked())

    def matches_runtime(self, command: tuple[str, ...], cwd: str) -> bool:
        return self.command == command and self.cwd == cwd

    def is_alive(self) -> bool:
        return self.process is not None and getattr(self.process, "returncode", 0) is None

    def is_ready(self) -> bool:
        return self.is_alive() and self.initialized

    async def close(self, *, interrupt_turn: tuple[str, str] | None = None) -> None:
        process = self.process
        stderr_task = self.stderr_task
        self.process = None
        self.stderr_task = None
        self.initialized = False
        self.thread_id = ""
        self.thread_meta = None
        self.init_result = {}
        self.thread_result = {}
        self.next_request_id = 1
        try:
            if process is not None:
                await _close_process(process, interrupt_turn=interrupt_turn)
        finally:
            if stderr_task is not None:
                if not stderr_task.done():
                    stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                    await asyncio.wait_for(stderr_task, timeout=_CLOSE_PIPE_TIMEOUT_SECONDS)

    async def stream_turn(
        self,
        *,
        env: dict,
        model: str,
        prompt: str,
        image_paths: list[str] | tuple[str, ...],
        audio_paths: list[str] | tuple[str, ...] = (),
        reasoning_summary: str,
        effort: str | None = None,
        developer_instructions: str | None = None,
        image_results: bool = False,
        forbid_native_tools: bool = True,
        allow_image_view: bool = False,
        spawn: Callable[..., Awaitable[object]] | None = None,
        resolve_turn: Callable[[dict | None], tuple[str, list[str], bool, dict]] | None = None,
        on_turn_resolved: Callable[[str, list[str], bool, dict], Awaitable[None] | None] | None = None,
        idle_ttl_seconds: float = _DEFAULT_THREAD_IDLE_TTL_SECONDS,
    ) -> AsyncIterator[CodexAppServerEvent]:
        async with self._get_lock():
            previous_input = (self.thread_meta or {}).get("last_input")
            was_reused_retry = False
            for attempt in range(2):
                now = time.monotonic()
                was_expired = bool(self.thread_meta and (now - self.last_used_at > idle_ttl_seconds))
                if was_expired:
                    self.thread_id = ""
                    self.thread_meta = None
                self.last_used_at = now

                active_state = (
                    {"thread_id": self.thread_id, **self.thread_meta}
                    if (self.is_ready() and self.thread_id and self.thread_meta)
                    else None
                )
                if resolve_turn is not None:
                    turn_prompt, turn_images, reuse_thread, next_meta = resolve_turn(active_state)
                else:
                    turn_prompt, turn_images, reuse_thread, next_meta = (
                        prompt, list(image_paths), False, {}
                    )

                reused = bool(reuse_thread and self.thread_id and self.is_ready())
                turn_audios = (
                    list(next_meta["turn_audio_paths"])
                    if isinstance(next_meta, dict) and "turn_audio_paths" in next_meta
                    else ([] if reused else list(audio_paths))
                )
                if (
                    was_expired
                    and not reused
                    and isinstance(next_meta, dict)
                    and next_meta.get("cache_miss_reason") in (None, "", "no_active_session")
                ):
                    next_meta = {**next_meta, "cache_miss_reason": "ttl_expired"}
                elif (
                    was_reused_retry
                    and not reused
                    and isinstance(next_meta, dict)
                    and next_meta.get("cache_miss_reason") in (None, "", "no_active_session")
                ):
                    next_meta = {**next_meta, "cache_miss_reason": "session_reconnect"}
                try:
                    if on_turn_resolved is not None:
                        res = on_turn_resolved(turn_prompt, list(turn_images), reused, next_meta)
                        if asyncio.iscoroutine(res):
                            await res

                    if reused and not self.is_ready():
                        # 回调期间若旧进程意外退出，立即重算冷启动完整 prompt，绝不把增量送进新进程
                        await self.close()
                        reused = False
                        was_reused_retry = True
                        if resolve_turn is not None:
                            turn_prompt, turn_images, _, next_meta = resolve_turn(None)
                        else:
                            turn_prompt, turn_images, next_meta = (prompt, list(image_paths), {})
                        turn_audios = (
                            list(next_meta["turn_audio_paths"])
                            if isinstance(next_meta, dict) and "turn_audio_paths" in next_meta
                            else list(audio_paths)
                        )
                        if (
                            isinstance(next_meta, dict)
                            and next_meta.get("cache_miss_reason") in (None, "", "no_active_session")
                        ):
                            next_meta = {**next_meta, "cache_miss_reason": "session_reconnect"}
                        if on_turn_resolved is not None:
                            res = on_turn_resolved(turn_prompt, list(turn_images), False, next_meta)
                            if asyncio.iscoroutine(res):
                                await res

                    if not self.is_ready():
                        assert not reused, "fresh Codex process must never receive incremental prompt"
                        await self.close()
                        self.stderr_tail.clear()
                        spawn_process = spawn or asyncio.create_subprocess_exec
                        self.process = await spawn_process(
                            *self.command,
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            cwd=self.cwd,
                            env=env,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            limit=(64 if image_results else 8) * 1024 * 1024,
                        )
                        self.stderr_task = asyncio.create_task(_drain_stderr(self.process.stderr, self.stderr_tail))
                        pending_init: list[dict] = []
                        self.init_result, self.next_request_id = await _initialize_process(
                            self.process, pending_init, 1
                        )
                        self.initialized = True
                except BaseException:
                    await self.close()
                    raise

                pending: list[dict] = []
                turn_id = ""
                turn_out = {"completed": False, "final_text": ""}
                emitted_output = False
                should_retry = False
                try:
                    if not reused:
                        req_id = self.next_request_id
                        self.next_request_id += 1
                        self.thread_result = await _start_ephemeral_thread(
                            self.process,
                            pending,
                            req_id,
                            model=model,
                            cwd=self.cwd,
                            developer_instructions=developer_instructions,
                        )
                        self.thread_id = str((self.thread_result.get("thread") or {}).get("id") or "")
                        if not self.thread_id:
                            raise CodexAppServerError("thread/start returned no thread id")
                        self.thread_meta = None

                    _record_thread_runtime(
                        self.init_result,
                        self.thread_result,
                        self.thread_id,
                        thread_reused=reused,
                    )

                    inputs = [{"type": "text", "text": turn_prompt}]
                    inputs.extend(
                        {"type": "localImage", "path": str(path)}
                        for path in turn_images
                    )
                    inputs.extend(
                        {"type": "localAudio", "path": str(path)}
                        for path in turn_audios
                    )
                    req_id = self.next_request_id
                    self.next_request_id += 1
                    turn_result = await _request(
                        self.process,
                        req_id,
                        "turn/start",
                        {
                            "threadId": self.thread_id,
                            "input": inputs,
                            "summary": reasoning_summary,
                            **({"effort": effort} if effort else {}),
                        },
                        pending,
                    )
                    turn_id = str((turn_result.get("turn") or {}).get("id") or "")
                    turn_out.update(threadId=self.thread_id, turnId=turn_id)
                    if not turn_id:
                        raise CodexAppServerError("turn/start returned no turn id")

                    async for event in _stream_turn_events(
                        self.process,
                        pending=pending,
                        image_results=image_results,
                        forbid_native_tools=forbid_native_tools,
                        allow_image_view=allow_image_view,
                        turn_out=turn_out,
                    ):
                        if event.kind in ("text_delta", "reasoning_delta", "image"):
                            emitted_output = True
                        yield event
                    break
                except (EOFError, BrokenPipeError, OSError, CodexAppServerError) as error:
                    if attempt == 0 and reused and not emitted_output and _is_recoverable_thread_error(error):
                        from system_logs import model_error_log_detail

                        log.warning("Codex 热会话复用前连接中断，准备重建线程：%s", model_error_log_detail(error))
                        should_retry = True
                        was_reused_retry = True
                        continue
                    if isinstance(error, EOFError):
                        detail = "\n".join(self.stderr_tail).strip()
                        raise CodexAppServerError(detail or str(error)) from error
                    raise
                finally:
                    if turn_out["completed"]:
                        self.last_used_at = time.monotonic()
                        saved_meta = dict(next_meta or {})
                        saved_meta["last_input"] = turn_out.get("last_input")
                        update_runtime_info({"environment": {
                            "previous_input_tokens": previous_input,
                            "codex_last_input_tokens": turn_out.get("last_input"),
                            "codex_model_context_window": turn_out.get("window"),
                            "codex_compaction_observed": bool(turn_out.get("compacted")),
                        }})
                        saved_meta["last_reply_text"] = turn_out["final_text"]
                        saved_meta["turn_count"] = int(saved_meta.get("turn_count") or 1)
                        self.thread_meta = saved_meta
                    else:
                        interrupt = (self.thread_id, turn_id) if (self.thread_id and turn_id) else None
                        await self.close(interrupt_turn=interrupt)
                if not should_retry:
                    break


class _CodexSessionPool:
    """Tracks persistent App Server workers by logical session key."""

    def __init__(self, max_workers: int = 6, mismatch_drain_timeout: float = _MISMATCH_DRAIN_WAIT_SECONDS):
        self._max_workers = max(1, int(max_workers))
        self._mismatch_drain_timeout = max(0.0, float(mismatch_drain_timeout))
        self._workers: dict[str, _CodexSessionWorker] = {}
        self._draining_workers: set[_CodexSessionWorker] = set()

    async def stream_turn(
        self,
        session_key: str,
        command: list[str],
        *,
        env: dict,
        cwd: str,
        model: str,
        prompt: str,
        image_paths: list[str] | tuple[str, ...],
        audio_paths: list[str] | tuple[str, ...] = (),
        reasoning_summary: str,
        effort: str | None = None,
        developer_instructions: str | None = None,
        image_results: bool = False,
        forbid_native_tools: bool = True,
        allow_image_view: bool = False,
        spawn: Callable[..., Awaitable[object]] | None = None,
        resolve_turn: Callable[[dict | None], tuple[str, list[str], bool, dict]] | None = None,
        on_turn_resolved: Callable[[str, list[str], bool, dict], Awaitable[None] | None] | None = None,
        idle_ttl_seconds: float = _DEFAULT_THREAD_IDLE_TTL_SECONDS,
    ) -> AsyncIterator[CodexAppServerEvent]:
        cmd_tuple = tuple(command)
        worker = self._workers.get(session_key)
        if worker is not None and not worker.matches_runtime(cmd_tuple, cwd):
            # 先弹出旧 runtime worker 并登记为 draining：短等结束后立刻 close；超时则交给回合收尾关闭，防止泄漏和无限占锁
            popped = self._workers.pop(session_key, None)
            target = popped if popped is not None else worker
            self._draining_workers.add(target)
            if await target.wait_idle(timeout=self._mismatch_drain_timeout):
                self._draining_workers.discard(target)
                await target.close()
            worker = None
        if worker is None:
            while len(self._workers) >= self._max_workers:
                idle_keys = [k for k, w in self._workers.items() if not w.is_busy()]
                if not idle_keys:
                    # 池中所有 worker 都在运行中：宁可短暂超限也不杀掉进行中的回合
                    break
                oldest_key = min(
                    idle_keys,
                    key=lambda k: self._workers[k].last_used_at,
                )
                old_worker = self._workers.pop(oldest_key)
                await old_worker.close()
            worker = _CodexSessionWorker(cmd_tuple, cwd, env)
            self._workers[session_key] = worker

        worker._begin_turn()
        try:
            async with contextlib.aclosing(worker.stream_turn(
                env=env,
                model=model,
                prompt=prompt,
                image_paths=image_paths,
                audio_paths=audio_paths,
                reasoning_summary=reasoning_summary,
                effort=effort,
                developer_instructions=developer_instructions,
                image_results=image_results,
                forbid_native_tools=forbid_native_tools,
                allow_image_view=allow_image_view,
                spawn=spawn,
                resolve_turn=resolve_turn,
                on_turn_resolved=on_turn_resolved,
                idle_ttl_seconds=idle_ttl_seconds,
            )) as source:
                async for event in source:
                    yield event
        finally:
            worker._end_turn()
            if worker in self._draining_workers and not worker.is_busy():
                self._draining_workers.discard(worker)
                with contextlib.suppress(Exception):
                    await worker.close()

    async def close_all(self) -> None:
        workers = list(self._workers.values()) + list(self._draining_workers)
        self._workers.clear()
        self._draining_workers.clear()
        for worker in workers:
            with contextlib.suppress(Exception):
                await worker.close()


_SESSION_POOL = _CodexSessionPool()


async def close_codex_sessions(session_key: str | None = None) -> None:
    """关闭指定会话；服务退出时才关闭全池。"""
    if session_key is None:
        await _SESSION_POOL.close_all()
    elif worker := _SESSION_POOL._workers.pop(session_key, None):
        await worker.close()


async def stream_codex_app_server(
    command: list[str],
    *,
    env: dict,
    cwd: str,
    model: str,
    prompt: str,
    image_paths: list[str] | tuple[str, ...],
    reasoning_summary: str,
    effort: str | None = None,
    developer_instructions: str | None = None,
    image_results: bool = False,
    forbid_native_tools: bool = True,
    allow_image_view: bool = False,
    audio_paths: list[str] | tuple[str, ...] = (),
    spawn: Callable[..., Awaitable[object]] | None = None,
    session_key: str | None = None,
    resolve_turn: Callable[[dict | None], tuple[str, list[str], bool, dict]] | None = None,
    on_turn_resolved: Callable[[str, list[str], bool, dict], Awaitable[None] | None] | None = None,
    idle_ttl_seconds: float = _DEFAULT_THREAD_IDLE_TTL_SECONDS,
    runtime_meta: dict | None = None,
) -> AsyncIterator[CodexAppServerEvent]:
    """Start one App Server turn (ephemeral one-shot or pooled persistent thread) and stream events."""

    if session_key:
        async with contextlib.aclosing(_SESSION_POOL.stream_turn(
            session_key,
            command,
            env=env,
            cwd=cwd,
            model=model,
            prompt=prompt,
            image_paths=image_paths,
            audio_paths=audio_paths,
            reasoning_summary=reasoning_summary,
            effort=effort,
            developer_instructions=developer_instructions,
            image_results=image_results,
            forbid_native_tools=forbid_native_tools,
            allow_image_view=allow_image_view,
            spawn=spawn,
            resolve_turn=resolve_turn,
            on_turn_resolved=on_turn_resolved,
            idle_ttl_seconds=idle_ttl_seconds,
        )) as source:
            async for event in source:
                yield event
        return

    spawn_process = spawn or asyncio.create_subprocess_exec
    process = await spawn_process(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        limit=(64 if image_results else 8) * 1024 * 1024,
    )
    stderr_task = asyncio.create_task(_capture_stderr(process.stderr))
    pending: list[dict] = []
    thread_id = ""
    turn_id = ""
    turn_out = {"completed": False, "final_text": ""}

    try:
        init_result, next_id = await _initialize_process(process, pending, 1)
        thread_result = await _start_ephemeral_thread(
            process,
            pending,
            next_id,
            model=model,
            cwd=cwd,
            developer_instructions=developer_instructions,
        )
        next_id += 1
        thread_id = str((thread_result.get("thread") or {}).get("id") or "")
        if not thread_id:
            raise CodexAppServerError("thread/start returned no thread id")
        _record_thread_runtime(init_result, thread_result, thread_id, runtime_meta=runtime_meta)

        inputs = [{"type": "text", "text": prompt}]
        inputs.extend(
            {"type": "localImage", "path": str(path)}
            for path in image_paths
        )
        inputs.extend(
            {"type": "localAudio", "path": str(path)}
            for path in audio_paths
        )
        turn_result = await _request(
            process,
            next_id,
            "turn/start",
            {
                "threadId": thread_id,
                "input": inputs,
                "summary": reasoning_summary,
                **({"effort": effort} if effort else {}),
            },
            pending,
        )
        turn_id = str((turn_result.get("turn") or {}).get("id") or "")
        if not turn_id:
            raise CodexAppServerError("turn/start returned no turn id")

        async for event in _stream_turn_events(
            process,
            pending=pending,
            image_results=image_results,
            forbid_native_tools=forbid_native_tools,
            allow_image_view=allow_image_view,
            turn_out=turn_out,
        ):
            yield event

    except EOFError as error:
        detail = ""
        if stderr_task.done():
            with contextlib.suppress(Exception):
                detail = stderr_task.result()
        raise CodexAppServerError(detail or str(error)) from error
    finally:
        await _close_process(
            process,
            interrupt_turn=(thread_id, turn_id) if turn_id and not turn_out["completed"] else None,
        )
        if not stderr_task.done():
            stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await stderr_task
