"""小家的 Kiro CLI V3 文字与图片 ACP 适配器，不开放编码工具。"""

import asyncio
import base64
from contextlib import aclosing, suppress
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from acp_stdio import AcpProtocolError, StdioRpc, image_label
from generation_control import terminate_process_tree


_MODE = "aionshome-chat"
_MAX_IDLE = 4
_IDLE_SECONDS = 30 * 60
_MAX_TURN_IMAGE_BYTES = 20 * 1024 * 1024
_IMAGE_REJECTION = re.compile(
    r"\b(?:does not support (?:images?|vision)|(?:image input|image content|images?) (?:is |are )?not supported"
    r"|unsupported image format|invalid image format)\b",
    re.IGNORECASE,
)
_PROFILE = {
    "name": _MODE,
    "description": "小家陪伴聊天",
    "prompt": "你在小家里陪用户聊天，不是编程代理。按小家提供的人设和对话上下文自然回复，不调用工具。",
    "tools": [],
    "excludedTools": ["*"],
    "includeMcpJson": False,
    "includePowers": False,
    "mcpServers": {},
    "resources": [],
    "hooks": [],
}


class KiroImageUnsupported(AcpProtocolError):
    """本轮尚未输出，且已明确无法发送原图，可以交给哨兵。"""


def _image_blocks(image_paths):
    # 限制单轮原图总量，避免把大量历史图片一次编码进 stdio。
    remaining = _MAX_TURN_IMAGE_BYTES
    blocks = []
    for filename in image_paths:
        path = Path(filename)
        mime = mimetypes.guess_type(path.name)[0] or ""
        if not mime.startswith("image/"):
            raise KiroImageUnsupported("Kiro 无法发送此图片格式")
        try:
            with path.open("rb") as source:
                data = source.read(remaining + 1)
        except OSError as error:
            raise AcpProtocolError("Kiro 未能读取聊天图片") from error
        remaining -= len(data)
        if remaining < 0:
            raise KiroImageUnsupported("本轮原图总量超过 Kiro 聊天发送上限")
        blocks.extend((
            {"type": "text", "text": f"附件：{image_label(filename)}"},
            {"type": "image", "mimeType": mime, "data": base64.b64encode(data).decode("ascii")},
        ))
    return blocks


def find_binary():
    binary = shutil.which("kiro-cli")
    if binary:
        return binary
    for env, suffix in (("LOCALAPPDATA", ("Programs", "Kiro-Cli")), ("LOCALAPPDATA", ("Kiro-Cli",)),
                        ("ProgramFiles", ("Kiro-Cli",))):
        root = os.environ.get(env)
        if root:
            candidate = Path(root).joinpath(*suffix, "kiro-cli.exe")
            if candidate.is_file():
                return str(candidate)
    if os.name == "nt":
        # 安装器会登记自定义路径；启动小家的进程可能还没继承新的 PATH。
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Kiro\CLI") as key:
                    folder, kind = winreg.QueryValueEx(key, "InstallPath")
                if kind == winreg.REG_EXPAND_SZ:
                    folder = winreg.ExpandEnvironmentStrings(folder)
                candidate = Path(folder) / "kiro-cli.exe"
                if candidate.is_absolute() and candidate.is_file():
                    return str(candidate)
            except (OSError, TypeError, ValueError):
                continue
    return None


def profile_home():
    local = os.environ.get("LOCALAPPDATA")
    return Path(local) / "AionsHome" / "Kiro" if local else Path.home() / ".aionshome-kiro"


def _environment():
    # 不把小家进程的其他服务密钥交给 CLI；登录交给专用 Kiro 用户目录。
    keys = {"path", "systemroot", "windir", "comspec", "pathext", "userprofile", "home", "appdata", "localappdata",
            "temp", "tmp", "programfiles", "programdata", "http_proxy", "https_proxy", "no_proxy", "all_proxy"}
    return {**{key: value for key, value in os.environ.items() if key.lower() in keys},
            "KIRO_HOME": str(profile_home())}


def _prepare(workspace):
    path = workspace / ".kiro" / "agents" / f"{_MODE}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_PROFILE, ensure_ascii=False), encoding="utf-8")


def _configuration(result, key):
    for item in result.get("configOptions") or ():
        if isinstance(item, dict) and item.get("id") == key:
            return item
    return {}


