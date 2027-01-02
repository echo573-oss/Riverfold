"""Official agy subprocess transport and a minimal companion profile."""

import asyncio
from collections import deque
import contextlib
from contextvars import ContextVar
import heapq
import io
import json
import logging
import os
import re
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import urlparse


log = logging.getLogger(__name__)
AGENT_NAME = 'home-companion'
VISION_AGENT_NAME = 'home-companion-vision'
from config import DATA_DIR; CHAT_WORKSPACE = DATA_DIR / 'antigravity-login'
from system_logs import build_tool_execution, current_log_id, model_error_log_detail, record_tool_execution, update_runtime_info
PROFILE_SOURCE = Path(__file__).parent / 'prompts' / 'antigravity_companion.md'
VISION_PROFILE_SOURCE = PROFILE_SOURCE.with_name('antigravity_companion_vision.md')
CLI_SETTINGS = Path.home() / '.gemini' / 'antigravity-cli' / 'settings.json'
CHAT_DENIALS = ('write_file(*)', 'command(*)', 'unsandboxed(*)', 'mcp(*)', 'execute_url(*)')
PRIORITY_INTERACTIVE = 0
PRIORITY_BACKGROUND = 10
_AGY_PRIORITY: ContextVar[int] = ContextVar('agy_request_priority', default=PRIORITY_INTERACTIVE)


def current_agy_priority() -> int:
    """Return the current AGY serial queue priority (lower value runs first)."""
    return _AGY_PRIORITY.get()


@contextlib.contextmanager
def agy_priority_context(priority: int):
    """Temporarily set AGY serial queue priority within the current async context."""
    token = _AGY_PRIORITY.set(int(priority))
    try:
        yield
    finally:
        _AGY_PRIORITY.reset(token)


class _PrioritySerialGate:
    """Strict concurrency=1 gate with priority ordering for queued waiters.

    Keeps agy.exe strictly serial (avoiding trajectory SQLite opener conflicts)
    while allowing interactive chats to jump ahead of queued background jobs.
    Waiters of the same priority execute in FIFO order.
    """

    def __init__(self) -> None:
        self._locked = False
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []
        self._seq = 0

    def _reset_if_loop_closed(self) -> None:
        if self._owner_loop is not None and self._owner_loop.is_closed():
            self._locked = False
            self._waiters.clear()
            self._owner_loop = None

    @property
    def locked(self) -> bool:
        self._reset_if_loop_closed()
        return self._locked

    @property
    def pending_count(self) -> int:
        self._reset_if_loop_closed()
        return sum(1 for _, _, fut in self._waiters if not fut.done())

    async def acquire(self, priority: int | None = None) -> None:
        prio = current_agy_priority() if priority is None else int(priority)
        loop = asyncio.get_running_loop()
        self._reset_if_loop_closed()
        if not self._locked:
            self._locked = True
            self._owner_loop = loop
            return
        fut: asyncio.Future[None] = loop.create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (prio, self._seq, fut))
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled():
                # Ownership was handed directly to this waiter before cancellation arrived.
                self.release()
            elif not fut.done():
                fut.cancel()
            raise

    def release(self) -> None:
        if not self._locked:
            return
        while self._waiters:
            _, _, fut = heapq.heappop(self._waiters)
            if not fut.done():
                fut.set_result(None)
                return
        self._locked = False
        self._owner_loop = None

    @contextlib.asynccontextmanager
    async def hold(self, priority: int | None = None):
        await self.acquire(priority)
        try:
            yield self
        finally:
            self.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.release()
        return False


_requests = _PrioritySerialGate()
_catalog_lock = asyncio.Lock()
_catalog = []
_catalog_time = 0.0
_catalog_fail_time = 0.0
_CATALOG_TTL_SECONDS = 300.0
_CATALOG_FAILURE_COOLDOWN_SECONDS = 60.0
_DEFAULT_SESSION_IDLE_TTL_SECONDS = 1800.0
_SESSION_POOL_MAX_WORKERS = 6
_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')

# AGY 偶尔把「我先去调用工具」这类自言自语混进 agent_response 正文，实测样例：
#   프로그(tool call to read_file first as instructed for supplied attachments)
# 这类旁白是模型给自己的说明，不是给用户看的正文；原样转发就会变成角色发言。
_TOOL_NARRATION_KEYWORD = r'tool\s{0,4}call|function\s{0,4}call|tool_use|工具调用'
# 行内括号旁白；前面允许挂一小段乱码前缀（例如 "프로그"），
# 但前缀只吃非中英文部分，免得把用户能看懂的中文句子一起删掉
_TOOL_NARRATION_INLINE_RE = re.compile(
    r'[^\u4e00-\u9fffA-Za-z0-9\s]{0,24}?[（(]\s*'
    r'(?:' + _TOOL_NARRATION_KEYWORD + r')\b[^()\n]{0,200}[)）]',
    re.IGNORECASE)
# 整行只有 "Tool call: xxx" 的写法
_TOOL_NARRATION_WHOLE_LINE_RE = re.compile(
    r'^[ \t]{0,4}(?:' + _TOOL_NARRATION_KEYWORD + r')\s*[:：]', re.IGNORECASE)
# XML 形态的工具调用标记
_TOOL_NARRATION_XML_RE = re.compile(r'<\s*tool_call\s*>[\s\S]*?<\s*/\s*tool_call\s*>', re.IGNORECASE)
# 判定窗口：关键字与旁白前缀都不长，留够这个长度就能识别跨片段的旁白
_TOOL_NARRATION_WINDOW = 24
_TOOL_NARRATION_PREFIX = 24


class AntigravityError(RuntimeError):
    def __init__(
        self,
        message: str = '',
        *,
        error_code: str | int | None = None,
        status: str | None = None,
        source: str = '',
        error_codes: tuple[str, ...] | list[str] = (),
        raw_error_text: str = '',
        stderr_detail: str = '',
    ):
        super().__init__(message)
        self.error_code = error_code
        self.status = status
        self.source = source
        self.error_codes = tuple(
            str(c) for c in (error_codes or ()) if c is not None and str(c).strip()
        )
        self.raw_error_text = str(raw_error_text or '').strip()
        self.stderr_detail = str(stderr_detail or '').strip()


class _AgyTransportDisconnectError(AntigravityError):
    """内部传输层断连信号：仅用于标记可冷启动重连的意外断管/EOF。"""

    def __init__(self, message: str = '', *, stderr_detail: str = ''):
        super().__init__(message, source='transport_eof', stderr_detail=stderr_detail)


