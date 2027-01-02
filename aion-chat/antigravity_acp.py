"""AGY ACP 聊天线路：文字和原图可续用热会话，原声用一次性会话。"""

import asyncio
import base64
from contextlib import AsyncExitStack, aclosing, suppress
import json
import mimetypes
import os
from pathlib import Path
import shutil
import tempfile
import time

import antigravity_cli as agy
from acp_stdio import AcpProtocolError, StdioRpc, image_label
from generation_control import terminate_process_tree
from system_logs import record_cli_prompt


_MAX_SESSIONS = 4
_IDLE_TTL = 30 * 60
_HANDSHAKE_TIMEOUT = 30
_MAX_AUDIO_READ_FAILURES = 2
COLD_START_RETRY_DELAY = 2.0
_COLD_START_CATALOG_ERROR = "ACP 冷启动拉取模型列表失败（网络波动），请稍后重试"
MAX_MEDIA_BYTES = 20 * 1024 * 1024
_VIDEO_EXT_MIME = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}
# AGY 1.5 / 1.6 的无工具陪伴 agent 仍会公布这些内置斜杠命令（1.6.3 起多了上下文压缩 compact）。
# 斜杠命令只由客户端发起，小家从不发送；默认编码 agent 会公布约 20 个，仍能据此区分。
_COMPANION_COMMANDS = {"plan", "grill-me", "learn", "usage", "compact"}
_STRIPPED_ENV_KEYS = frozenset({
    "AIONSHOME_302_API_KEY", "AIONSHOME_DTMAAS_API_KEY",
    "DEEPSEEK_API_KEY", "MINIMAX_API_KEY", "DTMAAS_API_KEY",
    "OPENAI_API_KEY", "CODEX_API_KEY",
})


def chat_workspace() -> Path:
    """常规 ACP 陪伴工作目录：始终落在仓库与真实数据目录之外，防止 AGY 扫描 Git 根目录或接触 data/。"""
    import config
    repo_root = config.BASE_DIR.parent.resolve()
    live_data = config.LIVE_DATA_DIR.resolve()
    if config._is_test_process():
        candidate = (Path(config.DATA_DIR) / "antigravity-acp").resolve()
        if not candidate.is_relative_to(repo_root) and not candidate.is_relative_to(live_data):
            return candidate
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) / "AionsHome" if local else Path.home() / ".aionshome"
    return (base / "antigravity-acp").resolve()


def _acp_env() -> dict:
    return {k: v for k, v in agy._cli_env().items() if k.upper() not in _STRIPPED_ENV_KEYS}


def _video_mime_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _VIDEO_EXT_MIME:
        return _VIDEO_EXT_MIME[suffix]
    return mimetypes.guess_type(path.name)[0] or "video/mp4"


def _read_media_bytes(path: Path, *, label: str) -> bytes:
    if path.stat().st_size > MAX_MEDIA_BYTES:
        raise agy.AntigravityError(f"{label}超过 ACP 20MB 上限，请压缩后再发送")
    raw = path.read_bytes()
    if len(raw) > MAX_MEDIA_BYTES:
        raise agy.AntigravityError(f"{label}超过 ACP 20MB 上限，请压缩后再发送")
    return raw


class _ColdStartModelCatalogError(agy.AntigravityError):
    """ACP 冷启动未拉到上游模型列表，等待后可重开一次进程重试。"""


def _inspect_model_catalog(new_result) -> str:
    """检查 session/new 返回的模型目录状态：'empty' / 'populated' / 'unknown'。"""
    if not isinstance(new_result, dict):
        return "unknown"
    options = new_result.get("configOptions")
    if not isinstance(options, list):
        options = []
    models_block = new_result.get("models")
    available_models = (
        models_block.get("availableModels")
        if isinstance(models_block, dict) and isinstance(models_block.get("availableModels"), list)
        else None
    )
    model_opt = next((o for o in options if isinstance(o, dict) and o.get("id") == "model"), None)
    model_choices = (
        model_opt.get("options")
        if isinstance(model_opt, dict) and isinstance(model_opt.get("options"), list)
        else None
    )
    if (
        (available_models is not None and len(available_models) == 0)
        or model_opt is None
        or (model_choices is not None and len(model_choices) == 0)
    ):
        return "empty"
    if (
        (available_models is not None and len(available_models) > 0)
        or (model_choices is not None and len(model_choices) > 0)
    ):
        return "populated"
    return "unknown"