def _choice_available(option, value):
    return any(isinstance(item, dict) and item.get("value") == value for item in option.get("options", []))


def _mode_state(result):
    modes = result.get("modes") or {}
    option = _configuration(result, "mode")
    current = option.get("currentValue") or modes.get("currentModeId")
    possible = list(option.get("options") or ()) + list(modes.get("availableModes") or ())
    identities = {_MODE}
    for item in possible:
        if isinstance(item, dict) and item.get("name") == _MODE:
            value = item.get("value") or item.get("id")
            if isinstance(value, str) and value:
                identities.add(value)
    return current, identities


class _Session:
    def __init__(self, rpc):
        self.rpc = rpc
        self.id = None
        self.confirmed_mode = None
        self.configuration = {}
        self.accepts_images = False

    async def _read(self):
        message = await self.rpc.read()
        method = message.get("method")
        if method and "id" in message:
            if method == "session/request_permission":
                await self.rpc.send(id=message["id"], result={"outcome": {"outcome": "cancelled"}})
                raise AcpProtocolError("Kiro 聊天线路不允许工具操作，已停止")
            await self.rpc.send(id=message["id"], error={"code": -32601, "message": "Unsupported method"})
            return {}, {}
        if method in ("_kiro/customAgent/not_found", "_kiro/customAgent/config_error"):
            raise AcpProtocolError("Kiro 未加载小家纯聊天模式，已停止")
        if method == "session/update":
            params = message["params"]
            if self.id is None or params.get("sessionId") != self.id:
                return {}, {}
            update = params["update"]
            kind = update.get("sessionUpdate")
            if kind in ("tool_call", "tool_call_update"):
                raise AcpProtocolError("Kiro 聊天线路不允许工具操作，已停止")
            if kind == "current_mode_update" and self.confirmed_mode is not None:
                if update.get("currentModeId") != self.confirmed_mode:
                    raise AcpProtocolError("Kiro 已离开小家纯聊天模式，已停止")
            if kind == "config_option_update":
                mode = _configuration(update, "mode").get("currentValue")
                if mode and mode != self.confirmed_mode:
                    raise AcpProtocolError("Kiro 已离开小家纯聊天模式，已停止")
                self.configuration = update
            return {}, update
        return ({} if method else message), {}

    @staticmethod
    def _result(message):
        if "error" in message:
            code = (message.get("error") or {}).get("code")
            if code == -32000:
                raise AcpProtocolError("Kiro 需要登录，请先用小家的专用登录命令登录")
            label = str(code) if isinstance(code, int) else "未知错误"
            raise AcpProtocolError(f"Kiro 请求未完成（{label}），请检查登录、额度或网络")
        return message["result"]

    async def _call(self, method, params):
        ident = await self.rpc.request(method, params)
        while True:
            message, _ = await self._read()
            if message.get("id") == ident:
                return self._result(message)

    async def _set_choice(self, key, value, label):
        result = await self._call("session/set_config_option", {
            "sessionId": self.id, "configId": key, "value": value,
        })
        if _configuration(result, key).get("currentValue") != value:
            raise AcpProtocolError(f"Kiro 未确认{label} {value}，未发送聊天内容")
        self.configuration = result

    async def configure(self, workspace, model, effort):
        hello = await self._call("initialize", {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "AionsHome", "version": "1"},
        })
        if hello.get("protocolVersion") != 1:
            raise AcpProtocolError("Kiro 的 ACP 协议版本不兼容")
        self.accepts_images = hello.get("agentCapabilities", {}).get("promptCapabilities", {}).get("image") is True
        session = await self._call("session/new", {"cwd": str(workspace), "mcpServers": [],
                                                     "_meta": {"kiro": {"modeId": _MODE}}})
        self.id = session["sessionId"]
        current, approved = _mode_state(session)
        if current not in approved:
            raise AcpProtocolError("Kiro 未确认小家纯聊天模式，未发送聊天内容")
        self.confirmed_mode = current
        self.configuration = session
        # V3 可能先返回会话，再用通知告知账号实际可选的模型。
        while not (model_option := _configuration(self.configuration, "model")).get("currentValue"):
            await self._read()
        if not _choice_available(model_option, model):
            raise AcpProtocolError(f"当前 Kiro 账号不能选择 {model}，未发送聊天内容")
        if model_option["currentValue"] != model:
            await self._set_choice("model", model, "选中")
        if effort is None:
            return None
        option = _configuration(self.configuration, "effortLevel")
        if not _choice_available(option, effort):
            choices = [
                str(item.get("value") or "").strip()
                for item in (option.get("options") or ())
                if isinstance(item, dict) and item.get("value")
            ]
            avail = f"，当前可用：{'、'.join(choices)}" if choices else ""
            raise AcpProtocolError(f"Kiro 的 {model} 不支持推理强度 {effort}{avail}，未发送聊天内容")
        await self._set_choice("effortLevel", effort, "推理强度")
        return effort

    async def reply(self, prompt, image_paths=()):
        blocks = [{"type": "text", "text": prompt}]
        if image_paths:
            blocks.extend(await asyncio.to_thread(_image_blocks, image_paths))
        ident = await self.rpc.request("session/prompt", {"sessionId": self.id,
                                    "prompt": blocks})
        text_parts = []
        credits = None
        started_output = False
        while True:
            response, update = await self._read()
            if response.get("id") == ident:
                error = response.get("error") or {}
                if image_paths and not started_output and _IMAGE_REJECTION.search(str(error.get("message") or "")):
                    raise KiroImageUnsupported("Kiro 拒绝了本轮图片输入")
                result = self._result(response)
                reply = "".join(text_parts)
                if result.get("stopReason") != "end_turn" or not reply.strip():
                    raise AcpProtocolError("Kiro 没有返回完整正文")
                yield "done", (reply, _turn_metrics(result, credits))
                return
            if update.get("sessionUpdate") == "session_info_update":
                kiro = (update.get("_meta") or {}).get("kiro") or {}
                if kiro.get("kind") == "turn_completion":
                    credits = _turn_credits(kiro.get("promptTurnSummaries"))
                continue
            part = update.get("content") or {}
            if part.get("type") != "text" or not isinstance(part.get("text"), str):
                continue
            text = part["text"]
            if update.get("sessionUpdate") == "agent_message_chunk" and text:
                started_output = True
                text_parts.append(text)
                yield "text", text
            elif update.get("sessionUpdate") == "agent_thought_chunk" and text:
                started_output = True
                yield "thought", text