def _scrub_tool_narration(text: str, *, line_start: bool = True) -> str:
    """摘掉正文里泄漏出来的工具调用旁白（整段文本）。

    按行处理：整行都是旁白就丢掉这一行（含换行），行内旁白只摘括号部分，
    这样不会把用户能看懂的中文句子和段落分隔的换行一起吃掉。
    ``line_start`` 说明这段文字是否从行首开始——流式片段可能从半行中间接上，
    这时不能把承接下来的换行误当成旁白行一起丢掉。
    """
    if not text:
        return text
    return _ToolNarrationScrubber().scrub_chunk(text, line_start=line_start)


class _ToolNarrationScrubber:
    """边流边摘工具旁白。

    AGY 的正文片段可能切得很碎（甚至逐字符），工具关键字会被拆到好几个片段里，
    所以这里保留一个判定窗口：窗口内的文字先扣住，等能确认「这段没有工具旁白」
    再发出去。这样既不会漏掉跨片段的旁白，也不会把正文拆错。
    """

    def __init__(self):
        self._pending = ''
        self._line_start = True
        self._drop_newline = False

    def feed(self, text: str) -> str:
        """收下新的流式片段，返回现在可以安全发出去的部分。"""
        if not text:
            return ''
        self._pending += text
        return self._drain(final=False)

    def flush(self) -> str:
        """收尾：把还没判定完的尾巴一次性清干净。"""
        tail, self._pending = self._pending, ''
        return self.scrub_chunk(tail, line_start=self._line_start)

    def scrub_chunk(self, text: str, *, line_start: bool) -> str:
        """按行清洗，并记住「上一整行旁白被删掉、它的换行还没到」。"""
        if not text:
            return ''
        cleaned = _TOOL_NARRATION_XML_RE.sub('', text)
        parts = cleaned.split('\n')
        kept = []
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            tail = '' if last else '\n'
            if index == 0 and self._drop_newline:
                self._drop_newline = False
                if not part.strip() and not last:
                    # 上一段删掉了一整行旁白，这一行的换行跟着一起走
                    continue
            if not part.strip():
                kept.append(part + tail)
                continue
            if _TOOL_NARRATION_WHOLE_LINE_RE.match(part):
                if last:
                    self._drop_newline = True
                continue
            inline = _TOOL_NARRATION_INLINE_RE.sub('', part)
            if not inline.strip():
                if index == 0 and not line_start:
                    kept.append(tail)
                elif last:
                    self._drop_newline = True
                continue
            kept.append(inline + tail)
        return ''.join(kept)

    def _drain(self, *, final: bool) -> str:
        pending = self._pending
        if not pending:
            return ''
        if final:
            self._pending = ''
            return self.scrub_chunk(pending, line_start=self._line_start)
        cut = len(pending) - _TOOL_NARRATION_WINDOW
        if cut <= 0:
            return ''
        # 还没闭合的左括号：多半是旁白的开头，往前多留一点，别把前半截放出去
        open_index = pending.rfind('(')
        if open_index >= 0 and pending.find(')', open_index) < 0:
            cut = min(cut, max(0, open_index - _TOOL_NARRATION_PREFIX))
        # 已经匹配上但跨过切点的旁白：整体留在窗口里，别只发一半
        for match in _TOOL_NARRATION_INLINE_RE.finditer(pending):
            if match.start() < cut < match.end():
                cut = match.start()
                break
        head, self._pending = pending[:cut], pending[cut:]
        cleaned = self.scrub_chunk(head, line_start=self._line_start)
        if head.endswith('\n'):
            self._line_start = True
        elif head:
            self._line_start = False
        return cleaned


def require_chat_permissions(settings_path=CLI_SETTINGS):
    """Refuse to launch unless agy's official policy forbids modifying host files."""
    try:
        settings = json.loads(Path(settings_path).read_text(encoding='utf-8-sig'))
        permissions = settings.get('permissions') if isinstance(settings, dict) else None
        denied = permissions.get('deny', []) if isinstance(permissions, dict) else []
        # agy omits request-review when saving because it is the default preset.
        if (settings.get('toolPermission') or 'request-review') in {'strict', 'request-review'} and isinstance(denied, list) and all(
            rule in denied for rule in CHAT_DENIALS
        ):
            return
    except (OSError, ValueError, AttributeError):
        pass
    raise AntigravityError('AGY 禁写/禁执行权限配置缺失，已停止调用；请恢复官方 CLI settings.json 中的审查权限与拒绝规则')


def find_binary():
    binary = shutil.which('agy') or shutil.which('agy.exe')
    if binary:
        return binary
    local = os.environ.get('LOCALAPPDATA')
    candidate = Path(local) / 'agy/bin/agy.exe' if local else None
    return str(candidate) if candidate and candidate.is_file() else None


def prepare_chat_workspace(workspace=CHAT_WORKSPACE, *, vision=False):
    workspace = Path(workspace)
    source = VISION_PROFILE_SOURCE if vision else PROFILE_SOURCE
    agent = VISION_AGENT_NAME if vision else AGENT_NAME
    text = source.read_text(encoding='utf-8')
    if vision:
        hook_source = (workspace / '.agents/hooks.json').resolve().as_posix().replace("'", "''")
        text = text.replace('hooks: [home-image-reader]', "hooks: ['" + hook_source + "']")
    target = workspace / '.agents' / 'agents' / f'{agent}.md'
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or target.read_text(encoding='utf-8') != text:
        target.write_text(text, encoding='utf-8')
    if vision:
        hook_path = workspace / '.agents' / 'hooks.json'
        command_parts = [sys.executable, str(Path(__file__).with_name('antigravity_image_hook.py').resolve()),
                         str((workspace / '.agents/image-input.json').resolve())]
        if os.name == 'nt':
            command = subprocess.list2cmdline(command_parts)
        else:
            command = shlex.join(command_parts)
        hooks = json.loads(hook_path.read_text(encoding='utf-8')) if hook_path.exists() else {}
        hooks['home-image-reader'] = {'PreToolUse': [{'matcher': '*', 'hooks': [
            {'type': 'command', 'command': command, 'timeout': 10},
        ]}]}
        hook_path.write_text(json.dumps(hooks, ensure_ascii=False, indent=2), encoding='utf-8')
    return workspace


def build_chat_command(binary, model, timeout='10m', *, agent=AGENT_NAME, effort=None):
    command = [binary, '--agent', agent,
               '--input-format', 'stream-json', '--output-format', 'stream-json',
               '--disable-slash-commands', '--print-timeout', timeout]
    if model:
        command += ['--model', model]
    if effort and str(effort).strip().lower() in {'low', 'medium', 'high', 'xhigh', 'max'}:
        effort_val = str(effort).strip().lower()
        if not (model and re.search(r'-(low|medium|high|xhigh|max)$', str(model).strip().lower())):
            command += ['--effort', effort_val]
    return command


def _timeout_seconds(value):
    match = re.fullmatch(r'(\d+)(ms|s|m|h)?', value)
    if not match:
        return 600
    return max(1, int(match[1]) * {'ms': .001, 's': 1, 'm': 60, 'h': 3600, None: 1}[match[2]])