def _stage_audio(stack, workspace, paths):
    """沿用 AGY 附件钩子，只允许读本轮一次性目录里的副本。"""
    inputs = workspace / "images"
    inputs.mkdir(parents=True, exist_ok=True)
    directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="turn-", dir=inputs)))
    staged = []
    for index, filename in enumerate(paths, 1):
        source = Path(filename)
        target = directory / f"audio-{index}{source.suffix.lower()}"
        shutil.copyfile(source, target)
        staged.append(target.resolve())
    manifest = workspace / ".agents" / "image-input.json"
    manifest.parent.mkdir(exist_ok=True)
    stack.callback(manifest.unlink, missing_ok=True)
    manifest.write_text(json.dumps([str(path) for path in staged], ensure_ascii=False), encoding="utf-8")
    return tuple(staged)


def _audio_failure_reason(update):
    """只提取可公开的错误类别，避免把原始路径、附件或工具返回内容写进日志。"""
    diagnostics = []
    output = update.get("rawOutput")
    if isinstance(output, str):
        diagnostics.append(output[:1000])
    elif isinstance(output, dict):
        error = output.get("error")
        for source in (output, error if isinstance(error, dict) else {}):
            for key in ("code", "error", "errorCode", "message", "errorMessage", "detail"):
                value = source.get(key)
                if isinstance(value, (str, int)):
                    diagnostics.append(str(value)[:1000])
    content = update.get("content")
    if isinstance(content, list):
        for item in content[:4]:
            part = item.get("content") if isinstance(item, dict) else None
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                diagnostics.append(part["text"][:1000])
    text = " ".join(diagnostics).lower()
    for keywords, label in (
        (("permission denied", "access denied", "eacces", "unauthorized", "not allowed", "权限"), "读取权限被拒绝"),
        (("no such file", "file not found", "enoent", "cannot find", "文件不存在"), "录音文件未找到"),
        (("unsupported", "decode", "mime type", "invalid audio", "格式不支持", "解码"), "音频格式或解码失败"),
        (("deadline exceeded", "timeout", "timed out", "超时"), "附件读取超时"),
        (("rate limit", "resource exhausted", "限流"), "读取服务限流"),
    ):
        if any(keyword in text for keyword in keywords):
            return label
    return "AGY 未提供可识别的失败原因"