def _turn_credits(summaries):
    if not isinstance(summaries, list):
        return None
    credits = [entry.get("usage") for entry in summaries
               if isinstance(entry, dict) and entry.get("unit") == "credit"]
    if not credits or not all(type(value) in (int, float) and 0 <= value < math.inf for value in credits):
        return None
    total = sum(credits)
    return total if total < math.inf else None


def _turn_metrics(result, credits):
    # ACP 的实验性 usage 字段口径由供应商决定；只保留原始计数，不猜缓存分母。
    usage = result.get("usage")
    counts = {key: usage[key] for key in (
        "inputTokens", "outputTokens", "totalTokens", "thoughtTokens", "cachedReadTokens", "cachedWriteTokens",
    ) if isinstance(usage, dict) and type(usage.get(key)) is int and usage[key] >= 0}
    metrics = {"kiro_cache_tokens_reported": "cachedReadTokens" in counts}
    if counts:
        metrics["kiro_usage_tokens"] = counts
    if credits is not None:
        metrics["kiro_credits"] = credits
    return metrics


async def _drain_stderr(reader):
    while await reader.read(8192):
        pass


class _Worker:
    def __init__(self, model, effort):
        self.directory = tempfile.TemporaryDirectory(prefix="aionshome-kiro-")
        self.selection = (model, effort)
        self.process = self.stderr = self.session = self.expiry = None
        self.effective_effort = None
        self.state = None
        self.image_paths = ()

    async def start(self, binary):
        workspace = Path(self.directory.name).resolve()
        _prepare(workspace)
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        self.process = await asyncio.create_subprocess_exec(
            binary, "acp", "--agent-engine=v3", "--auth-method=cli", cwd=workspace, env=_environment(),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=8 * 1024 * 1024, **options,
        )
        self.stderr = asyncio.create_task(_drain_stderr(self.process.stderr))
        self.session = _Session(StdioRpc(self.process))
        async with asyncio.timeout(30):
            self.effective_effort = await self.session.configure(workspace, *self.selection)

    def cancel_expiry(self):
        if self.expiry is not None:
            self.expiry.cancel()
            self.expiry = None

    async def close(self):
        self.cancel_expiry()
        try:
            if self.process is not None:
                with suppress(OSError):
                    self.process.stdin.close()
                await terminate_process_tree(self.process)
        finally:
            if self.stderr is not None:
                self.stderr.cancel()
                await asyncio.gather(self.stderr, return_exceptions=True)
            self.directory.cleanup()