def _process_options():
    return {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}


def _is_proxy_reachable(proxy_url: str, timeout: float = 0.2) -> bool:
    """Return False when a loopback proxy URL points to a closed local port."""
    try:
        parsed = urlparse(str(proxy_url or '').strip())
        host = (parsed.hostname or '').strip().lower()
        port = parsed.port
    except ValueError:
        return True
    if host not in {'127.0.0.1', 'localhost', '::1'} or not port:
        return True
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _cli_env():
    env = {**os.environ, 'NO_COLOR': '1'}
    proxy_keys = ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy')
    proxy = env.get('AION_AGY_PROXY', '').strip()
    if proxy and _is_proxy_reachable(proxy):
        for key in proxy_keys:
            env[key] = proxy
    else:
        for key in proxy_keys:
            existing = env.get(key, '').strip()
            if existing and not _is_proxy_reachable(existing):
                env.pop(key, None)
    return env


def catalog_needs_refresh(ttl: float = 300.0) -> bool:
    return not _catalog or (time.monotonic() - _catalog_time >= ttl)


def parse_model_catalog(text):
    """Read model slugs from the official catalog, without inventing model IDs."""
    text = _ANSI.sub('', text)
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    result = []
    if isinstance(data, (dict, list)):
        rows = data.get('models', []) if isinstance(data, dict) else data
        for row in rows:
            if not isinstance(row, dict) or row.get('available') is False:
                continue
            slug = row.get('slug') or row.get('id') or row.get('model')
            if isinstance(slug, str) and slug.strip():
                result.append({'model': slug.strip(), 'name': row.get('name') or row.get('label') or row.get('display_name') or slug})
    else:
        # agy models prints a human-readable slug/name table.
        for line in text.splitlines():
            line = line.strip().strip('│|').strip()
            match = re.match(r'^([a-z][a-z0-9._/-]*-[a-z0-9._/-]+)\s+(.+)$', line)
            if match:
                result.append({'model': match[1], 'name': match[2].strip().strip('│|').strip()})
                continue
            match = re.match(r'^(.+?)\s{2,}([a-z][a-z0-9._/-]*-[a-z0-9._/-]+)\s*$', line)
            if match:
                result.append({'model': match[2], 'name': match[1].strip().strip('│|').strip()})
    return list({row['model']: row for row in result}.values())