class _Session:
    def __init__(self, process, workspace, audio_paths=()):
        self.process = process
        self.rpc = StdioRpc(process)
        self.stderr = asyncio.create_task(agy._read_stderr(process.stderr))
        self.session_id = None
        self.commands = {}
        self.last_used = time.monotonic()
        self.state = None
        self.accepts_images = False
        self.supports_embedded_context = False
        self.image_paths: tuple[str, ...] = ()
        self.video_paths: tuple[str, ...] = ()
        self.workspace = workspace
        self.audio_paths = {agy._resolve_agent_path(path, workspace) for path in audio_paths}
        self.audio_calls: dict[str, str] = {}
        self.audio_read: set[str] = set()
        self.audio_failures: dict[str, tuple[str, str]] = {}

    def _audio_error(self, path=None):
        failed = [reason for file, reason in self.audio_failures.values()
                  if file not in self.audio_read and (path is None or path == file)]
        if not failed:
            return agy.AntigravityError("ACP 没有完成原声读取，请重试或切回普通 AGY")
        return agy.AntigravityError(f"ACP 原声读取失败（{failed[-1]}），请重试或切回普通 AGY")

    def _check_audio_read(self, update):
        call_id = update.get("toolCallId")
        raw = update.get("rawInput")
        name = update.get("toolName") or update.get("name")
        if not isinstance(call_id, str) or not call_id or name not in (None, "read_file", "view_file"):
            raise agy.AntigravityError("ACP 只允许读取本轮语音附件，已停止")
        allowed_path = self.audio_calls.get(call_id)
        if raw is not None:
            path = (raw.get("Path") or raw.get("AbsolutePath")) if isinstance(raw, dict) else None
            resolved = agy._resolve_agent_path(path, self.workspace) if isinstance(path, str) and path else None
            if resolved not in self.audio_paths or (allowed_path is not None and resolved != allowed_path):
                raise agy.AntigravityError("ACP 只允许读取本轮语音附件，已停止")
            allowed_path = resolved
            self.audio_calls[call_id] = resolved
        if allowed_path is None:
            raise agy.AntigravityError("ACP 无法确认语音附件读取范围，已停止")
        if update.get("status") == "failed":
            # 一次失败不立刻切断，让 AGY 有机会在同一轮补一次；不重发模型请求。
            self.audio_failures[call_id] = (allowed_path, _audio_failure_reason(update))
            if allowed_path not in self.audio_read and sum(
                file == allowed_path for file, _ in self.audio_failures.values()
            ) >= _MAX_AUDIO_READ_FAILURES:
                raise self._audio_error(allowed_path)
        if update.get("status") == "completed":
            self.audio_read.add(allowed_path)

    async def close(self):
        self.state = None
        with suppress(OSError):
            self.process.stdin.close()
        try:
            await terminate_process_tree(self.process)
        finally:
            self.stderr.cancel()
            await asyncio.gather(self.stderr, return_exceptions=True)

    async def _read(self):
        try:
            message = await self.rpc.read()
        except AcpProtocolError as error:
            raise agy.AntigravityError(str(error)) from error
        method = message.get("method")
        if method and "id" in message:
            if method == "session/request_permission":
                await self.rpc.send(id=message["id"], result={"outcome": {"outcome": "cancelled"}})
                if not self.audio_paths:
                    raise agy.AntigravityError("ACP 文字与图片轮不允许原生工具或权限请求，已停止")
            else:
                await self.rpc.send(id=message["id"], error={"code": -32601, "message": "Unsupported method"})
            return {}, {}
        if method == "session/update":
            params = message["params"]
            session_id = params["sessionId"]
            update = params["update"]
            kind = update.get("sessionUpdate")
            if self.session_id is not None and session_id != self.session_id:
                return {}, {}
            if kind in {"tool_call", "tool_call_update"}:
                if not self.audio_paths:
                    raise agy.AntigravityError("ACP 文字与图片轮不允许原生工具，已停止")
                self._check_audio_read(update)
            if kind == "available_commands_update":
                commands = {command["name"] for command in update["availableCommands"]}
                # 原声专用 agent 在 AGY 1.5.20 会公布更多斜杠菜单，它们不是已授权工具。
                # 本轮工具权限仍由附件钩子、权限请求取消和上面的逐文件校验共同限制。
                if not self.audio_paths and commands - _COMPANION_COMMANDS:
                    raise agy.AntigravityError("ACP 未确认无工具陪伴模式，已停止")
                self.commands[session_id] = commands
            return {}, update if session_id == self.session_id else {}
        return ({} if method else message), {}

    @staticmethod
    def _result(message):
        if "error" in message:
            error = message["error"]
            code = error.get("code")
            detail = error.get("message") or ""
            suffix = f"：{detail}" if detail else ""
            raise agy.AntigravityError(f"ACP 请求失败（{code}）{suffix}，请检查模型、登录、额度或网络")
        return message["result"]

    async def _rpc(self, method, params):
        request_id = await self.rpc.request(method, params)
        while True:
            message, _ = await self._read()
            if message.get("id") == request_id:
                return self._result(message)

    async def configure(self, workspace, model, effort, *, has_videos=False):
        init = await self._rpc("initialize", {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "AionsHome", "version": "1"},
        })
        if init.get("protocolVersion") != 1:
            raise agy.AntigravityError("ACP 协议版本不兼容")
        prompt_caps = init.get("agentCapabilities", {}).get("promptCapabilities", {}) or {}
        self.accepts_images = prompt_caps.get("image") is True
        self.supports_embedded_context = prompt_caps.get("embeddedContext") is True
        if has_videos and not self.supports_embedded_context:
            raise agy.AntigravityError("当前 ACP 服务不支持视频附件，请升级 agy CLI 至 1.5.27 及以上")
        result = await self._rpc("session/new", {"cwd": str(workspace), "mcpServers": []})
        self.session_id = result["sessionId"]
        catalog_state = _inspect_model_catalog(result)
        if catalog_state == "empty":
            raise _ColdStartModelCatalogError(_COLD_START_CATALOG_ERROR)
        options = result["configOptions"]
        for key, desired in (("model", model), ("thought_level", effort)):
            if desired is None:
                continue
            option = next((option for option in options if option["id"] == key), {})
            if option.get("currentValue") != desired:
                choices = {item.get("value") for item in option.get("options", ()) if isinstance(item, dict)}
                if key == "thought_level" and choices and desired not in choices:
                    names = "、".join(level for level in ("low", "medium", "high", "xhigh", "max") if level in choices)
                    raise agy.AntigravityError(f"当前模型不支持所选思考档位，可用：{names or '请查看 AGY 配置'}")
                try:
                    reply = await self._rpc("session/set_config_option", {
                        "sessionId": self.session_id, "configId": key, "value": desired,
                    })
                except agy.AntigravityError as exc:
                    if key == "model" and catalog_state != "populated" and "unknown model id" in str(exc).lower():
                        raise _ColdStartModelCatalogError(_COLD_START_CATALOG_ERROR) from exc
                    raise
                options = reply["configOptions"]
        selected = {option["id"]: option.get("currentValue") for option in options}
        if selected.get("model") != model or (effort is not None and selected.get("thought_level") != effort):
            raise agy.AntigravityError("ACP 未确认所选模型或思考档位")
        while self.session_id not in self.commands:
            await self._read()

    async def reply(self, prompt, timeout, image_paths=(), video_paths=()):
        if image_paths and not self.accepts_images:
            raise agy.AntigravityError("当前 AGY ACP 不支持原图，请改用普通 AGY 识图")
        if video_paths and not self.supports_embedded_context:
            raise agy.AntigravityError("当前 ACP 服务不支持视频附件，请升级 agy CLI 至 1.5.27 及以上")
        blocks = [{"type": "text", "text": prompt}]
        for filename in image_paths:
            path = Path(filename)
            blocks.extend((
                {"type": "text", "text": f"附件：{image_label(filename)}"},
                {"type": "image", "mimeType": mimetypes.guess_type(path.name)[0],
                 "data": base64.b64encode(path.read_bytes()).decode("ascii")},
            ))
        for filename in video_paths:
            path = Path(filename)
            raw = _read_media_bytes(path, label="视频附件")
            blocks.append({
                "type": "resource",
                "resource": {
                    "uri": path.resolve().as_uri(),
                    "mimeType": _video_mime_type(path),
                    "blob": base64.b64encode(raw).decode("ascii"),
                },
            })
        deadline = asyncio.get_running_loop().time() + timeout
        async with asyncio.timeout_at(deadline):
            request_id = await self.rpc.request("session/prompt", {
                "sessionId": self.session_id, "prompt": blocks,
            })
        text = []
        waiting_for_audio = []
        while True:
            async with asyncio.timeout_at(deadline):
                message, update = await self._read()
            if message.get("id") == request_id:
                if self.audio_paths != self.audio_read and (self.audio_failures or "result" in message):
                    raise self._audio_error()
                result = self._result(message)
                if result.get("stopReason") != "end_turn" or not "".join(text).strip():
                    raise agy.AntigravityError("ACP 没有返回完整正文")
                if waiting_for_audio:
                    yield "text", "".join(waiting_for_audio)
                yield "done", ("".join(text), result.get("usage") or {})
                return
            kind = update.get("sessionUpdate")
            # 工具回执的 content 是列表，且已在 _read 中校验，不能当成聊天正文。
            if kind not in ("agent_message_chunk", "agent_thought_chunk"):
                continue
            content = update.get("content")
            if not isinstance(content, dict) or content.get("type") != "text":
                continue
            part = content.get("text")
            if not isinstance(part, str) or not part:
                continue
            if kind == "agent_thought_chunk":
                yield "thought", part
                continue
            text.append(part)
            if self.audio_paths == self.audio_read:
                yield "text", "".join(waiting_for_audio) + part
                waiting_for_audio.clear()
            else:
                waiting_for_audio.append(part)