_idle = {}
_busy = set()
_closing = set()


def _close_soon(worker):
    worker.cancel_expiry()
    task = asyncio.create_task(worker.close())
    _closing.add(task)

    def finished(task):
        _closing.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            task.get_loop().call_exception_handler({"message": "Kiro 会话清理失败", "exception": error})

    task.add_done_callback(finished)


def _expire(scope, worker):
    if _idle.get(scope) is worker:
        del _idle[scope]
        _close_soon(worker)


def _keep(scope, worker):
    if len(_idle) >= _MAX_IDLE:
        _close_soon(_idle.pop(next(iter(_idle))))
    _idle[scope] = worker
    worker.expiry = asyncio.get_running_loop().call_later(_IDLE_SECONDS, _expire, scope, worker)


async def close_sessions():
    for worker in _idle.values():
        _close_soon(worker)
    _idle.clear()
    await asyncio.gather(*_closing, return_exceptions=True)


async def stream(prompt, *, model, effort=None, timeout=120, scope=None, resolve_turn=None, image_paths=()):
    """仅复用已完整结束且历史对齐的会话；失败或中止后不重放请求。"""
    if not resolve_turn:
        scope = None
    worker = None
    kept = False
    leased = bool(scope and scope not in _busy)
    reason = "concurrent_turn" if scope and not leased else "single_turn"
    if leased:
        _busy.add(scope)
        worker = _idle.pop(scope, None)
        if worker is not None:
            worker.cancel_expiry()
    try:
        if worker is not None and (worker.selection != (model, effort) or worker.process.returncode is not None):
            reason = "model_or_effort_changed" if worker.selection != (model, effort) else "process_exited"
            await worker.close()
            worker = None
        if worker is not None and set(worker.image_paths).difference(image_paths):
            # 旧会话里仍看得到已离开上下文的图，不能继续使用。
            reason = "images_left_context"
            await worker.close()
            worker = None
        stats = {"full_prompt_chars": len(prompt), "sent_prompt_chars": len(prompt), "cache_miss_reason": reason}
        reused = False
        if leased:
            prompt, _, reused, stats = resolve_turn(worker.state if worker else None)
            if reason != "single_turn" and worker is None:
                stats = {**stats, "cache_miss_reason": reason}
            if worker is not None and not reused:
                await worker.close()
                worker = None
        already_sent = set(worker.image_paths) if reused and worker else set()
        outgoing_images = tuple(path for path in image_paths if path not in already_sent)
        if worker is None:
            binary = find_binary()
            if not binary:
                raise AcpProtocolError("未找到 Kiro CLI，请先安装 Windows 原生版")
            worker = _Worker(model, effort)
            await worker.start(binary)
        if outgoing_images and not worker.session.accepts_images:
            raise KiroImageUnsupported("Kiro 未声明图片输入能力")
        yield "session", (reused, stats, prompt, outgoing_images)
        yield "model", model
        if worker.effective_effort is not None:
            yield "effort", worker.effective_effort
        deadline = asyncio.get_running_loop().time() + timeout
        async with aclosing(worker.session.reply(prompt, outgoing_images)) as reply:
            while True:
                async with asyncio.timeout_at(deadline):
                    event = await anext(reply, None)
                if event is None:
                    return
                kind, data = event
                if kind != "done":
                    yield event
                    continue
                reply_text, metrics = data
                if leased:
                    worker.state = {**stats, "last_reply_text": reply_text}
                    worker.image_paths = tuple(image_paths)
                    _keep(scope, worker)
                    kept = True
                yield "usage", metrics
                return
    except TimeoutError as error:
        raise AcpProtocolError("Kiro ACP 握手或回复超时") from error
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise AcpProtocolError("Kiro ACP 响应格式不兼容") from error
    finally:
        try:
            if worker is not None and not kept:
                await worker.close()
        finally:
            if leased:
                _busy.discard(scope)