async def discover_models(force=False):
    global _catalog, _catalog_time, _catalog_fail_time
    async with _catalog_lock:
        now = time.monotonic()
        if not force:
            if _catalog_time > 0 and (now - _catalog_time) < _CATALOG_TTL_SECONDS:
                return list(_catalog)
            if _catalog_fail_time > 0 and (now - _catalog_fail_time) < _CATALOG_FAILURE_COOLDOWN_SECONDS:
                # 冷却期不返回可能已过期的旧 catalog，交由上层走不映射的保守路径
                return []
        binary = find_binary()
        if not binary:
            return []
        try:
            process = await asyncio.create_subprocess_exec(
                binary, 'models', stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=_cli_env(), **_process_options(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
                if process.returncode:
                    raise AntigravityError(stderr.decode('utf-8', errors='replace')[-1000:] or '无法读取 AGY 模型列表')
                rows = parse_model_catalog(stdout.decode('utf-8', errors='replace'))
                if not rows:
                    raise AntigravityError('AGY 未返回可识别的模型列表，请先完成官方 CLI 登录')
                _catalog = rows
                _catalog_time = time.monotonic()
                _catalog_fail_time = 0.0
                return list(rows)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        except (AntigravityError, TimeoutError, OSError):
            _catalog_fail_time = time.monotonic()
            raise


async def _read_stderr(reader, buffer: list | None = None):
    tail = b''
    while chunk := await reader.read(4096):
        tail = (tail + chunk)[-16384:]
        if buffer is not None:
            buffer.append(tail.decode('utf-8', errors='replace'))
    return tail.decode('utf-8', errors='replace').strip()


# AGY 的 stderr 里混着大量与本次失败无关的噪音（git watcher、遥测、缓存刷新）。
# 无脑取尾部会把真正的错误行挤出窗口，只剩半截 URL，看不出原因。
# 这里按优先级挑出真正说明问题的那一行。
_ERROR_LINE_PATTERNS = (
    re.compile(r"eligibility check failed", re.I),
    re.compile(r"Validation failed", re.I),
    re.compile(r"not logged into Antigravity", re.I),
    re.compile(r"error getting token source", re.I),
    re.compile(r"^\s*Error:\s*(.+)$", re.I),
    re.compile(r"Permission denied", re.I),
    re.compile(r"quota", re.I),
    re.compile(r"rate limit", re.I),
    re.compile(r"401|403|429", re.I),
)

# AGY 的日志行首带时间戳和源码位置，展示给用户时去掉。
# 形如：E1110 16:44:16.687869       1 printmode.go:297] Print mode: ...
_LOG_LINE_PREFIX = re.compile(
    r"^[EIWF]\d{4}\s+[\d:.]+\s+\d+\s+[\w./:]+]\s*"
)


def _clean_log_line(line: str) -> str:
    """去掉 AGY 日志行首的时间戳与源码位置。"""
    return _LOG_LINE_PREFIX.sub("", str(line or "").strip()).strip()


def extract_error_line(stderr: str) -> str:
    """从 AGY 的 stderr 里挑出最能说明失败原因的一行。

    stderr 里的错误常常被后面一堆 git watcher / 遥测噪音顶掉，直接取尾部会
    只剩下半截 URL（例如 ``Get "": EOF``），看不出到底哪里出的问题。
    这里按已知错误模式逐条匹配，取第一条命中的完整行；都没命中时退回尾部。
    """
    text = str(stderr or "").strip()
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for pattern in _ERROR_LINE_PATTERNS:
        for line in lines:
            if pattern.search(line):
                return _clean_log_line(line)
    # 没命中已知模式：取最后一条看起来像错误的信息行
    for line in reversed(lines):
        if "error" in line.lower() or "failed" in line.lower():
            return _clean_log_line(line)
    return _clean_log_line(lines[-1]) if lines else ""


def _merge_cli_error(cli_error, stderr_buffer) -> str:
    """合并 CLI 自报的 error 与 stderr 里的关键行。

    CLI 在 result 事件里给的 error 往往只有半截（URL 被截断成 ``Get "": EOF``），
    真正的原因在 stderr 里。两者信息重复时以更完整的那份为准。
    """
    primary = str(cli_error or "").strip()
    stderr_text = ""
    if stderr_buffer:
        stderr_text = str(stderr_buffer[-1] if stderr_buffer else "").strip()
    detail = extract_error_line(stderr_text)
    if not detail:
        merged = primary
    elif not primary:
        merged = detail
    elif len(detail) >= len(primary):
        # stderr 的那行通常含完整 URL，CLI 的 error 是它的截断版——直接用更完整的
        merged = detail
    else:
        merged = f"{primary} | {detail}"
    if "not recognized as a known model" in merged.lower() and "拉取模型目录" not in merged:
        merged += "（通常因 agy 启动时联网拉取模型目录超时或代理不可达导致，请检查网络/代理后重试）"
    return merged


# AGY 用本地 SQLite 记录 trajectory，新建会话时如果这个库正被另一个 opener
# 占用，就会返回空的 conversation id，前端表现为「本次回复失败」。
# 这类失败发生在生成开始之前，重试是安全的。
_TRANSIENT_START_ERRORS = (
    'failed to start conversation',
    'empty conversation id',
    'another opener',
)


def _is_transient_start_failure(error: Exception) -> bool:
    text = str(error).lower()
    return any(marker in text for marker in _TRANSIENT_START_ERRORS)


async def _stream_with_start_retry(make_stream, *, attempts: int = 2, delay: float = 2.5):
    """AGY 偶发「会话创建失败」时自动重试一次。"""
    for attempt in range(max(1, attempts)):
        try:
            async for event in make_stream():
                yield event
            return
        except AntigravityError as exc:
            if attempt + 1 >= attempts or not _is_transient_start_failure(exc):
                raise
            log.warning('AGY 会话创建失败，准备重试：%s', model_error_log_detail(exc))
            await asyncio.sleep(delay)


def _resolve_agent_path(raw, workspace) -> str:
    """把 AGY 报上来的路径解析成可比较的绝对路径。

    AGY 进程的工作目录是 AGY 工作区，它给的相对路径要按工作区解析；
    直接 Path(path).resolve() 会落到服务进程自己的 cwd，永远对不上暂存附件。
    """
    candidate = Path(str(raw))
    if not candidate.is_absolute():
        candidate = Path(workspace) / candidate
    return os.path.normcase(str(candidate.resolve()))


def _stage_image(source, target):
    """Decode attachments before sending; salvage JPEGs missing their end marker."""
    from PIL import Image

    data = source.read_bytes()
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format == 'JPEG' and not data.endswith(b'\xff\xd9'):
                # Some decoders accept a missing EOI while Gemini rejects it.
                # Re-encode only the staged copy; missing pixels cannot be restored.
                with Image.open(io.BytesIO(data + b'\xff\xd9')) as recovered:
                    recovered.load()
                    target = target.with_suffix('.png')
                    if recovered.mode == 'CMYK':
                        recovered = recovered.convert('RGB')
                    recovered.save(target, format='PNG')
                    return target
            image.load()  # JPEG verify() only checks headers, not the pixel stream.
    except OSError as error:
        raise AntigravityError('图片文件无法完整解码，请重新上传图片') from error
    target.write_bytes(data)
    return target


async def _consume_agy_turn_events(
    process,
    *,
    workspace,
    agent: str,
    attachment_paths: tuple | list,
    stderr_buffer,
    turn_state: dict,
):
    """Consume stream-json lines for a single AGY turn until result or EOF."""
    raw_visible = ''      # AGY 原样吐出来的正文，用于和最终回复做一致性校验
    visible = ''          # 摘掉工具旁白后真正给用户看的正文
    scrubber = _ToolNarrationScrubber()
    final = None

    async for line in process.stdout:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise AntigravityError('AGY 输出不是官方 stream-json 格式，请检查版本和登录状态') from exc
        kind = event.get('event')
        if kind == 'init':
            config = event.get('init', {})
            if config.get('agent') != agent:
                raise AntigravityError('AGY 陪伴配置未生效，已停止本次调用')
            turn_state['initialized'] = True
            init_updates = {
                "response_model": config.get("model"),
                "model_version": config.get("model_version") or config.get("version"),
                "environment": {"agent": config.get("agent"), "init_id": config.get("session_id") or config.get("conversation_id")},
            }
            clean_updates = {k: v for k, v in init_updates.items() if v}
            turn_state['init_updates'] = clean_updates
            if current_log_id() and clean_updates:
                update_runtime_info(clean_updates)
            # 1.2.16 advertises the global tool registry here, even with
            # excludeDefaultComponents enabled; it is not the agent's toolset.
            yield {'kind': 'activity'}
        elif kind == 'step_update':
            step = event.get('step_update', {})
            if step.get('subagent_info'):
                if current_log_id():
                    record_tool_execution(build_tool_execution(
                        call_id=step.get("step_id") or None,
                        mechanism="cli_native",
                        tool_name=step.get("tool_name") or "subagent",
                        raw_command=step,
                        parsed_action="blocked_subagent_tool",
                        arguments=step.get("subagent_info"),
                        status="error",
                        error="AGY 陪伴模式出现原生工具调用，已停止：" + step.get('tool_name', 'unknown'),
                    ))
                raise AntigravityError('AGY 陪伴模式出现原生工具调用，已停止：' + step.get('tool_name', 'unknown'))
            if step.get('step_type') == 'tool' or step.get('tool_info'):
                info = step.get('tool_info') or {}
                name = step.get('tool_name') or info.get('name')
                params = info.get('parameters') or {}
                path = params.get('AbsolutePath') or params.get('Path') or params.get('path') or params.get('file_path') or ''
                allowed = {_resolve_agent_path(item, workspace) for item in attachment_paths}
                authorized = bool(name in ('view_file', 'read_file') and path and _resolve_agent_path(path, workspace) in allowed)
                if not authorized:
                    err_msg = 'AGY 陪伴模式出现未授权的原生工具调用，已停止：' + (name or 'unknown')
                    if current_log_id():
                        record_tool_execution(build_tool_execution(
                            call_id=step.get("step_id") or info.get("call_id"),
                            mechanism="cli_native",
                            tool_name=name or "unknown",
                            raw_command=step,
                            parsed_action=name or "unknown",
                            arguments=params,
                            status="error",
                            error=err_msg,
                        ))
                    raise AntigravityError(err_msg)
                if info.get('error'):
                    err_msg = 'AGY 附件读取失败：' + str(info['error'].get('message', info['error']))
                    if current_log_id():
                        record_tool_execution(build_tool_execution(
                            call_id=step.get("step_id") or info.get("call_id"),
                            mechanism="cli_native",
                            tool_name=name or "unknown",
                            raw_command=step,
                            parsed_action=name or "unknown",
                            arguments=params,
                            status="error",
                            error=err_msg,
                        ))
                    raise AntigravityError(err_msg)
                if current_log_id():
                    record_tool_execution(build_tool_execution(
                        call_id=step.get("step_id") or info.get("call_id"),
                        mechanism="cli_native",
                        tool_name=name or "unknown",
                        raw_command=step,
                        parsed_action=name or "unknown",
                        arguments=params,
                        result=f"authorized attachment read: {path}",
                        status="success",
                    ))
                yield {'kind': 'activity'}
                continue
            if step.get('step_type') == 'agent_response' and turn_state.get('initialized'):
                text = step.get('text_delta') or ''
                if text:
                    raw_visible += text
                    cleaned = scrubber.feed(text)
                    if cleaned:
                        visible += cleaned
                        yield {'kind': 'text', 'text': cleaned}
                else:
                    yield {'kind': 'activity'}
            else:
                yield {'kind': 'activity'}
        elif kind == 'result':
            final = event.get('result', {})
            if final.get('status') != 'SUCCESS':
                raw_err = final.get('error')
                err_msg = _extract_agy_error_text(raw_err)
                all_codes = _collect_agy_error_codes(final)
                err_code = (
                    final.get('error_code')
                    if final.get('error_code') is not None
                    else (
                        final.get('code')
                        if final.get('code') is not None
                        else (
                            raw_err.get('code') or raw_err.get('type') or raw_err.get('status')
                            if isinstance(raw_err, dict)
                            else None
                        )
                    )
                )
                stderr_all = '\n'.join(
                    str(x) for x in (stderr_buffer or ()) if str(x or '').strip()
                )
                raise AntigravityError(
                    _merge_cli_error(err_msg, stderr_buffer)
                    or f"AGY 调用结束：{final.get('status', 'UNKNOWN')}",
                    error_code=err_code,
                    status=str(final.get('status') or ''),
                    source='result_error',
                    error_codes=all_codes,
                    raw_error_text=err_msg,
                    stderr_detail=stderr_all,
                )
            if not turn_state.get('initialized'):
                raise AntigravityError('AGY 缺少初始化事件，无法确认陪伴模式')
            response = final.get('response') or ''
            # 一致性校验用原文比对，清洗只影响真正给用户看的那一份
            if response.startswith(raw_visible):
                extra = response[len(raw_visible):]
            elif response != raw_visible:
                raise AntigravityError('AGY 流式正文与最终回复不一致')
            else:
                extra = ''
            if not raw_visible and not extra:
                raise AntigravityError('AGY 未收到完整回复，请检查登录、额度和网络')
            tail = scrubber.feed(extra) + scrubber.flush()
            if tail:
                visible += tail
                yield {'kind': 'text', 'text': tail}
            if not visible:
                raise AntigravityError('AGY 只返回了工具调用痕迹，没有可展示的回复，请重试')
            turn_state['completed'] = True
            turn_state['final_text'] = visible
            turn_state['raw_usage'] = dict(final.get('usage') or {})
            turn_state['conversation_id'] = str(final.get('conversation_id') or '')
            yield {
                'kind': 'completed',
                'usage': dict(final.get('usage') or {}),
                'conversation_id': str(final.get('conversation_id') or ''),
            }
            return


def _delta_agy_usage(raw_usage: dict | None, prev_usage: dict | None) -> dict:
    """将 AGY 多轮会话返回的累计 usage 还原为本轮增量（总提示词=未命中新输入+命中缓存）。"""
    cur = dict(raw_usage or {})
    if not prev_usage:
        return cur
    delta_uncached = max(0, int(cur.get("input_tokens") or 0) - int(prev_usage.get("input_tokens") or 0))
    delta_cache = max(0, int(cur.get("cache_read_tokens") or 0) - int(prev_usage.get("cache_read_tokens") or 0))
    delta_out = max(0, int(cur.get("output_tokens") or 0) - int(prev_usage.get("output_tokens") or 0))
    delta_think = max(0, int(cur.get("thinking_tokens") or 0) - int(prev_usage.get("thinking_tokens") or 0))
    turn_input = delta_uncached + delta_cache
    return {
        **cur,
        "input_tokens": turn_input,
        "output_tokens": delta_out,
        "thinking_tokens": delta_think,
        "cache_read_tokens": delta_cache,
        "total_tokens": turn_input + delta_out,
    }


_REUSED_POLICY_ERROR_MARKERS = (
    '未授权的原生工具调用',
    '原生工具调用',
    '陪伴配置未生效',
    '禁写/禁执行权限',
    '只返回了工具调用痕迹',
)

_REUSED_EXPLICIT_REJECTION_CODES = {
    '400', '401', '402', '403', '429',
    'resource_exhausted', 'quota_exceeded', 'rate_limit_exceeded',
    'permission_denied', 'unauthenticated', 'invalid_argument',
    'failed_precondition', 'policy_violation', 'safety', 'content_filter',
}

_REUSED_EXPLICIT_REJECTION_MARKERS = (
    'quota', 'rate limit', 'rate_limit', 'usage limit', 'too many requests',
    'resource_exhausted', '429', '401', '403',
    'unauthorized', 'unauthenticated', 'forbidden', 'permission denied', 'permission_denied',
    'policy', 'safety', 'content filter', 'content_filter',
    'refused', 'rejected', 'blocked', 'billing', 'insufficient', 'credit',
    'invalid_request', 'invalid request', 'invalid_argument',
    '额度', '配额', '限流', '未授权', '鉴权', '登录失效',
)

_REUSED_RECOVERABLE_SESSION_CODES = {
    'session_not_found', 'conversation_not_found',
    'session_expired', 'conversation_expired',
}

_REUSED_RECOVERABLE_SESSION_MARKERS = (
    'conversation not found',
    'session not found',
    'session expired',
    'conversation expired',
    'invalid session',
    'unknown session',
)


_AGY_CODE_KEYS = {
    'code', 'error_code', 'errorcode',
    'status', 'status_code', 'statuscode',
    'http_status', 'httpstatus', 'http_status_code', 'httpstatuscode',
    'type', 'error_type', 'errortype', 'reason',
}
_AGY_CONTAINER_KEYS = {
    'error', 'data', 'detail', 'details', 'cause',
    'inner', 'meta', 'metadata', 'info', 'response',
}


def _normalize_error_token(value: object) -> str:
    if value is None or isinstance(value, bool):
        return ''
    return str(value).strip().lower().replace('-', '_').replace(' ', '_')


def _extract_agy_error_text(raw_err: object, *, _depth: int = 0) -> str:
    if _depth > 4 or raw_err is None:
        return ''
    if isinstance(raw_err, dict):
        for key in ('message', 'detail', 'msg'):
            val = raw_err.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for key in ('error', 'cause', 'inner', 'data'):
            nested = _extract_agy_error_text(raw_err.get(key), _depth=_depth + 1)
            if nested:
                return nested
        return json.dumps(raw_err, ensure_ascii=False)
    return str(raw_err).strip()


def _collect_agy_error_codes(payload: object, *, max_depth: int = 6) -> tuple[str, ...]:
    """递归提取外层与所有嵌套层的结构化错误码，防止外层通用码覆盖内层拒绝码。"""
    collected: list[str] = []
    seen: set[str] = set()

    def _add(val: object) -> None:
        if isinstance(val, (dict, list, tuple)):
            return
        tok = _normalize_error_token(val)
        if tok and tok not in seen:
            seen.add(tok)
            collected.append(tok)

    def _walk(obj: object, depth: int) -> None:
        if depth > max_depth or obj is None:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                nk = _normalize_error_token(k)
                if nk in _AGY_CODE_KEYS and not isinstance(v, (dict, list, tuple)):
                    _add(v)
                if (nk in _AGY_CONTAINER_KEYS or nk in _AGY_CODE_KEYS) and isinstance(v, (dict, list, tuple)):
                    _walk(v, depth + 1)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                if isinstance(item, (dict, list, tuple)):
                    _walk(item, depth + 1)

    _walk(payload, 0)
    return tuple(collected)


def _has_agy_explicit_rejection(
    texts: str | tuple[str, ...] | list[str],
    *,
    codes: tuple[object, ...] = (),
) -> bool:
    text_list = (texts,) if isinstance(texts, str) else tuple(str(t or '') for t in texts if t)
    for text in text_list:
        if any(marker in text for marker in _REUSED_POLICY_ERROR_MARKERS):
            return True
    for code in codes:
        tok = _normalize_error_token(code)
        if tok and tok in _REUSED_EXPLICIT_REJECTION_CODES:
            return True
    for text in text_list:
        lowered = text.lower()
        if any(marker in lowered for marker in _REUSED_EXPLICIT_REJECTION_MARKERS):
            return True
    return False


def _is_reused_disconnect_error(error: Exception) -> bool:
    if isinstance(error, (BrokenPipeError, OSError)):
        return True
    if isinstance(error, _AgyTransportDisconnectError):
        detail = error.stderr_detail
        if detail and _has_agy_explicit_rejection(detail):
            return False
        return True
    if not isinstance(error, AntigravityError):
        return False
    all_codes = tuple(
        tok
        for tok in (
            _normalize_error_token(c)
            for c in (error.error_code, error.status, *error.error_codes)
        )
        if tok
    )
    all_texts = tuple(
        t for t in (error.raw_error_text, error.stderr_detail, str(error or '')) if t
    )
    if _has_agy_explicit_rejection(all_texts, codes=all_codes):
        return False
    if any(tok in _REUSED_RECOVERABLE_SESSION_CODES for tok in all_codes):
        return True
    recoverable_texts = (
        (error.raw_error_text,)
        if (error.source == 'result_error' and error.raw_error_text)
        else all_texts
    )
    return any(
        marker in text.lower()
        for text in recoverable_texts
        for marker in _REUSED_RECOVERABLE_SESSION_MARKERS
    )


class _AgySessionWorker:
    """单个逻辑聊天会话对应的常驻 AGY CLI 子进程。"""

    def __init__(self, command: tuple[str, ...], cwd: str, env: dict):
        self.command = command
        self.cwd = cwd
        self.env = dict(env)
        self.process = None
        self.stderr_task: asyncio.Task | None = None
        self.stderr_buffer: deque[str] = deque(maxlen=32)
        self.initialized: bool = False
        self.init_updates: dict = {}
        self.conversation_id: str = ""
        self.session_meta: dict | None = None
        self.prev_usage: dict | None = None
        self.last_used_at: float = 0.0
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def matches_runtime(self, command: tuple[str, ...], cwd: str) -> bool:
        return self.command == command and self.cwd == cwd

    def is_alive(self) -> bool:
        return self.process is not None and getattr(self.process, "returncode", 0) is None

    async def close(self) -> None:
        from generation_control import terminate_process_tree

        process = self.process
        stderr_task = self.stderr_task
        self.process = None
        self.stderr_task = None
        self.initialized = False
        self.init_updates = {}
        self.conversation_id = ""
        self.session_meta = None
        self.prev_usage = None
        self.stderr_buffer.clear()
        try:
            if process is not None:
                await terminate_process_tree(process)
        finally:
            if stderr_task is not None:
                if not stderr_task.done():
                    stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)

    async def stream_turn(
        self,
        *,
        model: str,
        prompt: str,
        workspace: Path,
        timeout: str,
        effort: str | None = None,
        resolve_turn: Callable[[dict | None], tuple[str, list[str], bool, dict]] | None = None,
        on_turn_resolved: Callable[[str, list[str], bool, dict], Awaitable[None] | None] | None = None,
        idle_ttl_seconds: float = _DEFAULT_SESSION_IDLE_TTL_SECONDS,
        priority: int | None = None,
    ) -> AsyncIterator[dict]:
        from generation_control import own_stream

        async with self._get_lock(), _requests.hold(priority):
            previous_input = (self.session_meta or {}).get("last_input")
            was_reused_retry = False
            for attempt in range(2):
                now = time.monotonic()
                was_expired = bool(self.session_meta and (now - self.last_used_at > idle_ttl_seconds))
                if was_expired:
                    await self.close()

                active_state = (
                    {"conversation_id": self.conversation_id, **self.session_meta}
                    if (self.is_alive() and self.initialized and self.session_meta)
                    else None
                )
                if resolve_turn is not None:
                    turn_prompt, turn_images, reuse_session, next_meta = resolve_turn(active_state)
                else:
                    turn_prompt, turn_images, reuse_session, next_meta = (prompt, [], False, {})

                reused = bool(reuse_session and self.is_alive() and self.initialized)
                if not reused and self.is_alive():
                    await self.close()

                if (
                    was_expired
                    and not reused
                    and isinstance(next_meta, dict)
                    and next_meta.get('cache_miss_reason') in (None, '', 'no_active_session')
                ):
                    next_meta = {**next_meta, 'cache_miss_reason': 'ttl_expired'}
                elif (
                    was_reused_retry
                    and not reused
                    and isinstance(next_meta, dict)
                    and next_meta.get('cache_miss_reason') in (None, '', 'no_active_session')
                ):
                    next_meta = {**next_meta, 'cache_miss_reason': 'session_reconnect'}

                if on_turn_resolved is not None:
                    res = on_turn_resolved(turn_prompt, list(turn_images), reused, next_meta)
                    if asyncio.iscoroutine(res):
                        await res

                from system_logs import record_cli_prompt
                await record_cli_prompt(
                    turn_prompt,
                    instructions_file=Path(workspace) / '.agents' / 'agents' / f'{AGENT_NAME}.md',
                )
                if reused and not self.is_alive():
                    # 等待 on_turn_resolved / record_cli_prompt 期间若旧进程退出，绝不能把增量 prompt 发给全新进程
                    await self.close()
                    reused = False
                    was_reused_retry = True
                    if resolve_turn is not None:
                        turn_prompt, turn_images, _, next_meta = resolve_turn(None)
                    else:
                        turn_prompt, turn_images, next_meta = (prompt, [], {})
                    if (
                        isinstance(next_meta, dict)
                        and next_meta.get('cache_miss_reason') in (None, '', 'no_active_session')
                    ):
                        next_meta = {**next_meta, 'cache_miss_reason': 'session_reconnect'}
                    if on_turn_resolved is not None:
                        res = on_turn_resolved(turn_prompt, list(turn_images), False, next_meta)
                        if asyncio.iscoroutine(res):
                            await res
                    await record_cli_prompt(
                        turn_prompt,
                        instructions_file=Path(workspace) / '.agents' / 'agents' / f'{AGENT_NAME}.md',
                    )
                if reused and current_log_id() and self.init_updates:
                    update_runtime_info(self.init_updates)

                if not self.is_alive():
                    assert not reused, 'fresh AGY process must never receive incremental prompt'
                    await self.close()
                    try:
                        self.process = await asyncio.create_subprocess_exec(
                            *self.command,
                            cwd=self.cwd,
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            limit=8 * 1024 * 1024,
                            env=self.env,
                            **_process_options(),
                        )
                        self.stderr_task = asyncio.create_task(_read_stderr(self.process.stderr, self.stderr_buffer))
                    except BaseException:
                        await self.close()
                        raise

                self.stderr_buffer.clear()
                worker = self

                class _TurnCleanup:
                    def __init__(self):
                        self.finished = False

                    async def aclose(self):
                        if not self.finished:
                            await worker.close()

                turn_cleanup = _TurnCleanup()
                own_stream(turn_cleanup)

                turn_state = {
                    'initialized': self.initialized,
                    'init_updates': dict(self.init_updates),
                    'completed': False,
                    'final_text': '',
                    'raw_usage': {},
                    'conversation_id': self.conversation_id,
                }
                emitted_output = False
                try:
                    async with asyncio.timeout(_timeout_seconds(timeout) + 30):
                        payload = {'event': 'user', 'message': {'content': turn_prompt}}
                        self.process.stdin.write((json.dumps(payload, ensure_ascii=False) + '\n').encode('utf-8'))
                        await self.process.stdin.drain()
                        async for ev in _consume_agy_turn_events(
                            self.process,
                            workspace=workspace,
                            agent=AGENT_NAME,
                            attachment_paths=(),
                            stderr_buffer=self.stderr_buffer,
                            turn_state=turn_state,
                        ):
                            if ev['kind'] == 'text':
                                emitted_output = True
                            if ev['kind'] == 'completed':
                                self.initialized = bool(turn_state['initialized'])
                                if turn_state.get('init_updates'):
                                    self.init_updates = dict(turn_state['init_updates'])
                                raw_usage = dict(turn_state.get('raw_usage') or {})
                                delta_usage = _delta_agy_usage(raw_usage, self.prev_usage if reused else None)
                                self.prev_usage = raw_usage
                                self.conversation_id = str(turn_state.get('conversation_id') or self.conversation_id)
                                self.last_used_at = time.monotonic()
                                updated_meta = dict(next_meta or {})
                                # 累计用量的差值只用于跨轮对照，不代表模型剩余容量。
                                updated_meta['last_input'] = delta_usage.get('input_tokens') if 'input_tokens' in raw_usage else None
                                update_runtime_info({'environment': {'previous_input_tokens': previous_input}})
                                updated_meta['last_reply_text'] = str(turn_state.get('final_text') or '')
                                self.session_meta = updated_meta
                                turn_cleanup.finished = True
                                yield {
                                    'kind': 'completed',
                                    'usage': delta_usage,
                                    'conversation_id': self.conversation_id,
                                }
                                return
                            yield ev
                    # stdout EOF before result event
                    stderr_all = '\n'.join(
                        str(x) for x in self.stderr_buffer if str(x or '').strip()
                    )
                    detail = extract_error_line(stderr_all)
                    raise _AgyTransportDisconnectError(
                        detail or 'AGY 未收到完整回复，请检查登录、额度和网络',
                        stderr_detail=stderr_all,
                    )
                except TimeoutError as exc:
                    await self.close()
                    raise AntigravityError('AGY 回复超时，请稍后重试') from exc
                except AntigravityError as exc:
                    await self.close()
                    if (
                        attempt == 0
                        and not reused
                        and not emitted_output
                        and _is_transient_start_failure(exc)
                    ):
                        log.warning('AGY 会话创建失败，准备重试：%s', model_error_log_detail(exc))
                        await asyncio.sleep(2.5)
                        continue
                    if (
                        attempt == 0
                        and reused
                        and not emitted_output
                        and _is_reused_disconnect_error(exc)
                    ):
                        log.warning('AGY 热会话复用前连接中断，准备冷启动重连：%s', model_error_log_detail(exc))
                        was_reused_retry = True
                        continue
                    raise
                except Exception as exc:
                    await self.close()
                    if isinstance(exc, (BrokenPipeError, OSError)):
                        if attempt == 0 and reused and not emitted_output:
                            log.warning('AGY 热会话管道断开，准备冷启动重连：%s', model_error_log_detail(exc))
                            was_reused_retry = True
                            continue
                        raise AntigravityError('AGY 进程连接意外断开，请重试') from exc
                    raise
                finally:
                    if not turn_state.get('completed'):
                        await self.close()


class _AgySessionPool:
    """按逻辑会话键维护常驻 AGY CLI worker，淘汰最久未用的会话。"""

    def __init__(self, max_workers: int = _SESSION_POOL_MAX_WORKERS):
        self._max_workers = max(1, int(max_workers))
        self._workers: dict[str, _AgySessionWorker] = {}

    async def stream_turn(
        self,
        session_key: str,
        *,
        binary: str,
        model: str,
        prompt: str,
        workspace: Path,
        timeout: str,
        effort: str | None = None,
        resolve_turn: Callable[[dict | None], tuple[str, list[str], bool, dict]] | None = None,
        on_turn_resolved: Callable[[str, list[str], bool, dict], Awaitable[None] | None] | None = None,
        idle_ttl_seconds: float = _DEFAULT_SESSION_IDLE_TTL_SECONDS,
        priority: int | None = None,
    ) -> AsyncIterator[dict]:
        command = tuple(build_chat_command(binary, model, timeout, agent=AGENT_NAME, effort=effort))
        cwd = str(workspace)
        env = _cli_env()
        worker = self._workers.get(session_key)
        if worker is not None and not worker.matches_runtime(command, cwd):
            await worker.close()
            self._workers.pop(session_key, None)
            worker = None
        if worker is None:
            while len(self._workers) >= self._max_workers:
                oldest_key = min(
                    self._workers,
                    key=lambda k: self._workers[k].last_used_at,
                )
                old_worker = self._workers.pop(oldest_key)
                await old_worker.close()
            worker = _AgySessionWorker(command, cwd, env)
            self._workers[session_key] = worker

        async with contextlib.aclosing(worker.stream_turn(
            model=model,
            prompt=prompt,
            workspace=workspace,
            timeout=timeout,
            effort=effort,
            resolve_turn=resolve_turn,
            on_turn_resolved=on_turn_resolved,
            idle_ttl_seconds=idle_ttl_seconds,
            priority=priority,
        )) as source:
            async for event in source:
                yield event

    async def close_all(self) -> None:
        workers = list(self._workers.values())
        self._workers.clear()
        for worker in workers:
            with contextlib.suppress(Exception):
                await worker.close()


_SESSION_POOL = _AgySessionPool()


async def close_antigravity_sessions(session_key: str | None = None) -> None:
    """关闭指定会话；服务退出时才关闭全池。"""
    if session_key is None:
        await _SESSION_POOL.close_all()
    elif worker := _SESSION_POOL._workers.pop(session_key, None):
        await worker.close()


async def stream_chat(
    binary,
    prompt,
    model,
    workspace=CHAT_WORKSPACE,
    timeout='10m',
    *,
    image_paths=(),
    audio_paths=(),
    effort=None,
    session_key: str | None = None,
    resolve_turn: Callable[[dict | None], tuple[str, list[str], bool, dict]] | None = None,
    on_turn_resolved: Callable[[str, list[str], bool, dict], Awaitable[None] | None] | None = None,
    idle_ttl_seconds: float = _DEFAULT_SESSION_IDLE_TTL_SECONDS,
    priority: int | None = None,
):
    """Stage attachments in the sole read-allowed directory for this turn."""
    from config import antigravity_model_supports_audio

    audio_paths = audio_paths if antigravity_model_supports_audio(model) else ()
    workspace = Path(workspace)
    images_directory = workspace / 'images'
    require_chat_permissions()
    prepare_chat_workspace(workspace, vision=bool(image_paths or audio_paths))
    if not image_paths and not audio_paths:
        if session_key:
            async with contextlib.aclosing(_SESSION_POOL.stream_turn(
                session_key,
                binary=binary,
                model=model,
                prompt=prompt,
                workspace=workspace,
                timeout=timeout,
                effort=effort,
                resolve_turn=resolve_turn,
                on_turn_resolved=on_turn_resolved,
                idle_ttl_seconds=idle_ttl_seconds,
                priority=priority,
            )) as source:
                async for event in source:
                    yield event
            return
        async for event in _stream_with_start_retry(
            lambda: _stream_chat(binary, prompt, model, workspace, timeout, effort=effort, priority=priority)):
            yield event
        return
    images_directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='turn-', dir=images_directory) as directory:
        staged = []
        for index, path in enumerate(image_paths, 1):
            source = Path(path)
            target = Path(directory) / f'image-{index}{source.suffix.lower()}'
            target = _stage_image(source, target)
            staged.append(str(target.resolve()))
        attachment_list = '\n'.join(f'图片{index}：{path}' for index, path in enumerate(staged, 1))
        for index, path in enumerate(audio_paths, 1):
            source = Path(path)
            target = Path(directory) / f'audio-{index}{source.suffix.lower()}'
            shutil.copyfile(source, target)
            staged.append(str(target.resolve()))
            attachment_list += f'\n音频{index}：{target.resolve()}'
        attachment_header = (
            'The user supplied these image/audio attachments. '
            'Use view_file to inspect these attachments before answering; do not read other files. '
            'Listen to the original audio, including tone and non-speech sounds; transcription is only a reference. '
            'Do not include internal file paths or file links in your reply.\n'
            + attachment_list
        )
        if prompt.startswith('[System Instruction]\n'):
            prompt = '[System Instruction]\n' + attachment_header + '\n\n' + prompt[len('[System Instruction]\n'):]
        else:
            prompt = '[System Instruction]\n' + attachment_header + '\n\n' + prompt
        async for event in _stream_with_start_retry(
            lambda: _stream_chat(binary, prompt, model, workspace, timeout,
                                 agent=VISION_AGENT_NAME, attachment_paths=tuple(staged), effort=effort, priority=priority)):
            yield event