_sessions: dict[str, _Session] = {}


async def close_sessions(scope=None):
    if scope is not None:
        session = _sessions.pop(scope, None)
        if session is not None:
            await session.close()
        return
    sessions = list(_sessions.values())
    _sessions.clear()
    await asyncio.gather(*(session.close() for session in sessions), return_exceptions=True)


async def stream(prompt, model, effort, *, timeout, scope=None, resolve_turn=None, priority=None, image_paths=(), audio_paths=(), video_paths=()):
    """持久会话沿用 AGY 的优先级队列；未完成时销毁，不自动重放。"""
    binary = agy.find_binary()
    if not binary:
        raise agy.AntigravityError("未找到 agy CLI")
    agy.require_chat_permissions()
    async with agy._requests.hold(priority), AsyncExitStack() as stack:
        agent = agy.AGENT_NAME
        staged_audio = ()
        workspace = chat_workspace()
        if audio_paths:
            scope, resolve_turn = None, None
            agent = agy.VISION_AGENT_NAME
            # AGY 会尝试识别工作区的 Git 根目录。原声临时会话不应落在小家仓库内。
            workspace = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="aionshome-acp-audio-")))
            workspace = agy.prepare_chat_workspace(workspace, vision=True).resolve()
            staged_audio = _stage_audio(stack, workspace, audio_paths)
            header = ("请先用 read_file 或 view_file 读取下列本轮语音，听原音中的说话和非语音声音；"
                      "转写仅供参考。只读取列出的文件，回复不要提及文件路径。\n"
                      + "\n".join(f"音频{i}：{path.as_posix()}" for i, path in enumerate(staged_audio, 1)))
            prompt = "[System Instruction]\n" + header + "\n\n" + prompt.removeprefix("[System Instruction]\n")
        else:
            workspace = agy.prepare_chat_workspace(workspace).resolve()
        now = time.monotonic()
        for key, cached in tuple(_sessions.items()):
            if cached.process.returncode is not None or now - cached.last_used >= _IDLE_TTL:
                del _sessions[key]
                await cached.close()
        session = _sessions.pop(scope, None) if scope else None
        completed = False
        try:
            stats = {"full_prompt_chars": len(prompt), "sent_prompt_chars": len(prompt)}
            if staged_audio:
                stats["cache_miss_reason"] = "本轮读取原声"
            reuse = False
            # ACP 会话仍保有先前传过的原图和视频；离开上下文时不能继续使用旧会话。
            image_expired = bool(session and set(session.image_paths).difference(image_paths))
            video_expired = bool(session and set(session.video_paths).difference(video_paths))
            if resolve_turn:
                prompt, _, reuse, stats = resolve_turn(
                    session.state if session and not image_expired and not video_expired else None
                )
                if image_expired:
                    stats = {**stats, "cache_miss_reason": "图片已离开上下文"}
                elif video_expired:
                    stats = {**stats, "cache_miss_reason": "视频已离开上下文"}
            if not reuse and session:
                await session.close()
                session = None
            already_sent = set(session.image_paths) if reuse else set()
            outgoing_images = tuple(path for path in image_paths if path not in already_sent)
            already_sent_videos = set(session.video_paths) if reuse else set()
            outgoing_videos = tuple(path for path in video_paths if path not in already_sent_videos)
            await record_cli_prompt(prompt, instructions_file=workspace / ".agents" / "agents" / f"{agent}.md")
            yield "session", (reuse, stats)
            if session is None:
                for attempt in range(2):
                    process = await asyncio.create_subprocess_exec(
                        binary, "acp", "--stdio", "--agent", agent,
                        "--include-default-customizations=false", cwd=workspace, env=_acp_env(),
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE, limit=8 * 1024 * 1024, **agy._process_options(),
                    )
                    session = _Session(process, workspace, staged_audio)
                    try:
                        async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
                            await session.configure(workspace, model, effort, has_videos=bool(outgoing_videos))
                        break
                    except _ColdStartModelCatalogError:
                        await session.close()
                        session = None
                        if attempt == 0:
                            await asyncio.sleep(COLD_START_RETRY_DELAY)
                            continue
                        raise
            async with aclosing(session.reply(prompt, timeout, outgoing_images, outgoing_videos)) as events:
                async for kind, data in events:
                    if kind == "done":
                        reply, usage = data
                        if scope and resolve_turn:
                            if len(_sessions) >= _MAX_SESSIONS:
                                oldest = min(_sessions, key=lambda key: _sessions[key].last_used)
                                await _sessions.pop(oldest).close()
                            session.state = {**stats, "last_reply_text": reply}
                            session.image_paths = tuple(image_paths)
                            session.video_paths = tuple(video_paths)
                            session.last_used = time.monotonic()
                            _sessions[scope] = session
                            completed = True
                        yield "usage", usage
                    else:
                        yield kind, data
        except TimeoutError as error:
            raise agy.AntigravityError("ACP 握手或回复超时") from error
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise agy.AntigravityError("ACP 响应格式不兼容") from error
        finally:
            if session is not None and not completed:
                await session.close()