async def _stream_chat(binary, prompt, model, workspace, timeout, *, agent=AGENT_NAME, attachment_paths=(), effort=None, priority: int | None = None):
    """Yield visible deltas and usage; never recover replies from private databases."""
    from generation_control import own_process, terminate_process_tree

    async with _requests.hold(priority):
        image_manifest = Path(workspace) / '.agents/image-input.json'
        process = None
        stderr_task = None
        stderr_buffer: list[str] = []
        turn_state = {'initialized': False, 'completed': False, 'final_text': ''}
        try:
            if attachment_paths:
                image_manifest.write_text(json.dumps(attachment_paths, ensure_ascii=False), encoding='utf-8')
            from system_logs import record_cli_prompt
            await record_cli_prompt(prompt, instructions_file=Path(workspace) / '.agents' / 'agents' / f'{agent}.md')
            process = own_process(await asyncio.create_subprocess_exec(
                *build_chat_command(binary, model, timeout, agent=agent, effort=effort), cwd=str(workspace),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=8 * 1024 * 1024,
                env=_cli_env(), **_process_options(),
            ))
            stderr_task = asyncio.create_task(_read_stderr(process.stderr, stderr_buffer))
            async with asyncio.timeout(_timeout_seconds(timeout) + 30):
                payload = {'event': 'user', 'message': {'content': prompt}}
                try:
                    process.stdin.write((json.dumps(payload, ensure_ascii=False) + '\n').encode('utf-8'))
                    await process.stdin.drain()
                    process.stdin.close()
                    await process.stdin.wait_closed()
                    async for ev in _consume_agy_turn_events(
                        process,
                        workspace=workspace,
                        agent=agent,
                        attachment_paths=attachment_paths,
                        stderr_buffer=stderr_buffer,
                        turn_state=turn_state,
                    ):
                        yield ev
                    if turn_state.get('completed'):
                        return
                except (BrokenPipeError, OSError):
                    pass
                await process.wait()
                stderr = await stderr_task
                if process.returncode or not turn_state.get('completed') or not turn_state.get('final_text'):
                    detail = extract_error_line(stderr)
                    raise AntigravityError(
                        detail or 'AGY 未收到完整回复，请检查登录、额度和网络'
                    )
        except TimeoutError as exc:
            raise AntigravityError('AGY 回复超时，请稍后重试') from exc
        finally:
            try:
                if process is not None:
                    await terminate_process_tree(process)
            finally:
                if attachment_paths:
                    image_manifest.unlink(missing_ok=True)
                if stderr_task is not None:
                    if not stderr_task.done():
                        stderr_task.cancel()
                    await asyncio.gather(stderr_task, return_exceptions=True)
