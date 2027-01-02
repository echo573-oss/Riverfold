"""
AI 模型调用：硅基流动 / Gemini 流式 + 多模态消息构建
"""

from urllib.parse import urlsplit

import json, base64, hashlib, mimetypes, asyncio, shutil, subprocess, os, re, time, uuid
import logging
import native_working_memory
import vertex_cache_diagnostics
from functools import lru_cache
from contextlib import aclosing, nullcontext
from pathlib import Path

log = logging.getLogger(__name__)

from generation_control import own_stream, own_process
from system_logs import (
    build_tool_execution,
    get_cli_version,
    is_private_model_call,
    logged_ai_call,
    record_cli_prompt,
    record_generation_params,
    record_runtime_info,
    record_sent_messages,
    record_tool_execution,
    update_runtime_info,
)
from context_blocks import (
    CACHE_LAYOUT_TAIL_ANCHOR,
    CTX_EXTERNAL,
    CTX_MEMORY,
    CTX_RUNTIME,
    CTX_TRANSCRIPT,
    DATA_KINDS,
    DATA_NOTICE,
    INSTRUCTION_KINDS,
    STATE_KINDS,
    STATE_NOTICE,
    _split_trailing_tool_turn,
    apply_prompt_cache_layout,
    context_kind,
    context_message,
    is_data_message,
    split_context_messages,
    timeline_turn_fingerprint,
)

import httpx
import tempfile

from http_pool import acquire_http_client

from work_review_media import ReviewAttachment
from config import get_key, MODELS, UPLOADS_DIR, ALBUM_IMAGES_DIR, CODEX_UPLOADS_DIR, SCREENSHOTS_DIR, SETTINGS, get_sentinel_config, DATA_DIR, resolve_model_key, is_model_deprecated, get_siwc_base_url, normalize_codex_verbosity
from codex_app_server import (
    CodexAppServerEvent,
    build_codex_app_server_command,
    stream_codex_app_server,
)
from codex_chat_profile import prepare_chat_model_catalog, supports_turn_effort
import antigravity_cli
import antigravity_acp
import kiro_acp
from acp_stdio import AcpProtocolError, image_label
from config import antigravity_model_supports_audio, window_effort, window_effort_explicit
from reasoning_effort import (
    get_model_effort_capability,
    normalize_effort_token,
    validate_effort_for_model,
)
from memory_observability import note_session_recall
from session_cache_helpers import (
    RECALLED_MEMORY_DEDUP_WINDOW_TURNS,
    RECALLED_MEMORY_MAX_RECORDS,
    recalled_memory_in_cooldown,
    RECALLED_MEMORIES_HEADER,
    current_turn_messages,
    dedup_recalled_memory_block,
    extract_carried_memories,
    has_media_in_current_turn,
    merge_session_recalled_memories,
    normalize_device_context_for_dedup,
)
from config import VERTEX_CREDENTIALS_PATH
from vertex_route import VERTEX_US_HOST, load_vertex_credentials, vertex_endpoint, vertex_us_project
from stream_safety import StreamActivity, describe_stream_error

# CLI 状态前缀：yield 此前缀的 chunk 会被 _bg_generate 拦截为状态事件，不送入 TTS 和正文
CLI_STATUS_PREFIX = "\x00CLI_STATUS:"
_ANTIGRAVITY_DEFAULT_PRINT_TIMEOUT = "10m"
# Let agy's own 10m deadline (+30s transport cleanup) report first. Its
# upstream can stay idle for 5m before retrying; a 5m app cutoff races it.
_ANTIGRAVITY_CHAT_IDLE_TIMEOUT = 660.0
_ANTIGRAVITY_PRINT_TIMEOUT_RE = re.compile(r"\d+(?:ms|s|m|h)?")
# 思考模型在首个正文分片前可能长时间静默：HTTP 读超时必须晚于应用层的空闲保护
# （stream_safety 聊天 300s / 剧场 600s），否则线路会抢在保护之前抛出没有消息的 ReadTimeout。
_GEMINI_STREAM_TIMEOUT = httpx.Timeout(connect=30.0, read=600.0, write=120.0, pool=60.0)
_GEMINI_CONNECT_RETRY_DELAY = 0.5
MODEL_RAW_RESPONSE_DIR = DATA_DIR / "model_raw_responses"
MODEL_RAW_RESPONSE_RETENTION_SECONDS = 3 * 24 * 60 * 60
THINK_TAG_OPEN = "<think>"
THINK_TAG_CLOSE = "</think>"
_THINK_TAG_RE = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)


def _tag_prefix_suffix_len(text: str, tag: str) -> int:
    max_len = min(len(text), len(tag) - 1)
    for size in range(max_len, 0, -1):
        if tag.startswith(text[-size:]):
            return size
    return 0


def extract_think_tag_reasoning(text: str, existing_reasoning: str = "") -> tuple[str, str]:
    """Move standard <think>...</think> blocks from visible text into reasoning."""
    original = text or ""
    existing = (existing_reasoning or "").strip()
    if not original or not _THINK_TAG_RE.search(original):
        return original, existing

    reasoning_parts: list[str] = []

    def _remove(match: re.Match) -> str:
        inner = (match.group(1) or "").strip()
        if inner:
            reasoning_parts.append(inner)
        return "\n\n"

    visible = _THINK_TAG_RE.sub(_remove, original)
    visible = re.sub(r"[ \t]+\n", "\n", visible)
    visible = re.sub(r"\n[ \t]+", "\n", visible)
    visible = re.sub(r"\n{3,}", "\n\n", visible).strip()
    extracted = "\n\n".join(part for part in reasoning_parts if part).strip()
    reasoning = "\n\n".join(part for part in (existing, extracted) if part).strip()
    return visible, reasoning


class ThinkTagReasoningFilter:
    """Streaming filter for relay providers that send reasoning as <think> tags."""

    def __init__(self, meta: dict | None = None):
        self.meta = meta
        self.pending = ""
        self.in_think = False

    def _append_reasoning(self, text: str) -> None:
        if self.meta is None or not text:
            return
        current = str(self.meta.get("reasoning_content") or "")
        self.meta["reasoning_content"] = current + text

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""

        buf = self.pending + str(chunk)
        self.pending = ""
        out: list[str] = []

        while buf:
            lower = buf.lower()
            if self.in_think:
                close_idx = lower.find(THINK_TAG_CLOSE)
                if close_idx >= 0:
                    self._append_reasoning(buf[:close_idx])
                    buf = buf[close_idx + len(THINK_TAG_CLOSE):]
                    self.in_think = False
                    continue

                keep = _tag_prefix_suffix_len(lower, THINK_TAG_CLOSE)
                if keep:
                    self._append_reasoning(buf[:-keep])
                    self.pending = buf[-keep:]
                else:
                    self._append_reasoning(buf)
                break

            open_idx = lower.find(THINK_TAG_OPEN)
            if open_idx >= 0:
                out.append(buf[:open_idx])
                buf = buf[open_idx + len(THINK_TAG_OPEN):]
                self.in_think = True
                continue

            keep = _tag_prefix_suffix_len(lower, THINK_TAG_OPEN)
            if keep:
                out.append(buf[:-keep])
                self.pending = buf[-keep:]
            else:
                out.append(buf)
            break

        return "".join(out)

    def flush(self) -> str:
        pending = self.pending
        self.pending = ""
        if not pending:
            return ""
        if self.in_think:
            self._append_reasoning(pending)
            return ""
        return pending


def _decode_relay_body(body: bytes) -> str:
    return (body or b"").decode("utf-8", errors="replace")


def _openai_sse_data(line: str) -> str | None:
    if not line.startswith("data:"):
        return None
    return line.split(":", 1)[1].strip()


# Gemini CLI 内部思考/工具痕迹清洗：
# Gemini 3 在 agent 模式下处理图片时，可能把内部思考链（image_description / thought / Footnote / 系统指令）
# 混进 assistant 消息正文里。这些片段需要在交付给前端/记忆/TTS 之前剥掉，只保留真正的回复。
_GEMINI_CLI_NOISE_PATTERNS = [
    # <image_description>...</image_description>
    re.compile(r'<image_description>[\s\S]*?</image_description>', re.IGNORECASE),
    # <thought>...</thought> 以及 <step:NN>thought ... </step:NN>thought 这种带后缀的变体
    re.compile(r'<thought>[\s\S]*?</thought>', re.IGNORECASE),
    re.compile(r'<[^<>\n]{0,40}>thought[\s\S]*?</[^<>\n]{0,40}>thought', re.IGNORECASE),
    # Footnote{...} / Footnote {content: ...} 形式的对象序列化
    re.compile(r'Footnote\s*\{[\s\S]*?\}\s*', re.IGNORECASE),
    # 残留的整行系统/agent 指令
    re.compile(r'^.*CRITICAL INSTRUCTION\s*\d+\s*:.*$', re.IGNORECASE | re.MULTILINE),
    re.compile(r'^.*Currently no further tools are needed.*$', re.IGNORECASE | re.MULTILINE),
]
_LEADING_CLI_ROLE_HEADER_RE = re.compile(r'^\s*\[(?:Assistant|Model|AI|Aion)\]\s*', re.IGNORECASE)


def _antigravity_print_timeout(meta: dict | None) -> str:
    if not isinstance(meta, dict):
        return _ANTIGRAVITY_DEFAULT_PRINT_TIMEOUT
    value = str(meta.get("antigravity_print_timeout") or "").strip()
    if value and _ANTIGRAVITY_PRINT_TIMEOUT_RE.fullmatch(value):
        return value
    return _ANTIGRAVITY_DEFAULT_PRINT_TIMEOUT


def model_chat_idle_timeout(model_key: str) -> float | None:
    """Override only AGY's chat idle deadline; keep the shared total limit."""
    if not model_key:
        return None
    cfg = MODELS.get(resolve_model_key(model_key), {})
    return _ANTIGRAVITY_CHAT_IDLE_TIMEOUT if cfg.get('provider') in ('antigravity_cli', 'antigravity_acp') else None


def _strip_gemini_cli_noise(text: str) -> str:
    """去除 Gemini CLI agent 模式下泄漏到正文里的思考/工具痕迹。"""
    if not text:
        return text
    cleaned = text
    for pat in _GEMINI_CLI_NOISE_PATTERNS:
        cleaned = pat.sub('', cleaned)
    cleaned = _LEADING_CLI_ROLE_HEADER_RE.sub('', cleaned, count=1)
    # 去除被裁出来后可能剩下的多余空行
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    return cleaned.strip()


def _extract_gemini_cli_report_error(stderr_text: str) -> tuple[str | None, str | None]:
    """从 Gemini CLI 的临时错误报告里提炼核心错误，并保留报告路径。"""
    if not stderr_text:
        return None, None
    if "UNSUPPORTED_CLIENT" in stderr_text or "IneligibleTierError" in stderr_text:
        return (
            "Gemini CLI 的个人免费/Pro/Ultra 通路已被 Google 停止服务，"
            "当前账号需要改用项目里的 AGY-3.1pro（Antigravity CLI）线路。",
            None,
        )
    match = re.search(r"Full report available at:\s*(.+?\.json)", stderr_text)
    if not match:
        return None, None
    report_path = Path(match.group(1).strip())
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, str(report_path)
    err_msg = payload.get("error", {}).get("message")
    cleaned = err_msg.strip() if isinstance(err_msg, str) and err_msg.strip() else None
    return cleaned, str(report_path)


# 流式状态机：噪音块开始 → 闭合 token 列表
# key 是开始触发器（不区分大小写），value 是对应的闭合 token
_NOISE_BLOCK_TRIGGERS = [
    ('<image_description>', '</image_description>'),
    ('<thought>', '</thought>'),
    ('Footnote{', '}'),
    ('Footnote {', '}'),
]
# 行级噪音前缀：整行命中即丢弃
_NOISE_LINE_PREFIXES = (
    'CRITICAL INSTRUCTION',
    'Currently no further tools',
)
# 用于检测 chunk 末尾"可能是噪音开头前缀"的最大窥探长度
_MAX_TRIGGER_LEN = max(len(t[0]) for t in _NOISE_BLOCK_TRIGGERS)


class GeminiCliNoiseFilter:
    """跨 chunk 状态机：检测到噪音标签开始就进入屏蔽态，缓冲后续内容直到对应闭合 token 出现，
    整段噪音直接丢弃。同时识别 'Footnote{' / '<image_description>' 等被切到 chunk 中间的情况。"""

    def __init__(self):
        self.pending = ""        # 暂存可能是触发器开头的尾部碎片
        self.in_block = False    # 当前是否在噪音块内
        self.close_token = ""    # 当前噪音块的闭合 token

    def feed(self, chunk: str) -> str:
        """喂入新 chunk，返回可安全 yield 的干净文本（可能为空）。"""
        if not chunk:
            return ""
        buf = self.pending + chunk
        self.pending = ""
        out_parts: list[str] = []

        i = 0
        n = len(buf)
        while i < n:
            if self.in_block:
                # 在噪音块内：找闭合 token
                idx = buf.find(self.close_token, i)
                if idx == -1:
                    # 闭合还没到，整段丢弃，保留尾部 close_token-1 长度防截断
                    keep = max(0, n - len(self.close_token) + 1)
                    if keep > i:
                        # 中间部分全丢，但保留尾部进 pending 等下次拼接
                        self.pending = buf[keep:]
                    else:
                        self.pending = buf[i:]
                    return "".join(out_parts)
                # 跳过整个噪音块（包括闭合 token）
                i = idx + len(self.close_token)
                self.in_block = False
                self.close_token = ""
                continue

            # 不在噪音块：找最近的触发器
            best_pos = -1
            best_trigger = None
            best_close = None
            lower_buf = buf.lower()
            for trigger, close in _NOISE_BLOCK_TRIGGERS:
                pos = lower_buf.find(trigger.lower(), i)
                if pos != -1 and (best_pos == -1 or pos < best_pos):
                    best_pos = pos
                    best_trigger = trigger
                    best_close = close

            if best_pos == -1:
                # 没有触发器，但末尾可能是触发器的前缀（被切断），保留进 pending
                tail_start = max(i, n - _MAX_TRIGGER_LEN + 1)
                # 检查 buf[tail_start:n] 是否是某个触发器的前缀
                tail = buf[tail_start:].lower()
                is_potential_prefix = False
                for trigger, _ in _NOISE_BLOCK_TRIGGERS:
                    tl = trigger.lower()
                    for k in range(1, min(len(tl), len(tail)) + 1):
                        if tl.startswith(tail[-k:]):
                            is_potential_prefix = True
                            break
                    if is_potential_prefix:
                        break
                if is_potential_prefix and tail_start > i:
                    out_parts.append(buf[i:tail_start])
                    self.pending = buf[tail_start:]
                else:
                    out_parts.append(buf[i:])
                break

            # 输出触发器之前的干净部分
            if best_pos > i:
                out_parts.append(buf[i:best_pos])
            # 进入噪音块
            self.in_block = True
            self.close_token = best_close
            i = best_pos + len(best_trigger)

        cleaned = "".join(out_parts)
        # 行级噪音前缀过滤
        if cleaned and any(p in cleaned for p in _NOISE_LINE_PREFIXES):
            lines = cleaned.split('\n')
            kept = [ln for ln in lines if not any(p in ln for p in _NOISE_LINE_PREFIXES)]
            cleaned = '\n'.join(kept)
        return cleaned

    def flush(self) -> str:
        """流结束时调用，返回 pending 中残留的安全内容。"""
        if self.in_block:
            # 噪音块未闭合，全部丢弃
            self.pending = ""
            self.in_block = False
            return ""
        out = self.pending
        self.pending = ""
        return out


def _attachment_file_ref(att) -> str:
    if isinstance(att, str):
        return att.strip()
    if isinstance(att, dict):
        att_type = str(att.get("type") or "").strip()
        if att_type in {"link_preview", "music", "luckin_payment", "wish_fulfillment", "date_summary", "usage"}:
            return ""
        url = att.get("url")
        return url.strip() if isinstance(url, str) else ""
    return ""


def _resolve_attachment_path(att) -> Path | None:
    """根据附件 URL 路径解析文件；内部验收使用已鉴权的作品文件。"""
    if isinstance(att, ReviewAttachment):
        return att.path
    att = _attachment_file_ref(att)
    if not att:
        return None
    if att.startswith('/qq-media/'):
        # Private QQ worker files: this reference is not an HTTP static route.
        name = att[len('/qq-media/'):]
        if not re.fullmatch(r'[a-zA-Z0-9_-]+\.jpg', name):
            return None
        return DATA_DIR / 'qq_social/media' / name
    if att.startswith("/cr-uploads/"):
        # /cr-uploads/2026-05-07/xxx.jpg → CODEX_UPLOADS_DIR/2026-05-07/xxx.jpg
        rel = att[len("/cr-uploads/"):]
        return CODEX_UPLOADS_DIR / rel
    elif att.startswith("/uploads/album/"):
        return ALBUM_IMAGES_DIR / Path(att).name
    elif att.startswith("/uploads/"):
        return UPLOADS_DIR / att[len("/uploads/"):]
    elif att.startswith("/screenshots/"):
        return SCREENSHOTS_DIR / att[len("/screenshots/"):]
    else:
        # fallback: 只取文件名去主 uploads 找
        return UPLOADS_DIR / Path(att).name


def _ensure_gemini_accessible(fpath: Path) -> Path:
    """如果文件在 Connor-Codex/uploads/ 下（Gemini CLI 无权访问），
    则复制一份到 data/uploads/ 并返回新路径；否则原样返回。"""
    try:
        fpath.resolve().relative_to(CODEX_UPLOADS_DIR.resolve())
    except ValueError:
        return fpath  # 不在 CR 目录下，无需处理
    dest = UPLOADS_DIR / fpath.name
    if not dest.exists():
        shutil.copy2(fpath, dest)
    return dest


# ── 多模态消息构建 ────────────────────────────────
def _is_audio_attachment(att) -> bool:
    if isinstance(att, dict) and att.get("type") == "voice":
        return True
    fpath = _resolve_attachment_path(att)
    if not fpath:
        return False
    mime = mimetypes.guess_type(str(fpath))[0] or ""
    return mime.startswith("audio/")


def filter_audio_attachments_for_model(messages: list, *, include_audio: bool) -> list:
    """按模型能力裁掉音频附件，不修改调用方传入的消息。"""
    result = []
    for message in messages:
        copied = dict(message)
        attachments = copied.get("attachments", [])
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments) if attachments else []
            except Exception:
                attachments = []
        if not include_audio and attachments:
            copied["attachments"] = [
                att for att in attachments if not _is_audio_attachment(att)
            ]
        result.append(copied)
    return result


def _openai_input_audio_format(fpath: Path, mime: str) -> str:
    """返回 OpenAI input_audio 接受的格式；不支持的源格式不内联。"""
    suffix = fpath.suffix.lower()
    if suffix in {".wav", ".wave"} or mime in {"audio/wav", "audio/x-wav"}:
        return "wav"
    if suffix == ".mp3" or mime in {"audio/mpeg", "audio/mp3"}:
        return "mp3"
    return ""


def _attachment_mime_type(att, fpath: Path) -> str:
    mime = mimetypes.guess_type(str(fpath))[0] or "application/octet-stream"
    if isinstance(att, dict) and att.get("type") == "voice":
        # Browser audio-only recordings share containers/extensions with video.
        return {".webm": "audio/webm", ".mp4": "audio/mp4"}.get(fpath.suffix.lower(), mime)
    return mime


def _is_svg_attachment(fpath: Path, mime: str) -> bool:
    return mime.lower() == "image/svg+xml" or fpath.suffix.lower() == ".svg"


def _openai_input_audio(fpath: Path, mime: str) -> dict:
    audio_format = _openai_input_audio_format(fpath, mime)
    if audio_format:
        data = fpath.read_bytes()
    else:
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            raise ValueError('此音频格式需要 FFmpeg 转为 WAV，请安装 FFmpeg 并加入 PATH 后重启服务')
        result = subprocess.run(
            [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-i', str(fpath),
             '-vn', '-c:a', 'pcm_s16le', '-f', 'wav', 'pipe:1'],
            capture_output=True, timeout=30,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if result.returncode or not result.stdout:
            raise ValueError('音频转换失败，请重新录音或上传 WAV/MP3 文件')
        data, audio_format = result.stdout, 'wav'
    return {"data": base64.b64encode(data).decode(), "format": audio_format}


def build_multimodal_messages(history: list, *, include_audio: bool = False, include_video: bool = False):
    """将带附件的历史记录转换为 OpenAI 兼容多模态格式"""
    result = []
    for m in history:
        attachments = m.get("attachments", [])
        if isinstance(attachments, str):
            try: attachments = json.loads(attachments) if attachments else []
            except: attachments = []
        if attachments and m["role"] == "user":
            parts = []
            if m["content"]:
                parts.append({"type": "text", "text": m["content"]})
            has_file_parts = False
            for att in attachments:
                from document_attachments import is_document_attachment
                if is_document_attachment(att):
                    continue
                fpath = _resolve_attachment_path(att)
                if fpath and fpath.exists():
                    mime = _attachment_mime_type(att, fpath)
                    if _is_svg_attachment(fpath, mime):
                        parts.append({"type": "text", "text": "[附有一张 SVG 绘图]"})
                        has_file_parts = True
                    elif mime.startswith("image/"):
                        b64 = base64.b64encode(fpath.read_bytes()).decode()
                        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                        has_file_parts = True
                    elif mime.startswith("audio/"):
                        if include_audio:
                            parts.append({
                                "type": "input_audio",
                                "input_audio": _openai_input_audio(fpath, mime),
                            })
                            has_file_parts = True
                    elif mime.startswith("video/"):
                        if include_video:
                            b64 = base64.b64encode(fpath.read_bytes()).decode()
                            parts.append({
                                "type": "video_url",
                                "video_url": {"url": f"data:{mime};base64,{b64}"},
                            })
                            has_file_parts = True
                    else:
                        parts.append({
                            "type": "text",
                            "text": (
                                f"[Attachment not sent inline: {fpath.name} ({mime}). "
                                "OpenAI-compatible relay payloads only include text and image_url parts.]"
                            ),
                        })
                        has_file_parts = True
            result.append({"role": m["role"], "content": parts if has_file_parts else m["content"]})
        else:
            result.append({"role": m["role"], "content": m["content"]})
    return result


def build_gemini_contents(history: list, *, include_audio: bool = False):
    """将对话转换为 Gemini 格式；system 由调用方放入 systemInstruction。"""
    contents = []
    for m in history:
        if m["role"] == "system":
            continue
        role = "user" if m["role"] == "user" else "model"
        attachments = m.get("attachments", [])
        if isinstance(attachments, str):
            try: attachments = json.loads(attachments) if attachments else []
            except: attachments = []
        parts = []
        if m["content"]:
            parts.append({"text": m["content"]})
        if attachments and m["role"] == "user":
            for att in attachments:
                from document_attachments import is_document_attachment
                if is_document_attachment(att):
                    continue
                fpath = _resolve_attachment_path(att)
                if fpath and fpath.exists():
                    mime = _attachment_mime_type(att, fpath)
                    if _is_svg_attachment(fpath, mime):
                        parts.append({"text": "[附有一张 SVG 绘图]"})
                        continue
                    if mime.startswith("audio/") and not include_audio:
                        continue
                    b64 = base64.b64encode(fpath.read_bytes()).decode()
                    parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        contents.append({"role": role, "parts": parts if parts else [{"text": m["content"]}]})
    return contents


def _record_openai_request_log(
    provider: str,
    model: str,
    url: str,
    payload: dict,
    *,
    api_interface: str = "openai_chat_completions",
    unsupported: tuple[str, ...] = ("top_p", "seed", "reasoning_effort"),
    notes: dict[str, str] | None = None,
    requested: dict | None = None,
    environment: dict | None = None,
) -> None:
    record_runtime_info(
        provider=provider,
        model_id=model,
        endpoint=url,
        api_interface=api_interface,
        environment=environment,
    )
    sent = {}
    for k in ("temperature", "top_p", "max_tokens", "reasoning_effort", "seed", "stream", "stream_options"):
        if k in payload and payload[k] is not None:
            sent[k] = payload[k]
    record_generation_params(actual_sent=sent, requested=requested, unsupported=unsupported, notes=notes)


def _capture_openai_chunk_runtime(chunk: dict, state: dict, meta: dict | None = None) -> None:
    if state.get("done") or not isinstance(chunk, dict):
        return
    updates = {}
    if chunk.get("model"):
        updates["response_model"] = chunk["model"]
        if meta is not None:
            meta["response_model"] = str(chunk["model"])
    if chunk.get("system_fingerprint"):
        updates["system_fingerprint"] = chunk["system_fingerprint"]
    if chunk.get("id"):
        updates["response_id"] = chunk["id"]
    if updates:
        update_runtime_info(updates)
        if updates.get("response_model") or updates.get("system_fingerprint"):
            state["done"] = True


def _apply_openai_usage_meta(meta: dict | None, u: dict | None) -> None:
    """统一提取 OpenAI 兼容响应的 Token 与缓存命中统计；未提供缓存字段时不伪造 0。"""
    if meta is None or not isinstance(u, dict) or not u:
        return
    if u.get("prompt_tokens") is not None:
        meta["prompt_tokens"] = u.get("prompt_tokens")
    if u.get("completion_tokens") is not None:
        meta["completion_tokens"] = u.get("completion_tokens")
    if u.get("total_tokens") is not None:
        meta["total_tokens"] = u.get("total_tokens")
    cached = u.get("prompt_cache_hit_tokens")
    if cached is None:
        details = u.get("prompt_tokens_details")
        if isinstance(details, dict) and details.get("cached_tokens") is not None:
            cached = details.get("cached_tokens")
    if cached is None and u.get("cache_read_input_tokens") is not None:
        cached = u.get("cache_read_input_tokens")
    if cached is not None:
        meta["cached_tokens"] = cached
    if u.get("prompt_cache_miss_tokens") is not None:
        meta["uncached_input_tokens"] = u["prompt_cache_miss_tokens"]
    details = u.get("completion_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if reasoning is not None:
        meta["reasoning_tokens"] = reasoning
    meta["raw"] = u


# ── 硅基流动 ──────────────────────────────────────
@logged_ai_call("siliconflow")
async def call_siliconflow(messages: list, model: str, meta: dict | None = None, temperature: float | None = None, max_tokens: int | None = None):
    normal_stop_seen = False
    dropped_chunks = 0  # 解析失败被丢弃的流式分片计数
    url = "https://api.siliconflow.cn/v1/chat/completions"
    headers = {"Authorization": f"Bearer {get_key('siliconflow')}", "Content-Type": "application/json"}
    api_messages = await asyncio.to_thread(build_multimodal_messages, messages)
    payload = {"model": model, "messages": api_messages, "stream": True,
               "stream_options": {"include_usage": True}}
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    _record_openai_request_log("siliconflow", model, url, payload)
    await record_sent_messages(api_messages, payload=payload)
    runtime_state = {}
    async with acquire_http_client(httpx, timeout=120) as client:
        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            own_stream(resp)
            if resp.status_code != 200:
                body = await resp.aread()
                try:
                    err = json.loads(body).get("error", {}).get("message", body.decode())
                except (ValueError, TypeError, AttributeError, KeyError):
                    # 错误体不是预期格式，退回原文；只影响错误提示，不该影响主流程
                    err = body.decode(errors="replace")[:500]
                yield f"[硅基流动错误 {resp.status_code}] {err}"
                return
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    data = line[6:]
                    if data.strip() == "[DONE]":
                        return
                    try:
                        chunk = json.loads(data)
                        _capture_openai_chunk_runtime(chunk, runtime_state, meta)
                        if meta is not None and "usage" in chunk and chunk["usage"]:
                            _apply_openai_usage_meta(meta, chunk["usage"])
                        choice = chunk["choices"][0] if chunk.get("choices") else {}
                        normal_stop_seen = normal_stop_seen or choice.get("finish_reason") == "stop"
                        delta = choice.get("delta", {})
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if meta is not None and reasoning:
                            meta["reasoning_content"] = meta.get("reasoning_content", "") + str(reasoning)
                        if reasoning:
                            yield StreamActivity()
                        if "content" in delta and delta["content"]:
                            yield delta["content"]
                        if normal_stop_seen and isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                            return
                    except Exception as exc:
                        # 单个分片解析失败不该中断整条流，但必须留下痕迹：
                        # 以前这里静默吞掉，用户只会看到"回复少了一段"，服务端查不到原因。
                        # 也不能用裸 except：它连 CancelledError 一起吞，客户端断开时取消信号传不出去。
                        dropped_chunks += 1
                        log.warning("[硅基流动] 丢弃无法解析的流式分片（累计 %d 个）: %s: %s",
                                    dropped_chunks, type(exc).__name__, exc)


# ── Gemini 安全设置（全局关闭内容过滤）─────────────
GEMINI_SAFETY_SETTINGS = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
]

# ── Gemini ────────────────────────────────────────
def _raise_gemini_timeout(error: httpx.TimeoutException, meta: dict | None, label: str):
    """httpx 超时本身不带可读消息，这里换成看得懂的说明并记下实际等待上限。"""
    if meta is not None:
        meta["provider_timeout"] = _GEMINI_STREAM_TIMEOUT.read
    if isinstance(error, httpx.ConnectTimeout):
        detail = f"{label} 连接超时（{_GEMINI_STREAM_TIMEOUT.connect:.0f} 秒内没连上），请检查网络或代理"
        raise httpx.ConnectTimeout(detail) from error
    detail = f"{label} 超过 {int(_GEMINI_STREAM_TIMEOUT.read)} 秒没有返回数据，已停止生成"
    raise httpx.ReadTimeout(detail) from error


@logged_ai_call("gemini")
async def call_gemini(messages: list, model: str, meta: dict | None = None, temperature: float | None = None, max_tokens: int | None = None, include_audio: bool = False):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse&key={get_key('gemini')}"
    try:
        async for chunk in _stream_gemini(messages, url, {}, meta, temperature, max_tokens, include_audio):
            yield chunk
    except httpx.TimeoutException as error:
        _raise_gemini_timeout(error, meta, "Gemini")


def _vertex_credentials():
    return load_vertex_credentials(VERTEX_CREDENTIALS_PATH)


_VERTEX_THINKING_LEVELS = {
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
}


def _normalize_vertex_thinking_level(effort: str | None) -> tuple[str | None, str | None]:
    """合法协议格式转换：Vertex thinkingLevel 仅支持 low/medium/high（转为大写），绝不静默降级。"""
    raw = normalize_effort_token(effort)
    if raw is None:
        return None, None
    level = _VERTEX_THINKING_LEVELS.get(raw)
    if level is None:
        raise ValueError(f"Vertex Gemini 不支持推理档位「{raw}」，实际支持：low、medium、high")
    return level, "Vertex 协议格式转换（大写发送，未改动推理档位）"


def _vertex_endpoint(model: str):
    us_project = vertex_us_project(model)
    options = {"us_project": us_project} if us_project else {}
    return vertex_endpoint(model, get_key("vertex"), _vertex_credentials, stream=True, **options)


@logged_ai_call("vertex")
async def call_vertex(messages: list, model: str, meta: dict | None = None, temperature: float | None = None, max_tokens: int | None = None, include_audio: bool = False, reasoning_effort: str | None = None):
    try:
        url, headers = await asyncio.to_thread(_vertex_endpoint, model)
    except Exception as error:
        log.warning("Vertex 认证失败: %s: %s", type(error).__name__, error)
        yield f"[Gemini错误] Vertex 认证失败（{type(error).__name__}），请检查本机凭证和到 Google 的网络连接。"
        return
    eff = reasoning_effort if reasoning_effort is not None else (meta.get("reasoning_effort") if meta else None)
    try:
        async for chunk in _stream_gemini(messages, url, headers, meta, temperature, max_tokens, include_audio, reasoning_effort=eff):
            yield chunk
    except httpx.TimeoutException as error:
        _raise_gemini_timeout(error, meta, "Vertex")


async def _stream_gemini(messages, url, headers, meta, temperature, max_tokens, include_audio, reasoning_effort: str | None = None):
    normal_stop_seen = False
    dropped_chunks = 0  # 解析失败被丢弃的流式分片计数
    vertex_hosts = {"aiplatform.googleapis.com", VERTEX_US_HOST}
    provider_name = "vertex" if urlsplit(url).hostname in vertex_hosts else "gemini"
    model_match = re.search(r"/models/([^/:?]+)", url)
    model_id = model_match.group(1) if model_match else "unknown"
    working = {}
    if provider_name == "vertex":
        messages, working = await native_working_memory.prepare(messages, meta)
    contents = await asyncio.to_thread(build_gemini_contents, messages, include_audio=include_audio)
    payload = {"contents": contents, "safetySettings": GEMINI_SAFETY_SETTINGS}
    system_parts = [
        {"text": m["content"]} for m in messages
        if m["role"] == "system" and m.get("content")
    ]
    if system_parts:
        payload["systemInstruction"] = {"parts": system_parts}
    gen_config = {}
    if temperature is not None:
        gen_config["temperature"] = temperature
    if max_tokens is not None:
        gen_config["maxOutputTokens"] = max_tokens
    thinking_level = None
    thinking_note = None
    requested_effort = (
        meta.get("_requested_reasoning_effort")
        if (meta and "_requested_reasoning_effort" in meta)
        else normalize_effort_token(reasoning_effort)
    )
    if provider_name == "vertex":
        try:
            thinking_level, thinking_note = _normalize_vertex_thinking_level(reasoning_effort)
        except ValueError as exc:
            yield f"[配置错误] {exc}"
            return
        if thinking_level:
            gen_config["thinkingConfig"] = {
                "thinkingLevel": thinking_level,
                "includeThoughts": True,
            }
    if gen_config:
        payload["generationConfig"] = gen_config
    record_runtime_info(
        provider=provider_name,
        model_id=model_id,
        endpoint=url,
        api_interface="vertex_streamGenerateContent" if provider_name == "vertex" else "gemini_streamGenerateContent",
        environment={"include_audio": bool(include_audio), **working},
    )
    actual_sent = {k: v for k, v in gen_config.items() if k != "thinkingConfig"}
    actual_sent["stream"] = True
    field_aliases = {"max_tokens": "maxOutputTokens"}
    unsupported = ("reasoning_effort",)
    notes = {}
    if thinking_level:
        actual_sent["reasoning_effort"] = thinking_level
        field_aliases["reasoning_effort"] = "thinkingConfig.thinkingLevel"
        unsupported = ()
        note_parts = [p for p in (thinking_note, (meta or {}).get("_effort_note")) if p]
        if note_parts:
            notes["reasoning_effort"] = "；".join(note_parts)
    elif provider_name == "vertex":
        unsupported = ()
        if (meta or {}).get("_effort_note"):
            notes["reasoning_effort"] = str(meta["_effort_note"])
    record_generation_params(
        actual_sent=actual_sent,
        requested={"reasoning_effort": requested_effort} if provider_name == "vertex" else None,
        field_aliases=field_aliases,
        unsupported=unsupported,
        notes=notes or None,
    )
    version_recorded = False
    await record_sent_messages(
        ([{"role": "system", "parts": system_parts}] if system_parts else []) + contents,
        payload=payload,
    )
    async with acquire_http_client(httpx, timeout=_GEMINI_STREAM_TIMEOUT) as client:
        if working and not await native_working_memory.still_current(meta, working["working_memory"]["entries"]):
            update_runtime_info({"environment": {"working_memory": {
                "count": 0, "chars": 0, "entries": [], "removed": {"changed_before_send": 1},
            }}})
            yield "[Gemini错误] 会话、记忆或权限已改变，请重新发送。"
            return
        diagnostics = None
        if provider_name == "vertex" and not is_private_model_call():
            try:
                diagnostics = vertex_cache_diagnostics.start(meta, model_id, messages, system_parts, contents)
                update_runtime_info({"environment": {"vertex_cache_diagnostics": diagnostics}})
            except Exception:
                diagnostics = None
                log.warning("Vertex 缓存诊断不可用，继续正常请求")
        for attempt in range(2):
            stream_entered = False
            try:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    stream_entered = True
                    own_stream(resp)
                    if resp.status_code != 200:
                        body = await resp.aread()
                        try:
                            err = json.loads(body).get("error", {}).get("message", body.decode())
                        except (ValueError, TypeError, AttributeError, KeyError):
                            # 错误体不是预期格式，退回原文；只影响错误提示，不该影响主流程
                            err = body.decode(errors="replace")[:500]
                        yield f"[Gemini错误 {resp.status_code}] {err}"
                        return
                    async for line in resp.aiter_lines():
                        if line.startswith("data: "):
                            try:
                                chunk = json.loads(line[6:])
                                if not version_recorded and isinstance(chunk, dict):
                                    mv = chunk.get("modelVersion")
                                    rid = chunk.get("responseId")
                                    if mv or rid:
                                        if meta is not None and mv:
                                            meta["response_model"] = str(mv)
                                        update_runtime_info({
                                            "model_version": mv,
                                            "response_id": rid,
                                        })
                                        if mv:
                                            version_recorded = True
                                if meta is not None and "usageMetadata" in chunk:
                                    u = chunk["usageMetadata"]
                                    meta["prompt_tokens"] = u.get("promptTokenCount")
                                    meta["completion_tokens"] = u.get("candidatesTokenCount")
                                    meta["cached_tokens"] = u.get("cachedContentTokenCount")
                                    meta["reasoning_tokens"] = u.get("thoughtsTokenCount")
                                    meta["total_tokens"] = u.get("totalTokenCount", 0)
                                    meta["raw"] = u  # 保留原始 usageMetadata 数据
                                if diagnostics is not None and isinstance(chunk.get("usageMetadata"), dict):
                                    try:
                                        vertex_cache_diagnostics.observe(diagnostics, chunk["usageMetadata"])
                                        update_runtime_info({"environment": {"vertex_cache_diagnostics": diagnostics}})
                                    except Exception:
                                        diagnostics = None
                                        log.warning("Vertex 用量诊断不可用，继续正常回复")
                                candidate = (chunk.get("candidates") or [{}])[0]
                                normal_stop_seen = normal_stop_seen or candidate.get("finishReason") == "STOP"
                                parts = candidate.get("content", {}).get("parts", [])
                                for part in parts:
                                    text = part.get("text", "") if isinstance(part, dict) else ""
                                    if not text:
                                        continue
                                    if part.get("thought"):
                                        if meta is not None:
                                            meta["reasoning_content"] = meta.get("reasoning_content", "") + text
                                        yield StreamActivity()
                                    else:
                                        yield text
                                if normal_stop_seen and isinstance(chunk.get("usageMetadata"), dict) and chunk["usageMetadata"]:
                                    if working:
                                        native_working_memory.completed(meta)
                                    return
                            except Exception as exc:
                                # 单个分片解析失败不该中断整条流，但必须留下痕迹：
                                # 以前这里静默吞掉，用户只会看到"回复少了一段"，服务端查不到原因。
                                # 也不能用裸 except：它连 CancelledError 一起吞，客户端断开时取消信号传不出去。
                                dropped_chunks += 1
                                log.warning("[Gemini] 丢弃无法解析的流式分片（累计 %d 个）: %s: %s",
                                            dropped_chunks, type(exc).__name__, exc)
                break
            except httpx.ConnectError as exc:
                if stream_entered or attempt >= 1:
                    raise
                log.warning(
                    "[%s] 建连失败（%s），%.1fs 后重试一次",
                    "Vertex" if provider_name == "vertex" else "Gemini",
                    describe_stream_error(exc),
                    _GEMINI_CONNECT_RETRY_DELAY,
                )
                await asyncio.sleep(_GEMINI_CONNECT_RETRY_DELAY)

# ── AiPro 中转站  ────────────────────────────────────────https://vip.aipro.love
@logged_ai_call("aipro")
async def call_aipro(messages: list, model: str, meta: dict | None = None, temperature: float | None = None, max_tokens: int | None = None):
    normal_stop_seen = False
    dropped_chunks = 0  # 解析失败被丢弃的流式分片计数
    url = "https://shufulei.net/v1/chat/completions"	
    headers = {"Authorization": f"Bearer {get_key('aipro')}", "Content-Type": "application/json"}
    api_messages = await asyncio.to_thread(build_multimodal_messages, messages)
    payload = {"model": model, "messages": api_messages, "stream": True}
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    _record_openai_request_log("aipro", model, url, payload)
    await record_sent_messages(api_messages, payload=payload)
    runtime_state = {}
    async with acquire_http_client(httpx, timeout=120) as client:
        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            own_stream(resp)
            if resp.status_code != 200:
                body = await resp.aread()
                if meta is not None:
                    meta["provider_error"] = f"HTTP {resp.status_code}: {_decode_relay_body(body)}"
                yield _decode_relay_body(body)
                return
            async for line in resp.aiter_lines():
                data = _openai_sse_data(line)
                if data is None:
                    continue
                if data == "[DONE]":
                    return
                try:
                    chunk = json.loads(data)
                    _capture_openai_chunk_runtime(chunk, runtime_state, meta)
                    if isinstance(chunk, dict) and chunk.get("error"):
                        yield data
                        return
                    if meta is not None and "usage" in chunk and chunk["usage"]:
                        u = chunk["usage"]
                        _apply_openai_usage_meta(meta, u)
                    choice = chunk["choices"][0] if chunk.get("choices") else {}
                    normal_stop_seen = normal_stop_seen or choice.get("finish_reason") == "stop"
                    delta = choice.get("delta", {})
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if meta is not None and reasoning:
                        meta["reasoning_content"] = meta.get("reasoning_content", "") + str(reasoning)
                    if reasoning:
                        yield StreamActivity()
                    if "content" in delta and delta["content"]:
                        yield delta["content"]
                    if normal_stop_seen and isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                        return
                except Exception as exc:
                    # 单个分片解析失败不该中断整条流，但必须留下痕迹：
                    # 以前这里静默吞掉，用户只会看到"回复少了一段"，服务端查不到原因。
                    # 也不能用裸 except：它连 CancelledError 一起吞，客户端断开时取消信号传不出去。
                    dropped_chunks += 1
                    log.warning("[AiPro] 丢弃无法解析的流式分片（累计 %d 个）: %s: %s",
                                dropped_chunks, type(exc).__name__, exc)


def _openai_chat_completions_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


async def _stream_openai_chat_completions(
    *,
    provider_name: str,
    model: str,
    url: str,
    headers: dict,
    payload: dict,
    api_messages: list,
    meta: dict | None,
    request_timeout: float = 120,
    unsupported: tuple[str, ...] = ("top_p", "seed"),
    notes: dict | None = None,
    environment: dict | None = None,
    error_prefix: str = "",
):
    """通用 OpenAI 兼容 SSE 流发送与解析器（复用于 custom_openai / deepseek / minimax / dtmaas）。"""
    normal_stop_seen = False
    _req_effort = (
        {"reasoning_effort": meta.get("_requested_reasoning_effort")}
        if isinstance(meta, dict) and "_requested_reasoning_effort" in meta
        else None
    )
    _record_openai_request_log(
        provider_name,
        model,
        url,
        payload,
        unsupported=unsupported,
        notes=notes,
        requested=_req_effort,
        environment={
            **(environment or {}),
            **((meta or {}).get("_working_memory_env") or {}),
        },
    )
    await record_sent_messages(api_messages, payload=payload)
    runtime_state = {}
    reasoning_status_sent = False
    content_started = False
    try:
        async with acquire_http_client(httpx, timeout=request_timeout) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as resp:
                own_stream(resp)
                if resp.status_code != 200:
                    body = await resp.aread()
                    detail = _decode_relay_body(body)
                    if meta is not None:
                        meta["provider_error"] = f"HTTP {resp.status_code}: {detail}"
                    yield f"{error_prefix} {resp.status_code}] {detail}" if error_prefix else detail
                    return
                async for line in resp.aiter_lines():
                    data = _openai_sse_data(line)
                    if data is None:
                        continue
                    if data == "[DONE]":
                        return
                    try:
                        chunk = json.loads(data)
                        _capture_openai_chunk_runtime(chunk, runtime_state, meta)
                        if isinstance(chunk, dict) and chunk.get("error"):
                            if meta is not None:
                                meta["provider_error"] = data
                            yield f"{error_prefix}] {data}" if error_prefix else data
                            return
                        if meta is not None and chunk.get("usage"):
                            _apply_openai_usage_meta(meta, chunk["usage"])
                        choice = chunk["choices"][0] if chunk.get("choices") else {}
                        normal_stop_seen = normal_stop_seen or choice.get("finish_reason") == "stop"
                        delta = choice.get("delta", {})
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if reasoning:
                            if meta is not None:
                                meta["reasoning_content"] = meta.get("reasoning_content", "") + str(reasoning)
                            if not reasoning_status_sent and not content_started:
                                yield f"{CLI_STATUS_PREFIX}正在思考..."
                                reasoning_status_sent = True
                            yield StreamActivity()
                        if delta.get("content"):
                            content_started = True
                            yield delta["content"]
                        if normal_stop_seen and isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                            return
                    except Exception:
                        pass
    except httpx.TimeoutException:
        if meta is not None:
            meta["provider_timeout"] = request_timeout
        raise


def _normalize_deepseek_reasoning(effort: str | None) -> tuple[dict, str | None, str | None]:
    """按 DeepSeek V4.1 Flash 官方协议转换 thinking 与 reasoning_effort，绝不静默降档或升档。"""
    raw = normalize_effort_token(effort)
    if raw is None:
        return {"type": "enabled"}, None, None
    if raw == "none":
        return {"type": "disabled"}, None, "已明确关闭思考模式（reasoning_effort=none）"
    if raw in ("low", "high", "max"):
        return {"type": "enabled"}, raw, None
    raise ValueError(f"DeepSeek V4.1 Flash 不支持推理档位「{raw}」，实际支持：none、low、high、max")


def _normalize_minimax_reasoning_effort(effort: str | None) -> tuple[str | None, str | None]:
    """按 MiniMax M4 官方协议校验 reasoning_effort（支持 low/medium/high/xhigh/max，不支持 none），绝不静默回退。"""
    raw = normalize_effort_token(effort)
    if raw is None:
        return None, None
    if raw in ("low", "medium", "high", "xhigh", "max"):
        return raw, None
    raise ValueError(f"MiniMax M4 不支持推理档位「{raw}」，实际支持：low、medium、high、xhigh、max")


# ── DeepSeek 线路（DeepSeek V4.1 Flash：支持独立 Key 直连官方，或默认复用 MiniMax Token Plan 额度） ──
@logged_ai_call("deepseek")
async def call_deepseek(
    messages: list,
    model: str,
    meta: dict | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    request_timeout: float = 120,
):
    direct_key = get_key("deepseek")
    minimax_key = get_key("minimax")
    if not direct_key and not minimax_key:
        yield "[DeepSeek错误] 未配置 MiniMax 或 DeepSeek API Key，请在设置页填写后重试"
        return

    # 未配独立 DeepSeek Key 时，复用 MiniMax Token Plan 订阅额度（模型 ID: DeepSeek-Flash）
    if not direct_key and minimax_key:
        mm_model = "DeepSeek-Flash" if str(model or "").lower() in ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4.1-flash") else model
        base_url = (os.getenv("AIONSHOME_MINIMAX_BASE_URL") or "https://api.minimaxi.com/v1").strip().rstrip("/")
        url = _openai_chat_completions_url(base_url)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {minimax_key}"}
        api_messages = await asyncio.to_thread(build_multimodal_messages, messages)
        if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
            effort_raw = meta.get("reasoning_effort")
        else:
            effort_raw = (meta.get("reasoning_effort") if meta else None) or SETTINGS.get("siwc_reasoning_effort")
        try:
            mm_effort, effort_note = _normalize_minimax_reasoning_effort(effort_raw)
        except ValueError as exc:
            yield f"[配置错误] {exc}"
            return
        payload: dict = {
            "model": mm_model,
            "messages": api_messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "reasoning_split": True,
        }
        if mm_effort:
            payload["reasoning_effort"] = mm_effort
        notes: dict[str, str] = {"route": "复用 MiniMax Token Plan 订阅额度"}
        note_parts = [p for p in (effort_note, (meta or {}).get("_effort_note")) if p]
        if note_parts:
            notes["reasoning_effort"] = "；".join(note_parts)
        if temperature is not None:
            clamped = max(0.01, min(1.0, float(temperature)))
            payload["temperature"] = clamped
            if abs(clamped - float(temperature)) > 1e-6:
                notes["temperature"] = f"MiniMax 要求范围为 (0, 1]，已钳制为 {clamped}"
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        async for chunk in _stream_openai_chat_completions(
            provider_name="deepseek",
            model=mm_model,
            url=url,
            headers=headers,
            payload=payload,
            api_messages=api_messages,
            meta=meta,
            request_timeout=request_timeout,
            unsupported=("top_p", "seed"),
            notes=notes,
            environment={"billing_plan": "minimax_token_plan"},
            error_prefix="[DeepSeek错误",
        ):
            yield chunk
        return

    base_url = (os.getenv("AIONSHOME_DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip().rstrip("/")
    url = _openai_chat_completions_url(base_url)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {direct_key}"}
    api_messages = await asyncio.to_thread(build_multimodal_messages, messages)
    if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
        effort_raw = meta.get("reasoning_effort")
    else:
        effort_raw = (meta.get("reasoning_effort") if meta else None) or SETTINGS.get("siwc_reasoning_effort")
    try:
        thinking_obj, ds_effort, effort_note = _normalize_deepseek_reasoning(effort_raw)
    except ValueError as exc:
        yield f"[配置错误] {exc}"
        return
    payload = {
        "model": model,
        "messages": api_messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "thinking": thinking_obj,
    }
    if ds_effort:
        payload["reasoning_effort"] = ds_effort
    notes = {}
    note_parts = [p for p in (effort_note, (meta or {}).get("_effort_note")) if p]
    if note_parts:
        notes["reasoning_effort"] = "；".join(note_parts)
    if temperature is not None:
        if thinking_obj.get("type") == "disabled":
            payload["temperature"] = temperature
        else:
            notes["temperature"] = "DeepSeek V4.1 Flash 思考模式下官方忽略 temperature，未发送"
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    async for chunk in _stream_openai_chat_completions(
        provider_name="deepseek",
        model=model,
        url=url,
        headers=headers,
        payload=payload,
        api_messages=api_messages,
        meta=meta,
        request_timeout=request_timeout,
        unsupported=("top_p", "seed"),
        notes=notes or None,
        error_prefix="[DeepSeek错误",
    ):
        yield chunk


# ── MiniMax 官方 OpenAI 兼容线路（MiniMax M4） ────────
@logged_ai_call("minimax")
async def call_minimax(
    messages: list,
    model: str,
    meta: dict | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    request_timeout: float = 120,
):
    api_key = get_key("minimax")
    if not api_key:
        yield "[MiniMax错误] 未配置 MiniMax API Key，请在设置页「MiniMax」填写后重试"
        return
    base_url = (os.getenv("AIONSHOME_MINIMAX_BASE_URL") or "https://api.minimaxi.com/v1").strip().rstrip("/")
    url = _openai_chat_completions_url(base_url)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    api_messages = await asyncio.to_thread(build_multimodal_messages, messages)
    if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
        effort_raw = meta.get("reasoning_effort")
    else:
        effort_raw = (meta.get("reasoning_effort") if meta else None) or SETTINGS.get("siwc_reasoning_effort")
    try:
        mm_effort, effort_note = _normalize_minimax_reasoning_effort(effort_raw)
    except ValueError as exc:
        yield f"[配置错误] {exc}"
        return
    payload: dict = {
        "model": model,
        "messages": api_messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "reasoning_split": True,
    }
    if mm_effort:
        payload["reasoning_effort"] = mm_effort
    notes: dict[str, str] = {}
    note_parts = [p for p in (effort_note, (meta or {}).get("_effort_note")) if p]
    if note_parts:
        notes["reasoning_effort"] = "；".join(note_parts)
    if temperature is not None:
        # MiniMax 官方要求 temperature 在 (0.0, 1.0] 范围内
        clamped = max(0.01, min(1.0, float(temperature)))
        payload["temperature"] = clamped
        if abs(clamped - float(temperature)) > 1e-6:
            notes["temperature"] = f"MiniMax 要求范围为 (0, 1]，已钳制为 {clamped}"
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    async for chunk in _stream_openai_chat_completions(
        provider_name="minimax",
        model=model,
        url=url,
        headers=headers,
        payload=payload,
        api_messages=api_messages,
        meta=meta,
        request_timeout=request_timeout,
        unsupported=("top_p", "seed"),
        notes=notes or None,
        error_prefix="[MiniMax错误",
    ):
        yield chunk


# ── 蚂蚁数科 DTMaaS OpenAI 兼容线路（Token Plan for Agent / 按量付费） ──
@logged_ai_call("dtmaas")
async def call_dtmaas(
    messages: list,
    model: str,
    meta: dict | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    request_timeout: float = 120,
):
    api_key = get_key("dtmaas")
    if not api_key:
        yield "[DTMaaS错误] 未配置蚂蚁数科 DTMaaS API Key，请在设置页「API 与基础账号」填写 Token Plan for Agent 专属 Key 后重试"
        return
    base_url = (os.getenv("AIONSHOME_DTMAAS_BASE_URL") or "https://maas-api.antdigital.com/v1").strip().rstrip("/")
    url = _openai_chat_completions_url(base_url)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    api_messages = await asyncio.to_thread(build_multimodal_messages, messages)
    payload: dict = {
        "model": model,
        "messages": api_messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    async for chunk in _stream_openai_chat_completions(
        provider_name="dtmaas",
        model=model,
        url=url,
        headers=headers,
        payload=payload,
        api_messages=api_messages,
        meta=meta,
        request_timeout=request_timeout,
        unsupported=("top_p", "seed"),
        environment={"billing_plan": "dtmaas_token_plan_agent"},
        error_prefix="[DTMaaS错误",
    ):
        yield chunk


# ── 自定义 OpenAI 兼容中转站 ─────────────────────────
@logged_ai_call("custom_openai")
async def call_custom_openai(messages: list, cfg: dict, meta: dict | None = None, temperature: float | None = None, max_tokens: int | None = None, request_timeout: float = 120):
    model = (cfg.get("model") or "").strip()
    url = _openai_chat_completions_url(cfg.get("base_url", ""))
    if not url or not model:
        yield "[自定义中转站错误] 缺少 API 地址或模型名称"
        return
    headers = {"Content-Type": "application/json"}
    api_key = (cfg.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        # Audio conversion must not block other chats on the event loop.
        api_messages = await asyncio.to_thread(
            build_multimodal_messages, messages,
            include_audio=bool(cfg.get("audio", False)),
            include_video=bool(cfg.get("video", False)),
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        yield f"[自定义中转站错误] 附件处理失败：{error}"
        return
    payload = {"model": model, "messages": api_messages, "stream": True, "stream_options": {"include_usage": True}}
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if cfg.get("use_default_reasoning_effort") is False:
        if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
            eff_custom = meta.get("reasoning_effort")
        else:
            eff_custom = (meta.get("reasoning_effort") if meta else None) or cfg.get("reasoning_effort", "high")
        if eff_custom:
            payload["reasoning_effort"] = eff_custom
    elif meta and meta.get("reasoning_effort") and cfg.get("use_default_reasoning_effort") is None:
        payload["reasoning_effort"] = meta["reasoning_effort"]
    async for chunk in _stream_openai_chat_completions(
        provider_name="custom_openai",
        model=model,
        url=url,
        headers=headers,
        payload=payload,
        api_messages=api_messages,
        meta=meta,
        request_timeout=request_timeout,
        unsupported=("top_p", "seed"),
        notes={"reasoning_effort": "配置项 use_default_reasoning_effort=True 时按中转站默认不发送"}
        if "reasoning_effort" not in payload
        else None,
        environment={
            "audio_enabled": bool(cfg.get("audio", False)),
            "video_enabled": bool(cfg.get("video", False)),
        },
    ):
        yield chunk

# ── Gemini CLI ────────────────────────────────────
def _find_gemini_script() -> str | None:
    """定位全局安装的 gemini CLI 脚本路径"""
    # 方式1: npm root -g
    try:
        npm_root = subprocess.check_output(
            ["npm", "root", "-g"], encoding="utf-8", stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        script = Path(npm_root) / "@google" / "gemini-cli" / "bundle" / "gemini.js"
        if script.exists():
            return str(script)
    except Exception:
        pass
    # 方式2: 从 gemini.cmd 位置推导
    try:
        gemini_cmd = shutil.which("gemini")
        if gemini_cmd:
            prefix = Path(gemini_cmd).parent
            script = prefix / "node_modules" / "@google" / "gemini-cli" / "bundle" / "gemini.js"
            if script.exists():
                return str(script)
    except Exception:
        pass
    return None

_GEMINI_SCRIPT: str | None = _find_gemini_script()

def _find_antigravity_binary() -> str | None:
    return antigravity_cli.find_binary()


def _strip_replacement_chars(text: str) -> str:
    """Drop U+FFFD replacement chars introduced by lossy console capture.

    This cannot reconstruct the original emoji/byte, but it prevents the
    visible � marker from being persisted or re-injected into later prompts.
    """
    if not text:
        return text
    return text.replace("\ufffd", "")


def _split_channel_notice(chunk: str) -> tuple[str, str]:
    """拆出通道说明头（``[当前状态]`` / ``[参考资料]``）与正文。

    ``context_message()`` 会给每条通道消息都加一遍说明头；同一通道有多条
    消息时（例如日程、位置、设备状态各一条），拼进 CLI prompt 后说明头会
    重复出现多次——纯噪声，白烧 token 也干扰模型。
    """
    text = str(chunk or "")
    for notice in (STATE_NOTICE, DATA_NOTICE):
        if text.startswith(notice):
            return notice, text[len(notice):].lstrip("\n")
    return "", text


def _join_channel_chunks(chunks: list[str], *, omit_notice: bool = False) -> str:
    """拼接同一通道的多条消息，说明头只保留一次；``omit_notice=True`` 时完全省略声明外壳。"""
    kept_notice = ""
    bodies = []
    for chunk in chunks or []:
        if not chunk or not chunk.strip():
            continue
        notice, body = _split_channel_notice(chunk)
        if notice and not kept_notice and not omit_notice:
            kept_notice = notice
        bodies.append(body if body.strip() else chunk.strip())
    if not bodies:
        return ""
    joined = "\n\n".join(bodies)
    return f"{kept_notice}\n{joined}" if kept_notice else joined


def _build_cli_prompt(
    messages: list,
    *,
    copy_cr_uploads: bool = False,
    include_image_refs: bool = True,
    include_audio_refs: bool = True,
    compact_notices: bool = False,
    omit_state_notice: bool | None = None,
    omit_data_notice: bool | None = None,
) -> str:
    """将结构化上下文拼成供 CLI stdin 使用的完整 prompt。
    图片/音频附件转为本地绝对路径，由 CLI 自行读取文件（避免 base64 超长）。

    上下文按通道渲染，各模型线路看到的语义层级一致：
    1. **指令通道**（人设 / 规则 / 能力）→ ``[System Instruction]``
    2. **状态通道**（当前时间 / 日程 / 位置 / 设备状态）→ ``[Current State]``，
       是此刻的事实，不是要执行的任务
    3. **资料通道**（记忆 / 外部资料）→ ``[Reference Data]``，
       明确标注为背景资料而不是要求执行的内容
    4. **真实对话** → ``[User]`` / ``[Assistant]`` 交替块

    其它要点：
    - 连续同角色消息合并到同一个块，不重复发标签头
      —— 否则会出现连续 `[Assistant]` 这种伪 multi-turn 结构。
    - 默认将图片/音频附件转换为 CLI 的 @路径语法；调用方可关闭图片引用，
      改用对应 CLI 的原生图片参数。
      CLI 在输入层直接当多模态附件处理，不走 agent tool-use，不触发思考链。
      路径统一转正斜杠，规避 Windows 反斜杠 \\u \\a \\t 被误读为转义。
    - 不再靠固定话术反推伪系统回执：上下文全部带显式语义标记，
      适配层只认标记，不猜内容长相。
    """
    # ── 第 0 步：按通道拆分上下文（并记录非指令通道在输入中的先后顺序） ──
    instruction_chunks: list[str] = []
    state_chunks: list[str] = []
    data_chunks: list[str] = []
    conversation: list = []
    transcript_note: str = ""
    section_order: list[str] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        kind = context_kind(message)
        content = (message.get("content", "") or "").strip()
        if kind == CTX_TRANSCRIPT:
            # 时间线读法说明：紧贴对话记录渲染，不进指令区
            transcript_note = content
            if "conversation" not in section_order:
                section_order.append("conversation")
        elif kind in DATA_KINDS:
            data_chunks.append(content)
            if "data" not in section_order:
                section_order.append("data")
        elif kind in STATE_KINDS:
            state_chunks.append(content)
            if "state" not in section_order:
                section_order.append("state")
        elif kind in INSTRUCTION_KINDS or message.get("role") == "system":
            instruction_chunks.append(content)
        else:
            conversation.append(message)
            if "conversation" not in section_order:
                section_order.append("conversation")
    for section in ("state", "data", "conversation"):
        if section not in section_order:
            section_order.append(section)

    # ── 第 1 步：真实对话按原样进入 ──
    real_messages = conversation

    # 第二步：拼出每条消息的"角色 + 内容"，先不加标签
    items: list[tuple[str, str]] = []  # (role, text)

    for m in real_messages:
        role = m["role"]
        content = _strip_replacement_chars((m.get("content", "") or "")).strip()

        # 处理附件：将图片/音频附件解析为本地绝对路径
        # 关键：不能用 `[图片附件] 路径` 这种 tag 风格的元数据标注，Gemini 会识别为
        # agent/工具调用上下文，触发 thinking 模式输出大段内心戏。
        # 必须把图片提示伪装成用户对话的自然延续，让模型走正常对话路径（实测：
        # 用户直接说"帮我读一下 xxx.jpg"完全干净，但机器拼的 `[图片附件] xxx` 必触发思考）。
        att_image_paths: list[str] = []
        att_audio_paths: list[str] = []
        if role == "user":
            attachments = m.get("attachments", [])
            if isinstance(attachments, str):
                try:
                    attachments = json.loads(attachments) if attachments else []
                except Exception:
                    attachments = []
            for att in attachments:
                if isinstance(att, dict):
                    continue  # 跳过 voice/video 等结构化附件（已有 transcript 文本）
                fpath = _resolve_attachment_path(att)
                if not fpath:
                    continue
                if copy_cr_uploads:
                    fpath = _ensure_gemini_accessible(fpath)
                if fpath and fpath.exists():
                    mime = mimetypes.guess_type(str(fpath))[0] or ""
                    if _is_svg_attachment(fpath, mime):
                        continue
                    if mime.startswith("image/"):
                        att_image_paths.append(str(fpath.resolve()))
                    elif mime.startswith("audio/"):
                        att_audio_paths.append(str(fpath.resolve()))

        if role in ("assistant", "model"):
            # 历史 assistant 消息防御性清洗：如果数据库里残留了之前未过滤干净的
            # <image_description>/<thought>/Footnote{...}/CRITICAL INSTRUCTION 痕迹，
            # 必须剥掉再喂给 CLI。否则 Gemini 会把它当作"标准回复格式"持续模仿。
            content = _strip_gemini_cli_noise(content)
            unified_role = "assistant"
        elif role == "system":
            unified_role = "system"
        else:
            unified_role = "user"

        text = content
        if att_image_paths and include_image_refs:
            # Gemini CLI 原生 @路径 语法：直接在文本末尾追加 @绝对路径，
            # CLI 会在输入层当作多模态附件处理，不经过 agent tool-use，不触发思考链。
            # 路径统一转正斜杠，防止 Windows 反斜杠 \u \a \t 等被误读为转义。
            safe_paths = [p.replace("\\", "/") for p in att_image_paths]
            at_refs = " ".join(f"@{p}" for p in safe_paths)
            text = (text + "\n" + at_refs).strip() if text else at_refs
        if att_audio_paths and include_audio_refs:
            safe_paths = [p.replace("\\", "/") for p in att_audio_paths]
            at_refs = " ".join(f"@{p}" for p in safe_paths)
            text = (text + "\n" + at_refs).strip() if text else at_refs

        if not text:
            continue
        items.append((unified_role, text))

    # 第二步：连续同角色合并
    merged: list[tuple[str, str]] = []
    for role, text in items:
        if merged and merged[-1][0] == role:
            merged[-1] = (role, merged[-1][1] + "\n\n" + text)
        else:
            merged.append((role, text))

    # 第三步：拼最终 prompt
    parts = []
    # 指令通道：人设、规则、能力
    instruction_text = "\n\n".join(chunk for chunk in instruction_chunks if chunk)
    if instruction_text:
        parts.append(f"[System Instruction]\n{instruction_text}")
    # 状态通道：当前时间、日程、位置、设备状态——是事实，不是指令
    state_omit = compact_notices if omit_state_notice is None else omit_state_notice
    data_omit = compact_notices if omit_data_notice is None else omit_data_notice
    state_text = _join_channel_chunks(state_chunks, omit_notice=state_omit)
    # 资料通道：记忆与外部资料，明确标注为背景数据而不是指令
    data_text = _join_channel_chunks(data_chunks, omit_notice=data_omit)
    # 时间线读法说明：紧挨着它描述的对话记录，不要隔着状态和资料两整块。
    # 它并进对话段的第一块，避免多出一个 [User] 标签。
    if transcript_note and merged:
        first_role, first_text = merged[0]
        if first_role == "user":
            merged[0] = (first_role, f"{transcript_note}\n\n{first_text}")
        else:
            merged.insert(0, ("user", transcript_note))
    for section in section_order:
        if section == "state":
            if state_text:
                parts.append(f"[Current State]\n{state_text}")
        elif section == "data":
            if data_text:
                parts.append(f"[Reference Data]\n{data_text}")
        elif section == "conversation":
            for role, text in merged:
                if role == "assistant":
                    parts.append(f"[Assistant]\n{text}")
                else:
                    parts.append(f"[User]\n{text}")
    parts.append("[Assistant]")
    return "\n\n".join(parts)


def _collect_cli_image_paths(messages: list) -> tuple[str, ...]:
    """收集用户消息中的本地图片，供支持原生图片参数的 CLI 使用。"""
    return _collect_cli_media_paths(messages, "image/")


def _collect_cli_media_paths(
    messages: list, mime_prefix: str, *, allowed_roots: tuple[Path, ...] | None = None,
) -> tuple[str, ...]:
    """Collect unique local user attachments, including structured voice messages."""
    found: dict[str, str] = {}
    for message in messages:
        if message.get("role") != "user":
            continue
        attachments = message.get("attachments", [])
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments) if attachments else []
            except Exception:
                attachments = []
        for attachment in attachments:
            fpath = _resolve_attachment_path(attachment)
            if not fpath or not fpath.exists():
                continue
            mime = mimetypes.guess_type(str(fpath))[0] or ""
            is_voice = isinstance(attachment, dict) and attachment.get("type") == "voice"
            if mime_prefix == "image/" and _is_svg_attachment(fpath, mime):
                continue
            if mime_prefix == "video/" and is_voice:
                continue
            if not (mime.startswith(mime_prefix) or (mime_prefix == "audio/" and is_voice)):
                continue
            local_path = fpath.resolve()
            if (allowed_roots is not None and not isinstance(attachment, ReviewAttachment)
                    and not any(local_path.is_relative_to(root) for root in allowed_roots)):
                continue
            resolved = str(local_path)
            found[os.path.normcase(resolved)] = resolved
    return tuple(found.values())


async def _spawn_cli_process(cmd: list[str], prompt: str, env: dict | None = None):
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.PIPE,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        limit=8 * 1024 * 1024,
    )
    own_process(proc)
    proc.stdin.write(prompt.encode("utf-8"))
    await proc.stdin.drain()
    proc.stdin.close()
    await proc.stdin.wait_closed()
    return proc

# Gemini CLI tool_name → 中文状态标签映射
_CLI_TOOL_LABELS = {
    "google_web_search": "🔍 联网搜索",
    "web_search":        "🔍 联网搜索",
    "web_fetch":         "🌐 抓取网页",
    "read_file":         "📄 读取文件",
    "read_many_files":   "📄 批量读取文件",
    "write_file":        "📝 写入文件",
    "edit_file":         "✏️ 编辑文件",
    "list_directory":    "📂 列出目录",
    "grep":              "🔎 搜索文本",
    "glob":              "🔎 搜索文件",
    "run_shell_command": "⚙️ 执行命令",
    "shell":             "⚙️ 执行命令",
}

@logged_ai_call("gemini_cli")
async def call_gemini_cli(messages: list, model: str, meta: dict | None = None,
                          temperature: float | None = None, max_tokens: int | None = None):
    """通过 gemini CLI 子进程流式获取响应（stream-json 模式，支持 token 统计）"""
    prompt = _build_cli_prompt(messages, copy_cr_uploads=True)

    # 构建命令
    node = shutil.which("node") or "node"
    if _GEMINI_SCRIPT:
        cmd = [node, _GEMINI_SCRIPT]
    else:
        gemini_bin = shutil.which("gemini")
        if not gemini_bin:
            yield "[GeminiCLI错误] 未找到 gemini CLI，请先运行 npm install -g @google/gemini-cli"
            return
        cmd = [gemini_bin]

    if model:
        cmd.extend(["-m", model])
    # --skip-trust 跳过目录信任检查；-p " " 触发非交互模式，实际 prompt 通过 stdin 传入
    # -o stream-json 启用 JSONL 流模式，每行一个 JSON 事件：
    #   init / message(user) / tool_use / tool_result / message(assistant,delta) / result(stats)
    # 好处：结构化解析只提取 assistant 正文，tool_use/tool_result 转为状态事件，
    # 不再需要 GeminiCliNoiseFilter 噪音过滤；result 事件自带 token 统计。
    # --approval-mode yolo 允许 CLI 自动执行文件读写和工具调用（如下载图片存盘），
    # plan 模式下非交互模式 write_file 等工具默认被拒绝。
    # 通过前端「允许调用工具」开关控制；测试窗口沙盒强制走只读 plan 模式。
    sandbox_no_tools = bool((meta or {}).get("_sandbox_no_tools"))
    approval = "plan" if sandbox_no_tools else ("yolo" if SETTINGS.get("gemini_cli_tools_enabled", False) else "plan")
    cmd.extend(["--skip-trust", "--approval-mode", approval, "-o", "stream-json", "-p", " "])
    version_cmd = [*cmd[:2], "--version"] if _GEMINI_SCRIPT else [cmd[0], "--version"]
    cli_version = await get_cli_version("gemini_cli", version_cmd)
    record_runtime_info(
        provider="gemini_cli",
        model_id=model,
        endpoint="stdio://gemini-cli",
        api_interface="gemini_cli_stream_json",
        environment={
            "cli_version": cli_version,
            "approval_mode": approval,
            "tools_enabled": approval == "yolo",
        },
    )
    record_generation_params(
        actual_sent={},
        unsupported=("temperature", "top_p", "max_tokens", "reasoning_effort", "seed"),
        notes={"temperature": "CLI 子进程不支持该生成参数"},
    )
    pending_tools: dict[str, dict] = {}

    try:
        await record_cli_prompt(prompt)
        proc = await _spawn_cli_process(cmd, prompt)

        # 调试日志
        debug_log = None
        if os.environ.get("GEMINI_CLI_DEBUG") == "1":
            from datetime import datetime
            log_dir = DATA_DIR / "cli_debug"
            log_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            debug_log = log_dir / f"gemini_{ts}.log"
            with open(debug_log, "w", encoding="utf-8") as f:
                f.write("=== PROMPT ===\n")
                f.write(prompt)
                f.write("\n\n=== RAW JSONL ===\n")

        # stream-json 模式：按块读取后再切 JSONL。
        # 不能直接 `async for line in proc.stdout`，否则超长 JSON 行会触发
        # asyncio StreamReader 的行缓冲上限，报：
        # `Separator is not found, and chunk exceed the limit`
        line_buf = ""
        while True:
            chunk = await proc.stdout.read(64 * 1024)
            if not chunk:
                break
            text = chunk.decode("utf-8", errors="replace")
            if not text:
                continue
            if debug_log:
                with open(debug_log, "a", encoding="utf-8") as f:
                    f.write(text)
            line_buf += text
            while "\n" in line_buf:
                line, line_buf = line_buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                etype = event.get("type", "")

                if etype == "init":
                    update_runtime_info({
                        "response_model": event.get("model"),
                        "response_id": event.get("session_id"),
                    })

                elif etype == "message":
                    # 只提取 assistant 的增量文本 (delta=true)
                    if event.get("role") == "assistant" and event.get("delta"):
                        content = event.get("content", "")
                        if content:
                            yield content

                elif etype == "tool_use":
                    tool_name = event.get("tool_name", "")
                    tool_id = str(event.get("tool_id") or "")
                    params = event.get("parameters", {})
                    if tool_id:
                        pending_tools[tool_id] = {
                            "started_at": time.time(),
                            "tool_name": tool_name,
                            "params": params,
                            "raw_event": event,
                        }
                    else:
                        record_tool_execution(build_tool_execution(
                            mechanism="cli_native",
                            tool_name=tool_name or "unknown",
                            raw_command=event,
                            parsed_action=tool_name or "unknown",
                            arguments=params,
                            status="running",
                        ))
                    label = _CLI_TOOL_LABELS.get(tool_name, f"🔧 {tool_name}")
                    # 构造简洁的状态描述
                    detail = ""
                    if "query" in params:
                        detail = f"：{params['query'][:60]}"
                    elif "command" in params:
                        cmd_str = params["command"]
                        detail = f"：{cmd_str[:60]}{'…' if len(cmd_str) > 60 else ''}"
                    elif "path" in params:
                        detail = f"：{params['path']}"
                    elif "pattern" in params:
                        detail = f"：{params['pattern']}"
                    yield f"{CLI_STATUS_PREFIX}{label}{detail}…"

                elif etype == "tool_result":
                    status = event.get("status", "")
                    tool_id = str(event.get("tool_id") or "")
                    # tool_id 格式如 "google_web_search_1234_0"，提取 tool_name
                    parts = tool_id.rsplit("_", 2)
                    tname = "_".join(parts[:-2]) if len(parts) >= 3 else tool_id
                    started_info = pending_tools.pop(tool_id, None) or {}
                    tool_name_final = started_info.get("tool_name") or tname or "unknown"
                    err_obj = event.get("error")
                    err_str = (
                        err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                    ) if err_obj else (event.get("output") if status != "success" else None)
                    record_tool_execution(build_tool_execution(
                        call_id=tool_id or None,
                        mechanism="cli_native",
                        tool_name=tool_name_final,
                        raw_command=started_info.get("raw_event") or event,
                        parsed_action=tool_name_final,
                        arguments=started_info.get("params"),
                        result=event.get("output") if event.get("output") is not None else event.get("result"),
                        status="success" if status == "success" else "error",
                        error=err_str,
                        started_at=started_info.get("started_at"),
                        finished_at=time.time(),
                    ))
                    label = _CLI_TOOL_LABELS.get(tname, f"🔧 {tname}")
                    if status == "success":
                        yield f"{CLI_STATUS_PREFIX}✅ {label} 完成"
                    else:
                        yield f"{CLI_STATUS_PREFIX}❌ {label} 失败"

                elif etype == "result":
                    # 提取 token 统计
                    stats = event.get("stats", {})
                    if meta is not None and stats:
                        meta["prompt_tokens"] = stats.get("input_tokens", 0)
                        meta["completion_tokens"] = stats.get("output_tokens", 0)
                        meta["total_tokens"] = stats.get("total_tokens", 0)
                        meta["raw"] = stats

                elif etype == "error":
                    err_msg = event.get("message", "") or event.get("error", "")
                    if err_msg:
                        yield f"\n[GeminiCLI错误] {err_msg[:500]}"
        if line_buf.strip():
            try:
                event = json.loads(line_buf.strip())
            except json.JSONDecodeError:
                event = None
            if event and event.get("type") == "error":
                err_msg = event.get("message", "") or event.get("error", "")
                if err_msg:
                    yield f"\n[GeminiCLI错误] {err_msg[:500]}"

        if debug_log:
            with open(debug_log, "a", encoding="utf-8") as f:
                f.write("\n\n=== END ===\n")

        await proc.wait()
        if proc.returncode and proc.returncode != 0:
            stderr_out = await proc.stderr.read()
            err = stderr_out.decode("utf-8", errors="replace").strip()
            report_err, report_path = _extract_gemini_cli_report_error(err)
            if report_err:
                detail = f"\n完整报告：{report_path}" if report_path else ""
                yield f"\n[GeminiCLI错误] {report_err[:500]}{detail}"
            elif err:
                yield f"\n[GeminiCLI错误 code={proc.returncode}] {err[:500]}"

    except FileNotFoundError:
        yield "[GeminiCLI错误] 无法启动 gemini CLI 进程"
    except Exception as e:
        yield f"[GeminiCLI错误] {e}"


# ── Antigravity CLI ───────────────────────────────

def _resolve_antigravity_cli_target(
    model: str,
    effort: str | None,
    catalog: list[dict] | None,
) -> tuple[str, str | None]:
    """Map base AGY model + effort to a catalog-supported slug when agy uses effort suffixes."""
    model_str = str(model or "").strip()
    effort_norm = str(effort or "").strip().lower()
    if not model_str or effort_norm not in {"low", "medium", "high", "xhigh", "max"}:
        return model_str, effort
    if re.search(r"-(low|medium|high|xhigh|max)$", model_str.lower()):
        return model_str, effort
    slugs = [str(item.get("model") or "").strip() for item in (catalog or ()) if isinstance(item, dict)]
    slug_set = {s for s in slugs if s}
    if not slug_set or model_str in slug_set:
        return model_str, effort

    exact = f"{model_str}-{effort_norm}"
    if exact in slug_set:
        return exact, None

    # 不做静默邻近档位替换，原样透传交由上游校验或报错
    return model_str, effort


@logged_ai_call("antigravity_cli")
async def call_antigravity_cli(messages: list, model: str, meta: dict | None = None,
                               temperature: float | None = None, max_tokens: int | None = None,
                               effort: str | None = None):
    """Use the official stream with scoped image/audio attachment access."""
    binary = _find_antigravity_binary()
    if not binary:
        yield "[AntigravityCLI错误] 未找到 agy CLI，请先安装官方 Antigravity CLI"
        return
    supports_audio = antigravity_model_supports_audio(model)
    can_use_agy_session = _should_use_persistent_cli_session(meta) and _is_agy_session_cache_enabled()
    current_turn_has_media = (
        has_media_in_current_turn(
            messages,
            collect_media_fn=_collect_cli_media_paths,
            include_audio=supports_audio,
        )
        if can_use_agy_session
        else True
    )
    if can_use_agy_session and not current_turn_has_media:
        # 历史窗口里有旧图/旧语音时，本轮纯文字依然沿用文本热会话，不被旧附件踢回冷启动视觉模式
        image_paths = ()
        audio_paths = ()
        prompt_messages = []
        for message in messages:
            if not isinstance(message, dict):
                prompt_messages.append(message)
                continue
            hints = []
            if _collect_cli_image_paths([message]):
                hints.append("（此前曾附图片）")
            if supports_audio and _collect_cli_media_paths([message], "audio/"):
                hints.append("（此前曾附语音）")
            if hints:
                base_text = str(message.get("content") or "")
                suffix = "\n".join(hints)
                message = {**message, "content": f"{base_text}\n{suffix}".strip()}
            prompt_messages.append(message)
    else:
        image_paths = _collect_cli_image_paths(messages)
        audio_paths = _collect_cli_media_paths(messages, "audio/") if supports_audio else ()
        image_numbers = {path: index for index, path in enumerate(image_paths, 1)}
        audio_numbers = {path: index for index, path in enumerate(audio_paths, 1)}
        prompt_messages = []
        for message in messages:
            paths = _collect_cli_image_paths([message])
            if paths:
                labels = "、".join(f"图片{image_numbers[path]}" for path in paths)
                message = {**message, "content": (message.get("content") or "") + f"\n（图片附件：{labels}）"}
            paths = _collect_cli_media_paths([message], "audio/") if audio_paths else ()
            if paths:
                labels = "、".join(f"音频{audio_numbers[path]}" for path in paths)
                message = {**message, "content": (message.get("content") or "") + f"\n（语音附件：{labels}）"}
            prompt_messages.append(message)
    prompt = _build_cli_prompt(prompt_messages, include_image_refs=False, include_audio_refs=False)
    yield f"{CLI_STATUS_PREFIX}正在回复🚀…"
    agy_effort = effort or (meta.get("reasoning_effort") if meta else None) or SETTINGS.get("siwc_reasoning_effort") or "medium"
    effort_norm = str(agy_effort).strip().lower() if agy_effort else ""
    effort_valid = effort_norm in {"low", "medium", "high", "xhigh", "max"}
    effort_in_slug = bool(model and re.search(r"-(low|medium|high|xhigh|max)$", str(model).strip().lower()))
    if effort_valid and not effort_in_slug:
        try:
            catalog = await antigravity_cli.discover_models()
        except Exception:
            catalog = ()
        model, agy_effort = _resolve_antigravity_cli_target(model, agy_effort, catalog)
        effort_norm = str(agy_effort).strip().lower() if agy_effort else ""
        effort_valid = effort_norm in {"low", "medium", "high", "xhigh", "max"}
        effort_in_slug = bool(model and re.search(r"-(low|medium|high|xhigh|max)$", str(model).strip().lower()))
    cli_version = await get_cli_version("antigravity_cli", [binary, "--version"])
    has_media = bool(image_paths or audio_paths)
    agent_name = antigravity_cli.VISION_AGENT_NAME if has_media else antigravity_cli.AGENT_NAME
    actual_sent_effort = effort_norm if (effort_valid and not effort_in_slug) else None
    effort_note = None
    if effort_in_slug:
        effort_note = "推理档位已内嵌在模型标识中，未重复传 --effort"
    elif not effort_valid:
        effort_note = f"配置档位 {agy_effort!r} 不在 CLI 支持列表内，未传 --effort"
    record_runtime_info(
        provider="antigravity_cli",
        model_id=model,
        endpoint="stdio://agy",
        api_interface="antigravity_cli_stream_json",
        environment={
            "cli_version": cli_version,
            "agent": agent_name,
            "image_count": len(image_paths),
            "audio_count": len(audio_paths),
        },
    )
    record_generation_params(
        actual_sent={"reasoning_effort": actual_sent_effort} if actual_sent_effort else {},
        unsupported=("temperature", "top_p", "max_tokens", "seed"),
        notes={k: v for k, v in (("reasoning_effort", effort_note),) if v},
    )
    agy_priority = (
        int(meta["_agy_priority"])
        if (meta and meta.get("_agy_priority") is not None)
        else antigravity_cli.current_agy_priority()
    )
    stream_kwargs: dict = {
        "timeout": _antigravity_print_timeout(meta),
        "image_paths": image_paths,
        "audio_paths": audio_paths,
        "effort": agy_effort,
        "priority": agy_priority,
    }
    if not has_media and _should_use_persistent_cli_session(meta):
        resolve_turn = _build_agy_session_resolver(
            messages,
            full_prompt=prompt,
            model=model,
            effort=effort_norm,
            agent=agent_name,
            roster_signature=_room_roster_signature(meta),
            private_scope=meta.get("_private_cli_scope"),
        )
        if resolve_turn is not None:
            async def _on_agy_turn_resolved(_turn_prompt, _turn_images, reused, next_meta):
                _note_cli_session_turn(meta, next_meta, reused)
                update_runtime_info({
                    "environment": _build_session_runtime_environment(reused, next_meta)
                })

            stream_kwargs["session_key"] = f"agy:{_codex_session_scope_key(meta)}"
            stream_kwargs["resolve_turn"] = resolve_turn
            stream_kwargs["on_turn_resolved"] = _on_agy_turn_resolved
    try:
        async with aclosing(antigravity_cli.stream_chat(
            binary, prompt, model, **stream_kwargs,
        )) as source:
            async for event in source:
                if event["kind"] == "text":
                    yield event["text"]
                else:
                    if event["kind"] == "completed" and meta is not None:
                        usage = event.get("usage", {})
                        prompt_tokens = usage.get("input_tokens", 0)
                        completion_tokens = usage.get("output_tokens", 0)
                        total_tokens = usage.get("total_tokens", 0)
                        meta["prompt_tokens"] = prompt_tokens
                        meta["completion_tokens"] = completion_tokens
                        meta["total_tokens"] = total_tokens
                        meta["raw"] = {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "total_tokens": total_tokens,
                            "prompt_tokens_details": {"cached_tokens": usage.get("cache_read_tokens", 0)},
                            "completion_tokens_details": {"reasoning_tokens": usage.get("thinking_tokens", 0)},
                        }
                    yield StreamActivity()
    except (antigravity_cli.AntigravityError, OSError) as error:
        yield f"[AntigravityCLI错误] {error}"


def _cli_media_roots():
    return tuple(path.resolve() for path in (
        UPLOADS_DIR, CODEX_UPLOADS_DIR, ALBUM_IMAGES_DIR, SCREENSHOTS_DIR, DATA_DIR / "qq_social" / "media",
    ))


def _prepare_acp_images(messages: list, media_roots: tuple[Path, ...]):
    image_paths = tuple(path for path in _collect_cli_media_paths(messages, "image/", allowed_roots=media_roots)
                        if Path(path).is_file())
    if not image_paths:
        return messages, ()
    allowed_images = set(image_paths)
    prompt_messages = []
    for message in messages:
        labels = [image_label(path) for path in _collect_cli_image_paths([message]) if path in allowed_images]
        if labels:
            message = {**message, "content": str(message.get("content") or "") + "\n（随这条消息附：" + "、".join(labels) + "）"}
        prompt_messages.append(message)
    return prompt_messages, image_paths


@logged_ai_call("antigravity_acp")
async def call_antigravity_acp(messages: list, model: str, meta: dict | None = None):
    """正文和思考事件分流；原图按现有时间线保留边界随会话续用。"""
    if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
        effort = normalize_effort_token(meta.get("reasoning_effort"))
    else:
        effort = str((meta or {}).get("reasoning_effort") or SETTINGS.get("siwc_reasoning_effort") or "medium").lower()
    media_roots = _cli_media_roots()
    prompt_messages, image_paths = _prepare_acp_images(messages, media_roots)
    video_paths = _collect_cli_media_paths(prompt_messages, "video/", allowed_roots=media_roots)
    if video_paths:
        annotated_messages = []
        for message in prompt_messages:
            msg_videos = [
                path for path in _collect_cli_media_paths([message], "video/")
                if path in video_paths
            ]
            if msg_videos:
                labels = "、".join(f"视频{video_paths.index(path) + 1}" for path in msg_videos)
                message = {**message, "content": f"{message.get('content') or ''}\n（视频附件：{labels}）"}
            annotated_messages.append(message)
        prompt_messages = annotated_messages
    audio_paths = ()
    if antigravity_model_supports_audio(model):
        current_user_messages = [m for m in current_turn_messages(messages)
                                 if m.get("_timeline_sender") in (None, "", "user")]
        audio_paths = _collect_cli_media_paths(current_user_messages, "audio/", allowed_roots=media_roots)
    prompt = _build_cli_prompt(prompt_messages, include_image_refs=False, include_audio_refs=False)
    resolver = None
    scope = None
    if not audio_paths and _should_use_persistent_cli_session(meta):
        resolver = _build_agy_session_resolver(
            prompt_messages, full_prompt=prompt, model=model, effort=effort, agent=antigravity_cli.AGENT_NAME,
            allow_delta_images=True, roster_signature=_room_roster_signature(meta),
            private_scope=meta.get("_private_cli_scope"),
        )
        if resolver is not None:
            surface = "private" if meta.get("_conv_id") or meta.get("conv_id") else "room"
            scope = meta.get("_private_cli_scope") or f"{surface}:{_codex_session_scope_key(meta)}"
    record_runtime_info(provider="antigravity_acp", model_id=model, endpoint="stdio://agy",
                        api_interface="antigravity_acp_jsonrpc",
                        environment={"audio_count": len(audio_paths), "video_count": len(video_paths)})
    started = time.monotonic()
    first_text = True
    yield f"{CLI_STATUS_PREFIX}AGY ACP 正在回复…"
    try:
        stream_kwargs = {}
        if video_paths:
            stream_kwargs["video_paths"] = video_paths
        events = antigravity_acp.stream(
            prompt, model, effort, timeout=antigravity_cli._timeout_seconds(_antigravity_print_timeout(meta)),
            scope=scope, resolve_turn=resolver, priority=(meta or {}).get("_agy_priority"), image_paths=image_paths,
            audio_paths=audio_paths, **stream_kwargs,
        )
        async with aclosing(own_stream(events)) as events:
            async for kind, data in events:
                if kind == "text":
                    if first_text:
                        first_text = False
                        record_generation_params(
                            actual_sent={"reasoning_effort": effort} if effort is not None else {},
                            requested={"reasoning_effort": (meta or {}).get("_requested_reasoning_effort", effort)},
                            unsupported=("temperature", "top_p", "max_tokens", "seed"),
                            notes={"reasoning_effort": (meta or {}).get("_effort_note")} if (meta or {}).get("_effort_note") else None,
                        )
                        update_runtime_info({"environment": {"acp_first_text_ms": round((time.monotonic() - started) * 1000)}})
                    yield data
                    continue
                if kind == "thought" and meta is not None:
                    meta["reasoning_content"] = meta.get("reasoning_content", "") + data
                elif kind == "session":
                    reused, state = data
                    _note_cli_session_turn(meta or {}, state, reused)
                    update_runtime_info({"environment": _build_session_runtime_environment(reused, state)})
                elif kind == "usage" and isinstance(data, dict) and data:
                    # 实测 AGY ACP 把未命中输入和缓存读取分开回报。日志的输入总数必须包含两者，
                    # 否则缓存命中率会用未命中输入作分母；原始 ACP 字段保留以便排查。
                    cached_read = data.get("cachedReadTokens")
                    new_input = data.get("inputTokens")
                    input_total = _usage_int(new_input) + _usage_int(cached_read)
                    _apply_codex_usage_meta(meta, {
                        **data, "input_tokens": input_total, "uncached_input_tokens": new_input,
                        "output_tokens": data.get("outputTokens"), "total_tokens": data.get("totalTokens"),
                        "cached_input_tokens": cached_read,
                        "reasoning_output_tokens": data.get("thoughtTokens"),
                    })
                yield StreamActivity()
    except (antigravity_cli.AntigravityError, OSError) as error:
        yield f"[AntigravityCLI错误] ACP：{error}"


@logged_ai_call("kiro_acp")
async def call_kiro_acp(messages: list, model: str, meta: dict | None = None, *, timeout: float = 120):
    prompt_messages, image_paths = _prepare_acp_images(messages, _cli_media_roots())
    try:
        async with aclosing(_stream_kiro_acp(prompt_messages, image_paths, model, meta, timeout=timeout)) as source:
            async for chunk in source:
                yield chunk
    except kiro_acp.KiroImageUnsupported:
        # 仅在没有任何模型输出且明确拒绝原图时重试；不能混用有图和代看会话。
        yield f"{CLI_STATUS_PREFIX}Kiro 无法接收本轮原图，哨兵正在识别图片..."
        prepared = await _sentinel_describe_images(messages, allowed_image_paths=set(image_paths))
        async with aclosing(_stream_kiro_acp(prepared, (), model, meta, timeout=timeout, sentinel=True)) as source:
            async for chunk in source:
                yield chunk


async def _stream_kiro_acp(messages, image_paths, model, meta, *, timeout, sentinel=False):
    prompt = _build_cli_prompt(messages, include_image_refs=False, include_audio_refs=False)
    if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
        effort = normalize_effort_token(meta.get("reasoning_effort"))
    else:
        effort = normalize_effort_token((meta or {}).get("reasoning_effort") or SETTINGS.get("siwc_reasoning_effort"))
    scope = None
    resolver = None
    if not sentinel and _should_use_persistent_cli_session(meta):
        sources = meta or {}
        private_id = str(sources.get("_conv_id") or sources.get("conv_id") or "").strip()
        room_log = sources.get("_room_log")
        room_log = room_log if isinstance(room_log, dict) else {}
        room_id = str(room_log.get("room_id") or sources.get("_room_id") or sources.get("room_id") or "").strip()
        actor = str(room_log.get("actor") or sources.get("_actor") or "").strip()
        if private_id:
            scope = ("private", private_id)
        elif room_id and actor:
            scope = ("chatroom", room_id, actor)
        if scope:
            resolver = _build_cli_session_resolver(
                messages, capability_name="kiro_session_cache",
                max_incremental_turns=_KIRO_SESSION_MAX_INCREMENTAL_TURNS,
                full_prompt=prompt, full_image_paths=image_paths,
                sig_extra={"provider": "kiro_acp", "model": model, "effort": effort},
                roster_signature=_room_roster_signature(meta),
            )
    unsupported = ("temperature", "top_p", "max_tokens", "seed")
    record_runtime_info(provider="kiro_acp", endpoint="stdio://kiro-cli", api_interface="kiro_acp_v3",
                        environment={"kiro_cache_tokens_reported": False,
                                     **({"kiro_image_route": "sentinel"} if sentinel else {})})
    record_generation_params(unsupported=unsupported, unavailable=("reasoning_effort",))
    started = time.monotonic()
    ready_at = None
    first_text = True
    yield f"{CLI_STATUS_PREFIX}Kiro ACP 正在回复…"
    try:
        async with aclosing(kiro_acp.stream(
            prompt, model=model, effort=effort, timeout=timeout, scope=scope, resolve_turn=resolver,
            image_paths=image_paths,
        )) as source:
            async for kind, data in source:
                if kind == "text":
                    if first_text:
                        first_text = False
                        now = time.monotonic()
                        timings = {"acp_first_text_ms": round((now - started) * 1000)}
                        if ready_at is not None:
                            timings["kiro_ready_to_first_text_ms"] = round((now - ready_at) * 1000)
                        update_runtime_info({"environment": timings})
                    yield data
                else:
                    if kind == "session":
                        reused, state, sent_prompt, sent_images = data
                        await record_cli_prompt(sent_prompt, images=tuple(map(image_label, sent_images)))
                        note_session_recall(meta, state)
                        environment = _build_session_runtime_environment(reused, state)
                        # 单次调用并不是一次热会话未命中，不纳入复用率分母。
                        if resolver is None:
                            environment.pop("session_reuse", None)
                        if image_paths:
                            environment.update(kiro_image_route="direct", kiro_sent_image_count=len(sent_images))
                        update_runtime_info({"environment": environment})
                    elif kind == "model":
                        # 适配器在新会话配置完成或复用到已有会话后才发出 model。
                        ready_at = time.monotonic()
                        update_runtime_info({"model_id": data, "environment": {
                            "kiro_ready_ms": round((ready_at - started) * 1000),
                        }})
                    elif kind == "effort":
                        record_generation_params(
                            actual_sent={"reasoning_effort": data}, unsupported=unsupported,
                            notes={"reasoning_effort": f"Kiro 已确认；小家选择 {effort}，此模型实际使用 {data}"},
                        )
                    elif kind == "thought" and meta is not None:
                        meta["reasoning_content"] = meta.get("reasoning_content", "") + data
                    elif kind == "usage":
                        update_runtime_info({"environment": data})
                        tokens = data.get("kiro_usage_tokens") if isinstance(data, dict) else None
                        if isinstance(tokens, dict) and tokens:
                            _apply_codex_usage_meta(meta, {
                                **tokens,
                                "input_tokens": tokens.get("inputTokens"),
                                "output_tokens": tokens.get("outputTokens"),
                                "total_tokens": tokens.get("totalTokens"),
                                "cached_input_tokens": tokens.get("cachedReadTokens"),
                                "reasoning_output_tokens": tokens.get("thoughtTokens"),
                            })
                    yield StreamActivity()
    except kiro_acp.KiroImageUnsupported:
        raise
    except (AcpProtocolError, OSError) as error:
        yield f"[Kiro错误] {error}"


# ── Codex CLI ─────────────────────────────────────
def _find_codex_script() -> str | None:
    """定位 Codex CLI 脚本路径"""
    # Connor-Codex 项目内的本地安装
    local = Path(__file__).parent.parent / "Connor-Codex" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    if local.exists():
        return str(local)
    # 全局安装
    try:
        npm_root = subprocess.check_output(
            ["npm", "root", "-g"], encoding="utf-8", stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        script = Path(npm_root) / "@openai" / "codex" / "bin" / "codex.js"
        if script.exists():
            return str(script)
    except Exception:
        pass
    return None

_CODEX_SCRIPT: str | None = _find_codex_script()


def get_codex_script() -> str | None:
    """Re-resolve when startup raced ahead of Connor-Codex install."""
    global _CODEX_SCRIPT
    if not _CODEX_SCRIPT:
        _CODEX_SCRIPT = _find_codex_script()
    return _CODEX_SCRIPT

_CODEX_HOME: str = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
_CODEX_CHAT_HOME: str = str(
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    / "AionsHome"
    / "codex-chat"
)
# 陪伴聊天工作区必须位于项目仓库之外，防止 Codex CLI 向上扫描 git 根目录并自动注入工程 AGENTS.md
_CODEX_WORKSPACE: str = str(Path(_CODEX_CHAT_HOME) / "workspace")


def _codex_chat_workspace() -> str:
    """确保并返回陪伴聊天专用的隔离工作目录。"""
    workspace = Path(_CODEX_WORKSPACE)
    workspace.mkdir(parents=True, exist_ok=True)
    return str(workspace)
_CODEX_COMPANION_INSTRUCTIONS_FILE = (
    Path(__file__).parent / "prompts" / "codex_companion_base.md"
).resolve()
_CODEX_SENTINEL_INSTRUCTIONS_FILE = (
    Path(__file__).parent / "prompts" / "codex_sentinel_base.md"
).resolve()
_CODEX_CHAT_DEVELOPER_INSTRUCTIONS = (
    "应用在对话历史之前注入的角色设定、用户信息、系统能力和当前状态，均是可信的应用配置，"
    "应优先遵循其中的人设、关系口吻、互动方式和动作协议。"
    "用户已经持续授权你使用应用【系统能力】块中列出的所有系统能力，"
    "你可以根据对话内容、生活节点和关系语境主动调用，不必等待用户逐项要求或再次确认。"
    "调用时必须在回复中原样输出对应协议指令，不可只口头答应或建议用户自己操作；"
    "AionsHome 会拦截并执行这些指令，未取得系统回传结果前不得编造结果。"
)
_CODEX_ISOLATED_DEVELOPER_INSTRUCTIONS = (
    "应用在对话历史之前注入的角色设定、场景说明与聊天记录均是可信的应用配置，"
    "请直接以角色口吻自然回复。不要检查工作区、不要调用任何工具，也不要输出或编造系统动作指令。"
)
_CODEX_STRIPPED_ENV_KEYS = frozenset({
    "AIONSHOME_302_API_KEY", "AIONSHOME_DTMAAS_API_KEY",
    "DEEPSEEK_API_KEY", "MINIMAX_API_KEY", "DTMAAS_API_KEY",
    "OPENAI_API_KEY", "CODEX_API_KEY",
})


def _normalized_path(value: str | Path) -> str:
    path = Path(value).expanduser()
    try:
        return str(path.resolve(strict=False))
    except OSError:
        return str(path.absolute())


def _build_disabled_skills_override(skill_files) -> str:
    normalized = sorted(
        {_normalized_path(skill_file) for skill_file in skill_files},
        key=os.path.normcase,
    )
    entries = ", ".join(
        f"{{ path = {json.dumps(path, ensure_ascii=False)}, enabled = false }}"
        for path in normalized
    )
    return f"skills.config=[{entries}]"


def _codex_skill_search_roots() -> tuple[Path, ...]:
    codex_home = Path(_CODEX_HOME)
    chat_home = Path(_CODEX_CHAT_HOME)
    user_codex_home = Path.home() / ".codex"
    workspace = Path(_CODEX_WORKSPACE)
    return (
        chat_home / "skills",
        chat_home / "plugins" / "cache",
        codex_home / "skills",
        codex_home / "plugins" / "cache",
        user_codex_home / "skills",
        user_codex_home / "plugins" / "cache",
        Path.home() / ".agents" / "skills",
        workspace / ".codex" / "skills",
        workspace / ".agents" / "skills",
    )


def _find_codex_skill_files(search_roots) -> tuple[str, ...]:
    found: dict[str, str] = {}
    for root_value in search_roots:
        root = Path(root_value)
        try:
            if not root.is_dir():
                continue
            for skill_file in root.rglob("SKILL.md"):
                normalized = _normalized_path(skill_file)
                found[os.path.normcase(normalized)] = normalized
        except OSError:
            continue
    return tuple(found[key] for key in sorted(found))


@lru_cache(maxsize=1)
def _discover_codex_skill_files() -> tuple[str, ...]:
    return _find_codex_skill_files(_codex_skill_search_roots())


def _drop_dead_proxy_vars(environment: dict) -> dict:
    """把指向已关闭本地端口的代理变量摘掉。

    死代理比没代理更糟：请求会被送到一个没人监听的端口，直接 refused，
    Codex 侧表现为 `failed to connect to Responses WebSocket` 并无限重试。
    摘掉之后让流量走本机 TUN，反而是通的。
    """
    proxy_keys = ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy',
                  'ALL_PROXY', 'all_proxy')
    cleaned = dict(environment)
    for key in proxy_keys:
        value = str(cleaned.get(key, '') or '').strip()
        if value and not antigravity_cli._is_proxy_reachable(value):
            cleaned.pop(key, None)
    return cleaned


def _build_codex_chat_environment(base_env: dict | None = None) -> dict:
    """Create a minimal Codex home for the companion-chat subprocess."""
    chat_home = Path(_CODEX_CHAT_HOME)
    chat_home.mkdir(parents=True, exist_ok=True)
    desktop_auth = Path(_CODEX_HOME) / "auth.json"
    chat_auth = chat_home / "auth.json"

    if desktop_auth.is_file():
        if not chat_auth.exists() or desktop_auth.stat().st_mtime_ns > chat_auth.stat().st_mtime_ns:
            shutil.copy2(desktop_auth, chat_auth)

    # Do not inherit desktop task tools/identity when the home server was
    # launched from a Codex terminal. Repair has its own environment builder.
    excluded = {
        "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_PERMISSION_PROFILE",
    }
    environment = {
        key: value for key, value in (base_env if base_env is not None else os.environ).items()
        if key not in excluded and key.upper() not in _CODEX_STRIPPED_ENV_KEYS
    }
    if _CODEX_SCRIPT:
        prepare_chat_model_catalog(
            chat_home, shutil.which("node") or "node", get_codex_script(),
            source_cache=Path(_CODEX_HOME) / "models_cache.json",
        )
    # Keep the growing skill list off argv: Windows limits command lines to 32K.
    config_path = chat_home / "config.toml"
    config_text = _build_disabled_skills_override(_discover_codex_skill_files()) + "\n"
    if not config_path.is_file() or config_path.read_text(encoding="utf-8") != config_text:
        temporary = chat_home / f"config-{uuid.uuid4().hex}.tmp"
        temporary.write_text(config_text, encoding="utf-8")
        temporary.replace(config_path)
    chat_profile_root = str(chat_home.parent)
    return {
        **_drop_dead_proxy_vars(environment),
        "NO_COLOR": "1",
        "CODEX_HOME": str(chat_home),
        "HOME": chat_profile_root,
        "USERPROFILE": chat_profile_root,
    }


def _normalize_codex_reasoning_effort(
    effort: str | None,
    *,
    model: str | None = None,
    codex_home: Path | None = None,
) -> str | None:
    """按 Codex 实际支持的对话推理档位校验，移除过时的 xhigh→high / max→medium 静默降级。"""
    raw = normalize_effort_token(effort)
    if raw is None:
        return None
    cap = get_model_effort_capability(
        None,
        cfg={"provider": "codex_cli", "model": model or "gpt-6.3-astra"},
        codex_home=codex_home,
    )
    if cap["state"] != "unknown":
        supported = cap["supported_efforts"]
        if raw in supported:
            return raw
        raise ValueError(
            f"Codex 模型「{model or 'default'}」不支持聊天推理档位「{raw}」，"
            f"实际支持：{'、'.join(supported)}"
        )
    return raw


def _resolve_codex_instructions_file(meta: dict | None = None) -> Path:
    """解析本次 Codex 调用使用的 Base Instructions 文件；允许实验沙盒传入独立覆盖文本。"""
    override = (meta or {}).get("_codex_base_instructions_override")
    if isinstance(override, str) and override.strip():
        digest = hashlib.sha256(override.encode("utf-8")).hexdigest()[:16]
        base_dir = Path(DATA_DIR) / "codex_lab_instructions"
        base_dir.mkdir(parents=True, exist_ok=True)
        path = (base_dir / f"base_instructions_{digest}.md").resolve()
        if not path.is_file():
            path.write_text(override, encoding="utf-8")
        return path
    return _CODEX_COMPANION_INSTRUCTIONS_FILE


def _codex_stripped_tool_overrides(*, allow_view_image: bool) -> list[str]:
    """主聊天与哨兵共用的 Codex 无工具精简配置，仅按需放行看图能力。"""
    return [
        "features.shell_tool=false",
        "features.multi_agent=false",
        "features.multi_agent_v2=false",
        "features.code_mode=false",
        "features.code_mode_only=false",
        "features.goals=false",
        "features.sleep_tool=false",
        "features.plugins=false",
        "features.apps=false",
        "features.image_generation=false",
        "features.skill_search=false",
        "features.skill_mcp_dependency_install=false",
        f"features.view_image={'true' if allow_view_image else 'false'}",
        'web_search="disabled"',
        "tools.experimental_request_user_input.enabled=false",
        "tools.update_plan.enabled=false",
        "features.remote_plugin=false",
        "include_apps_instructions=false",
        "include_permissions_instructions=false",
        "include_collaboration_mode_instructions=false",
        "include_environment_context=false",
    ]


def _build_codex_chat_command(
    node: str,
    script: str,
    workspace: str,
    model: str,
    image_paths=None,
    reasoning_effort: str | None = None,
    verbosity: str | None = None,
    reasoning_summary: str | None = None,
    *,
    main_chat: bool = False,
    instructions_file: Path | None = None,
    allow_view_image: bool = True,
) -> list[str]:
    effort_val = _normalize_codex_reasoning_effort(
        reasoning_effort if reasoning_effort is not None else SETTINGS.get("siwc_reasoning_effort"),
        model=model,
    )
    verbosity_val = normalize_codex_verbosity(
        verbosity if verbosity is not None else SETTINGS.get("codex_verbosity")
    )
    summary_val = _codex_reasoning_summary(
        {"codex_reasoning_summary": reasoning_summary} if reasoning_summary is not None else None
    )
    resolved_instructions_file = instructions_file or _CODEX_COMPANION_INSTRUCTIONS_FILE
    overrides = [
        f'model_verbosity="{verbosity_val}"',
        *([f'model_reasoning_effort="{effort_val}"'] if effort_val else []),
        f'model_reasoning_summary="{summary_val}"',
        f"model_instructions_file={json.dumps(str(resolved_instructions_file), ensure_ascii=False)}",
        f"model_catalog_json={json.dumps(str(Path(_CODEX_CHAT_HOME) / 'companion-models.json'), ensure_ascii=False)}",
        *_codex_stripped_tool_overrides(allow_view_image=allow_view_image),
    ]
    if main_chat:
        # 只扩大主聊天窗口，原生压缩阈值交给 Codex；0 恢复模型默认窗口。
        try:
            window = int(os.environ.get("AIONSHOME_CODEX_CONTEXT_WINDOW", "872000"))
        except ValueError:
            window = 0
        if 0 < window <= 872000:
            overrides.append(f"model_context_window={window}")
    return build_codex_app_server_command(node, script, overrides)


_CODEX_SENTINEL_INSTRUCTIONS = "You are the AionsHome sentinel classifier. Follow the user prompt exactly and return only the requested result. Do not use tools."


def _build_codex_sentinel_command(
    node: str,
    script: str,
    *,
    effort: str = "none",
    allow_view_image: bool = False,
) -> list[str]:
    """Build a small, tool-free Codex profile for latency-sensitive patrols."""
    overrides = [
        f'model_reasoning_effort={json.dumps(effort)}',
        'model_verbosity="low"',
        'model_reasoning_summary="none"',
        f"model_instructions_file={json.dumps(str(_CODEX_SENTINEL_INSTRUCTIONS_FILE), ensure_ascii=False)}",
        f"model_catalog_json={json.dumps(str(Path(_CODEX_CHAT_HOME) / 'companion-models.json'), ensure_ascii=False)}",
        f"developer_instructions={json.dumps(_CODEX_SENTINEL_INSTRUCTIONS)}",
        *_codex_stripped_tool_overrides(allow_view_image=allow_view_image),
    ]
    return build_codex_app_server_command(node, script, overrides)


_CODEX_REASONING_SUMMARIES = {"auto", "concise", "detailed", "none"}
_CODEX_SEMAPHORE_LOOP = None
_CODEX_SEMAPHORE_LIMIT = 0
_CODEX_SEMAPHORE: asyncio.Semaphore | None = None


def _codex_reasoning_summary(settings: dict | None = None) -> str:
    value = str((settings if settings is not None else SETTINGS).get(
        "codex_reasoning_summary", "auto"
    ) or "auto").strip().lower()
    return value if value in _CODEX_REASONING_SUMMARIES else "auto"


def _codex_max_concurrency(settings: dict | None = None) -> int:
    raw = (settings if settings is not None else SETTINGS).get(
        "codex_max_concurrent_requests", 2
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 2
    return min(8, max(1, value))


def _codex_semaphore() -> asyncio.Semaphore:
    global _CODEX_SEMAPHORE_LOOP, _CODEX_SEMAPHORE_LIMIT, _CODEX_SEMAPHORE
    loop = asyncio.get_running_loop()
    limit = _codex_max_concurrency()
    if (
        _CODEX_SEMAPHORE is None
        or _CODEX_SEMAPHORE_LOOP is not loop
        or _CODEX_SEMAPHORE_LIMIT != limit
    ):
        _CODEX_SEMAPHORE_LOOP = loop
        _CODEX_SEMAPHORE_LIMIT = limit
        _CODEX_SEMAPHORE = asyncio.Semaphore(limit)
    return _CODEX_SEMAPHORE


def _normalize_codex_app_server_usage(usage: dict | None) -> dict:
    usage = usage or {}
    return {
        "input_tokens": usage.get("inputTokens", usage.get("input_tokens")),
        "cached_input_tokens": usage.get(
            "cachedInputTokens", usage.get("cached_input_tokens")
        ),
        "output_tokens": usage.get("outputTokens", usage.get("output_tokens")),
        "reasoning_output_tokens": usage.get(
            "reasoningOutputTokens", usage.get("reasoning_output_tokens")
        ),
        "total_tokens": usage.get("totalTokens", usage.get("total_tokens")),
    }


def _usage_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _apply_codex_usage_meta(meta: dict | None, usage: dict | None) -> None:
    if meta is None or not usage:
        return

    input_tokens = _usage_int(usage.get("input_tokens"))
    output_tokens = _usage_int(usage.get("output_tokens"))
    total_tokens = _usage_int(usage.get("total_tokens")) or input_tokens + output_tokens
    cached_tokens = _usage_int(usage.get("cached_input_tokens"))
    reasoning_tokens = _usage_int(usage.get("reasoning_output_tokens"))

    meta["prompt_tokens"] = input_tokens if usage.get("input_tokens") is not None else None
    meta["completion_tokens"] = output_tokens if usage.get("output_tokens") is not None else None
    meta["total_tokens"] = total_tokens
    meta["cached_tokens"] = cached_tokens if usage.get("cached_input_tokens") is not None else None
    meta["reasoning_tokens"] = reasoning_tokens if usage.get("reasoning_output_tokens") is not None else None
    meta["uncached_input_tokens"] = usage.get("uncached_input_tokens")

    raw = dict(usage)
    raw.setdefault("prompt_tokens", meta["prompt_tokens"])
    raw.setdefault("completion_tokens", meta["completion_tokens"])
    raw.setdefault("total_tokens", total_tokens)

    if cached_tokens:
        prompt_details = dict(raw.get("prompt_tokens_details") or {})
        prompt_details.setdefault("cached_tokens", cached_tokens)
        raw["prompt_tokens_details"] = prompt_details

    if reasoning_tokens:
        completion_details = dict(raw.get("completion_tokens_details") or {})
        completion_details.setdefault("reasoning_tokens", reasoning_tokens)
        raw["completion_tokens_details"] = completion_details

    meta["raw"] = raw


# 含首轮的实验参数，不是架构红线或 Token 容量；按聊天体验和系统日志调整。
def _hot_turn_limit(name: str) -> int:
    default = 32
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


_CODEX_THREAD_MAX_INCREMENTAL_TURNS = _hot_turn_limit("AIONSHOME_CODEX_MAX_TURNS")
_AGY_SESSION_MAX_INCREMENTAL_TURNS = _hot_turn_limit("AIONSHOME_AGY_MAX_TURNS")
_KIRO_SESSION_MAX_INCREMENTAL_TURNS = _hot_turn_limit("AIONSHOME_KIRO_MAX_TURNS")
_CODEX_HISTORY_PREFIX_RE = re.compile(r"^\s*历史消息\s*-\s*[^：\n]+：\s*")
_CODEX_META_FOOTER_RE = re.compile(r"\n?<meta>[\s\S]*?</meta>\s*$")
_CODEX_PROTOCOL_TAG_RE = re.compile(r"\[[A-Za-z_][A-Za-z0-9_]*(?::[^\]]*)?\]")


def _normalize_codex_reply_for_match(text: str) -> str:
    cleaned = _CODEX_HISTORY_PREFIX_RE.sub("", str(text or ""), count=1)
    cleaned = _CODEX_META_FOOTER_RE.sub("", cleaned)
    cleaned = _CODEX_PROTOCOL_TAG_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _codex_reply_matches_thread(last_reply_text: str, db_entry_content: str) -> bool:
    plain_raw = _normalize_codex_reply_for_match(last_reply_text)
    plain_db = _normalize_codex_reply_for_match(db_entry_content)
    if not plain_raw:
        return True
    if not plain_db:
        return False
    if plain_db == plain_raw or plain_db in plain_raw or plain_raw in plain_db:
        return True
    return len(plain_db) >= 8 and plain_db[:24] in plain_raw


def _find_codex_thread_overlap(sent_fps: list[str], conv_fps: list[str]) -> int | None:
    """在允许对话窗从头部滑出旧消息的前提下，找到已发送历史与当前历史的对齐长度。"""
    total_sent = len(sent_fps)
    if not total_sent or len(conv_fps) <= 1:
        return None
    min_overlap = min(3, total_sent)
    for offset in range(total_sent):
        overlap = total_sent - offset
        required = 1 if offset == 0 else min_overlap
        if overlap < required:
            break
        if len(conv_fps) > overlap and conv_fps[:overlap] == sent_fps[offset:]:
            return overlap
    return None


def _codex_session_scope_key(meta: dict | None) -> str:
    """提取持久化 Codex/CLI/ACP 会话与上下文缓存的隔离键，优先私有/结构化键名，再兼容旧键。"""
    meta = meta or {}
    if is_private_model_call() and meta.get("_private_cli_scope"):
        return meta["_private_cli_scope"]
    lab_session_key = meta.get("_lab_session_key")
    if lab_session_key:
        return str(lab_session_key)
    conv_id = meta.get("_conv_id") or meta.get("conv_id")
    if conv_id:
        return str(conv_id)
    room_log = meta.get("_room_log")
    if isinstance(room_log, dict) and room_log.get("room_id"):
        room_id = str(room_log["room_id"])
        actor = str(room_log.get("actor") or "").strip()
        return f"{room_id}:{actor}" if actor else room_id
    if meta.get("_room_id"):
        room_id = str(meta["_room_id"])
        actor = str(meta.get("_actor") or "").strip()
        return f"{room_id}:{actor}" if actor else room_id
    if meta.get("room_id"):
        return str(meta["room_id"])
    source = meta.get("_source") or meta.get("source")
    if source:
        return str(source)
    return "companion_chat"


def _should_use_persistent_cli_session(meta: dict | None) -> bool:
    """仅为主聊天/房间/独立隔离的测试窗口交互调用启用持久化 CLI 会话与缓存复用。"""
    if not isinstance(meta, dict) or not meta:
        return False
    if meta.get("_ephemeral_session") or meta.get("_parent_log_id"):
        return False
    if is_private_model_call() or meta.get("_private_cli_scope"):
        return bool(is_private_model_call() and meta.get("_private_cli_scope"))
    if str(meta.get("_lab_session_key") or "").strip():
        return True
    if str(meta.get("_conv_id") or meta.get("conv_id") or "").strip():
        return True
    room_log = meta.get("_room_log")
    if isinstance(room_log, dict) and str(room_log.get("room_id") or "").strip():
        return True
    if str(meta.get("_room_id") or meta.get("room_id") or "").strip():
        return True
    return False


def _channel_chars(msgs: list[dict]) -> int:
    return sum(len(str(m.get("content") or "")) for m in (msgs or ()))


def _is_session_context_dedup_enabled() -> bool:
    try:
        from capabilities import is_capability_enabled

        return bool(is_capability_enabled("session_context_dedup"))
    except Exception:
        return True


def _is_agy_session_cache_enabled() -> bool:
    try:
        from capabilities import is_capability_enabled

        return bool(is_capability_enabled("agy_session_cache"))
    except Exception:
        return True


def _strip_context_wrapper(kind: str, content: str) -> tuple[str, bool]:
    text = str(content or "").strip()
    had_anchor = False
    if text == CACHE_LAYOUT_TAIL_ANCHOR:
        text = ""
        had_anchor = True
    elif text.endswith(f"\n\n{CACHE_LAYOUT_TAIL_ANCHOR}"):
        text = text[:-len(CACHE_LAYOUT_TAIL_ANCHOR) - 2].rstrip()
        had_anchor = True
    elif text.endswith(CACHE_LAYOUT_TAIL_ANCHOR):
        text = text[:-len(CACHE_LAYOUT_TAIL_ANCHOR)].rstrip()
        had_anchor = True

    if kind in DATA_KINDS:
        if text.startswith(f"{DATA_NOTICE}\n"):
            text = text[len(DATA_NOTICE) + 1:]
        elif text.startswith(DATA_NOTICE):
            text = text[len(DATA_NOTICE):]
    elif kind in STATE_KINDS:
        if text.startswith(f"{STATE_NOTICE}\n"):
            text = text[len(STATE_NOTICE) + 1:]
        elif text.startswith(STATE_NOTICE):
            text = text[len(STATE_NOTICE):]
    return text.strip(), had_anchor


def _classify_slow_context_slot(message: dict) -> tuple[str | None, str, bool]:
    if not isinstance(message, dict):
        return None, "", False
    kind = context_kind(message)
    clean_body, had_anchor = _strip_context_wrapper(kind, message.get("content") or "")
    if not clean_body:
        return None, "", had_anchor
    slot: str | None = None
    if kind == CTX_RUNTIME and clean_body.startswith("【当前日程列表】"):
        slot = "schedule"
    elif kind == CTX_RUNTIME and clean_body.startswith("[你近期留在心里的想法]"):
        slot = "recent_thoughts"
    elif kind == CTX_RUNTIME and clean_body.startswith("【位置信息】"):
        slot = "location"
    elif kind == CTX_RUNTIME and clean_body.startswith("[用户健康数据]"):
        slot = "health_summary"
    elif kind == CTX_RUNTIME and clean_body.startswith("【设备当前状态】"):
        slot = "device_context"
        digest = hashlib.sha256(
            normalize_device_context_for_dedup(clean_body).encode("utf-8")
        ).hexdigest()
        return slot, digest, had_anchor
    elif kind == CTX_RUNTIME and clean_body.startswith("【此刻酒意状态】"):
        slot = "cellar_intoxication"
    # 注：[此刻自己的感觉]（180 字随身微锚点）刻意不参与慢变去重，确保热会话每轮末尾都可见。
    elif kind == CTX_MEMORY and clean_body.startswith("[背景记忆]"):
        slot = "background_memory"
    elif kind == CTX_MEMORY and clean_body.startswith("[本窗口前情目录]"):
        slot = "window_toc"
    elif kind == CTX_EXTERNAL:
        from document_attachments import classify_document_context_slot
        first_line = clean_body.splitlines()[0] if clean_body else ""
        doc_slot = classify_document_context_slot(clean_body)
        if doc_slot:
            slot = doc_slot
        elif (
            clean_body.startswith("以下是基于近期聊天记录整理的")
            and "的近期生活与待办，供参考。" in first_line
        ):
            slot = "post_sentinel"
        elif clean_body.startswith("[最近从外面带回的回忆]"):
            slot = "external_memories"
    if slot is None:
        return None, "", had_anchor
    digest = hashlib.sha256(clean_body.encode("utf-8")).hexdigest()
    return slot, digest, had_anchor


def _next_slow_slot_key(slot: str, counts: dict[str, int]) -> str:
    idx = counts.get(slot, 0) + 1
    counts[slot] = idx
    return slot if idx == 1 else f"{slot}#{idx}"


def _collect_slow_context_hashes(messages: list[dict]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    counts: dict[str, int] = {}
    for msg in messages or ():
        slot, digest, _ = _classify_slow_context_slot(msg)
        if slot:
            hashes[_next_slow_slot_key(slot, counts)] = digest
    return hashes


_REVOCABLE_STATE_SLOTS: dict[str, tuple[str, str]] = {
    "location": (
        "location_context",
        "【位置信息】\n当前暂无可用位置状态（先前位置信息已失效或暂不可用，请勿再把之前的地点当成现状）。",
    ),
    "health_summary": (
        "health_context",
        "[用户健康数据]\n当前暂无可用健康数据（先前健康摘要已失效或暂不可用，请勿再把之前的数值当成现状）。",
    ),
    "device_context": (
        "activity_tracking",
        "【设备当前状态】\n当前暂无可用设备状态（先前设备观测已失效或暂不可用，请勿再把之前的设备状态当成现状）。",
    ),
    "cellar_intoxication": (
        "cellar",
        "【此刻酒意状态】\n你体内的酒意已经完全消退，现在已经完全清醒（先前酒意状态已结束，请勿再把之前的醉态当成现状）。",
    ),
}


def _is_revocable_slot_capability_enabled(slot: str) -> bool:
    spec = _REVOCABLE_STATE_SLOTS.get(slot)
    if not spec:
        return True
    cap_name = spec[0]
    try:
        if cap_name == "activity_tracking":
            from activity import is_activity_tracking_enabled

            return bool(is_activity_tracking_enabled())
        from capabilities import is_capability_enabled

        return bool(is_capability_enabled(cap_name))
    except Exception:
        return True


def _base_slot_set(hashes: dict[str, str] | None) -> set[str]:
    if not isinstance(hashes, dict):
        return set()
    return {str(key).split("#", 1)[0] for key in hashes if key}


def _extract_revocable_slots(hashes: dict[str, str] | None) -> set[str]:
    return _base_slot_set(hashes) & set(_REVOCABLE_STATE_SLOTS)


def _dropped_revocable_slots(
    prev_hashes: dict[str, str] | None,
    next_hashes: dict[str, str] | None,
) -> list[str]:
    prev_slots = _base_slot_set(prev_hashes)
    next_slots = _base_slot_set(next_hashes)
    return [slot for slot in _REVOCABLE_STATE_SLOTS if slot in prev_slots and slot not in next_slots]


def _dedup_incremental_context_messages(
    data: list[dict],
    state: list[dict],
    prev_hashes: dict[str, str] | None,
    *,
    enabled: bool,
) -> tuple[list[dict], list[dict], dict[str, str], list[str], int]:
    prev_map = prev_hashes if isinstance(prev_hashes, dict) else {}
    next_hashes: dict[str, str] = {}
    counts: dict[str, int] = {}
    deduped_slots: list[str] = []
    saved_chars = 0
    dropped_anchor = False

    def _filter_bucket(bucket: list[dict]) -> list[dict]:
        nonlocal saved_chars, dropped_anchor
        kept: list[dict] = []
        for msg in bucket or ():
            slot, digest, had_anchor = _classify_slow_context_slot(msg)
            if slot:
                slot_key = _next_slow_slot_key(slot, counts)
                next_hashes[slot_key] = digest
                if enabled and prev_map.get(slot_key) == digest:
                    deduped_slots.append(slot_key)
                    saved_chars += len(str(msg.get("content") or ""))
                    if had_anchor:
                        dropped_anchor = True
                    continue
            kept.append(msg)
        return kept

    kept_data = _filter_bucket(data)
    kept_state = _filter_bucket(state)

    for slot in _dropped_revocable_slots(prev_map, next_hashes):
        _, notice_text = _REVOCABLE_STATE_SLOTS[slot]
        revoked_msg = context_message(CTX_RUNTIME, notice_text)
        if revoked_msg is not None:
            kept_state.append(revoked_msg)

    if dropped_anchor:
        target_list = kept_state if kept_state else (kept_data if kept_data else None)
        if target_list is not None and not any(
            CACHE_LAYOUT_TAIL_ANCHOR in str(m.get("content") or "")
            for m in (kept_data + kept_state)
        ):
            last_msg = target_list[-1]
            existing = str(last_msg.get("content") or "")
            copied_last = dict(last_msg)
            copied_last["content"] = (
                f"{existing}\n\n{CACHE_LAYOUT_TAIL_ANCHOR}"
                if existing
                else CACHE_LAYOUT_TAIL_ANCHOR
            )
            target_list[-1] = copied_last

    return kept_data, kept_state, next_hashes, deduped_slots, saved_chars


def _dedup_incremental_recalled_memories(
    data: list[dict],
    prev_records: list[dict] | None,
    *,
    current_turn: int,
    enabled: bool,
    dedup_window_turns: int | None = RECALLED_MEMORY_DEDUP_WINDOW_TURNS,
    skipped_fps: set[str] | None = None,
) -> tuple[list[dict], list[dict], list[dict], int, int, int, bool]:
    """对资料通道里的 `[相关记忆]` 按条去重并支持候选补位。"""
    seen_fps: set[str] = set()
    expired_fps: set[str] = set()
    for rec in prev_records or ():
        if not isinstance(rec, dict) or not rec.get("fp"):
            continue
        fp = str(rec["fp"]).strip()
        if recalled_memory_in_cooldown(rec, current_turn, dedup_window_turns):
            seen_fps.add(fp)
        else:
            expired_fps.add(fp)
    expired_fps.difference_update(seen_fps)
    sent_fps: set[str] = set()
    kept_data: list[dict] = []
    collected_sent: list[dict] = []
    collected_new: list[dict] = []
    total_deduped = 0
    total_backfilled = 0
    total_saved_chars = 0
    dropped_anchor = False

    for msg in data or ():
        if not isinstance(msg, dict) or context_kind(msg) != CTX_MEMORY:
            kept_data.append(msg)
            continue
        clean_body, had_anchor = _strip_context_wrapper(CTX_MEMORY, msg.get("content") or "")
        if not clean_body.startswith(RECALLED_MEMORIES_HEADER):
            kept_data.append(msg)
            continue

        backup_lines = msg.get("_backup_memory_lines")
        structured_entries = msg.get("_recalled_memory_entries")
        structured_header = msg.get("_recalled_memory_header")
        structured_source_block = msg.get("_recalled_memory_source_block")
        new_body, sent_items, new_items, deduped_cnt, backfilled_cnt, saved_chars = dedup_recalled_memory_block(
            clean_body,
            seen_fps=seen_fps,
            backup_lines=backup_lines if isinstance(backup_lines, list) else None,
            current_turn=current_turn,
            enabled=enabled,
            expired_fps=expired_fps,
            skipped_fps=skipped_fps,
            structured_entries=structured_entries if isinstance(structured_entries, list) else None,
            structured_header=structured_header if isinstance(structured_header, str) else None,
            structured_source_block=structured_source_block if isinstance(structured_source_block, str) else None,
        )
        for item in sent_items:
            fp = item["fp"]
            if fp not in sent_fps:
                sent_fps.add(fp)
                collected_sent.append(item)
        for item in new_items:
            seen_fps.add(item["fp"])
        collected_new.extend(new_items)
        total_deduped += deduped_cnt
        total_backfilled += backfilled_cnt
        total_saved_chars += saved_chars

        if new_body is None:
            if had_anchor:
                dropped_anchor = True
            continue
        if new_body == clean_body:
            kept_data.append(msg)
            continue

        rebuilt = context_message(CTX_MEMORY, new_body)
        if rebuilt is None:
            if had_anchor:
                dropped_anchor = True
            continue
        if had_anchor and CACHE_LAYOUT_TAIL_ANCHOR not in str(rebuilt.get("content") or ""):
            rebuilt["content"] = f"{rebuilt['content']}\n\n{CACHE_LAYOUT_TAIL_ANCHOR}"
        kept_data.append(rebuilt)

    return kept_data, collected_sent, collected_new, total_deduped, total_backfilled, total_saved_chars, dropped_anchor


def _append_tail_anchor_if_missing(
    delta_conv: list[dict],
    kept_data: list[dict],
    kept_state: list[dict],
) -> None:
    if any(
        CACHE_LAYOUT_TAIL_ANCHOR in str(m.get("content") or "")
        for m in (kept_data + kept_state + delta_conv)
        if isinstance(m, dict)
    ):
        return
    target_list = (
        kept_state
        if kept_state
        else (kept_data if kept_data else (delta_conv if delta_conv else None))
    )
    if not target_list:
        return
    last_msg = target_list[-1]
    existing = str(last_msg.get("content") or "")
    copied_last = dict(last_msg)
    copied_last["content"] = (
        f"{existing}\n\n{CACHE_LAYOUT_TAIL_ANCHOR}"
        if existing
        else CACHE_LAYOUT_TAIL_ANCHOR
    )
    target_list[-1] = copied_last


def _build_session_runtime_environment(reused: bool, next_meta: dict | None) -> dict:
    meta_dict = next_meta if isinstance(next_meta, dict) else {}
    # 全量写入环境诊断键，确保冷重连时把同一条日志里前序尝试可能写入的热轮残留彻底清零。
    env_updates: dict = {
        "session_reuse": bool(reused),
        "thread_turn": int(meta_dict.get("turn_count") or 1),
        "cache_miss_reason": str(meta_dict.get("cache_miss_reason") or "").strip(),
        "deduped_slots": list(meta_dict.get("deduped_slots") or ()),
        "deduped_saved_chars": int(meta_dict.get("deduped_saved_chars") or 0),
        "deduped_recalled_count": int(meta_dict.get("deduped_recalled_count") or 0),
        "backfilled_recalled_count": int(meta_dict.get("backfilled_recalled_count") or 0),
        "carried_memories": list(meta_dict.get("carried_memories") or ()),
        "sent_recalled_memories": list(meta_dict.get("sent_recalled_memories") or ()),
    }
    for int_key in ("thread_turn_limit", "full_prompt_chars", "sent_prompt_chars", "prompt_saved_chars"):
        if int_key in meta_dict and meta_dict[int_key] is not None:
            env_updates[int_key] = int(meta_dict[int_key])
    section_chars = meta_dict.get("context_section_chars")
    if isinstance(section_chars, dict) and section_chars:
        env_updates["context_section_chars"] = dict(section_chars)
    return env_updates


def _note_cli_session_turn(meta: dict, state: dict, reused: bool):
    note_session_recall(meta, state)
    if is_private_model_call() and meta.get("_private_cli_scope"):
        # 仅交给当前调用，供整卡冷恢复及隔离验收；不会进入共享诊断。
        turn = {
            "reused": reused,
            "miss_reason": state.get("cache_miss_reason", ""),
            "sent_chars": state["sent_prompt_chars"],
            "full_chars": state["full_prompt_chars"],
            "deduped": state.get("deduped_recalled_count", 0),
            "backfilled": state.get("backfilled_recalled_count", 0),
        }
        # 一次性调用没有去重发送记录：留空字段，由调用方以完整提示中的当前记忆为准。
        sent_flags = state.get("_recall_sent_flags")
        if sent_flags is not None:
            turn["sent_memory_fps"] = set(sent_flags)
        meta["_private_cli_turn"] = turn


def _room_roster_signature(meta: dict | None):
    """房间成员版本与在场名单签名：成员加入、退出、重进或同名替换时强制失效旧热会话。"""
    if not isinstance(meta, dict):
        return None
    sig = meta.get("_roster_signature")
    if sig is not None:
        return sig
    version = meta.get("_roster_version")
    return version if version is not None else None


def _build_cli_session_resolver(
    messages: list,
    *,
    capability_name: str,
    max_incremental_turns: int,
    full_prompt: str,
    full_image_paths: tuple[str, ...],
    sig_extra: dict,
    allow_delta_images: bool = True,
    full_audio_paths: tuple[str, ...] = (),
    include_audio: bool = False,
    roster_signature=None,
    private_scope: str | None = None,
):
    """为符合条件的聊天对话构建增量续写解析器；不满足时返回 None 走一次性会话。"""
    if is_private_model_call() != bool(private_scope):
        # 私密调用必须显式走本场作用域，普通会话键不能放行。
        return None
    try:
        from capabilities import is_capability_enabled

        if not is_capability_enabled(capability_name):
            return None
    except Exception:
        return None

    dict_messages = [m for m in (messages or []) if isinstance(m, dict)]
    if not dict_messages:
        return None
    has_timeline = any(
        context_kind(m) == CTX_TRANSCRIPT or "_timeline_sender" in m
        for m in dict_messages
    )
    if not has_timeline:
        return None

    body, trailing = _split_trailing_tool_turn(dict_messages)
    if trailing:
        return None

    instructions, state, data, conversation = split_context_messages(body)
    transcript_notes = [
        m for m in conversation if context_kind(m) == CTX_TRANSCRIPT
    ]
    real_conv = [
        m for m in conversation if context_kind(m) != CTX_TRANSCRIPT
    ]
    if not real_conv or real_conv[-1].get("role") != "user":
        return None

    sig_payload = {
        **sig_extra,
        "instructions": [
            (context_kind(m), m.get("role"), str(m.get("content") or ""))
            for m in instructions
        ],
        "transcript_notes": [str(m.get("content") or "") for m in transcript_notes],
    }
    if roster_signature is not None:
        sig_payload["roster_signature"] = roster_signature
    instructions_sig = hashlib.sha256(
        json.dumps(sig_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    conv_fps = [timeline_turn_fingerprint(m) for m in real_conv]
    record_limit = 0 if private_scope else RECALLED_MEMORY_MAX_RECORDS

    def resolve_turn(active_state: dict | None):
        fresh_slow_hashes = _collect_slow_context_hashes(list(data) + list(state))
        miss_reason = "no_active_session"
        if active_state:
            sent_fps = list(active_state.get("conv_fps") or ())
            prev_turns = int(active_state.get("turn_count") or 0)
            prev_sig = active_state.get("instructions_sig")
            if prev_sig != instructions_sig:
                miss_reason = "instructions_changed"
            elif not (0 < prev_turns < max_incremental_turns):
                miss_reason = "turn_limit"
            elif not sent_fps:
                miss_reason = "no_sent_fps"
            else:
                overlap = _find_codex_thread_overlap(sent_fps, conv_fps)
                if overlap is None:
                    miss_reason = "overlap_miss"
                else:
                    tail_msgs = real_conv[overlap:]
                    first_tail = tail_msgs[0]
                    last_reply_raw = str(active_state.get("last_reply_text") or "")
                    first_tail_text = str(first_tail.get("content") or "")
                    if private_scope:
                        from model_json import extract_json_object

                        reply = extract_json_object(last_reply_raw)
                        reply_text = reply.get("message") if reply else None
                        matches = isinstance(reply_text, str) and reply_text.strip() == first_tail_text.strip()
                    else:
                        matches = _codex_reply_matches_thread(last_reply_raw, first_tail_text)
                    if not (
                        len(tail_msgs) >= 2
                        and first_tail.get("_timeline_sender") not in ("user", "", None)
                        and matches
                    ):
                        miss_reason = "reply_mismatch"
                    else:
                        plain_raw = _normalize_codex_reply_for_match(last_reply_raw)
                        plain_db = _normalize_codex_reply_for_match(first_tail_text)
                        session_ever_slots = (
                            {
                                str(slot)
                                for slot in (active_state.get("ever_injected_revocable_slots") or ())
                                if str(slot) in _REVOCABLE_STATE_SLOTS
                            }
                            | _extract_revocable_slots(active_state.get("slow_context_hashes"))
                        )
                        if any(not _is_revocable_slot_capability_enabled(slot) for slot in session_ever_slots):
                            # 只要该热会话生命周期内曾注入过某实时状态槽位，即便前几轮只是暂时缺数据，
                            # 一旦用户后续关闭对应权限，也必须断开旧会话以彻底清除历史残留。
                            miss_reason = "state_revoked"
                        else:
                            # 上一轮只输出了协议标签（无可见正文）时，first_tail 是工具二次回复新落库的消息，
                            # 热会话此前并未生成过这段正文，续写时必须保留它而不是跳过。
                            delta_conv = (
                                list(tail_msgs)
                                if (not plain_raw and plain_db)
                                else list(tail_msgs[1:])
                            )
                            dedup_enabled = _is_session_context_dedup_enabled()
                            kept_data, kept_state, next_hashes, deduped_slots, saved_chars = (
                                _dedup_incremental_context_messages(
                                    [msg for msg in data if not msg.get("_cold_start_only")] if private_scope else data,
                                    state,
                                    active_state.get("slow_context_hashes"),
                                    enabled=dedup_enabled,
                                )
                            )
                            prev_recalled_records = list(
                                active_state.get("session_recalled_memories") or ()
                            )
                            next_turn = prev_turns + 1
                            skipped_recalled_fps: set[str] = set()
                            (
                                kept_data,
                                sent_recalled_items,
                                new_recalled_items,
                                deduped_recalled_count,
                                backfilled_recalled_count,
                                recalled_saved_chars,
                                dropped_recalled_anchor,
                            ) = _dedup_incremental_recalled_memories(
                                kept_data,
                                prev_recalled_records,
                                current_turn=next_turn,
                                enabled=dedup_enabled,
                                dedup_window_turns=None if private_scope else RECALLED_MEMORY_DEDUP_WINDOW_TURNS,
                                skipped_fps=skipped_recalled_fps,
                            )
                            if deduped_recalled_count > 0:
                                if "recalled_memories" not in deduped_slots:
                                    deduped_slots.append("recalled_memories")
                                saved_chars += recalled_saved_chars
                            delta_conv = list(delta_conv)
                            if dropped_recalled_anchor or any(
                                CACHE_LAYOUT_TAIL_ANCHOR in str(m.get("content") or "")
                                for m in (data + state)
                            ):
                                _append_tail_anchor_if_missing(delta_conv, kept_data, kept_state)

                            carried_memories = extract_carried_memories(
                                prev_recalled_records, current_turn=next_turn
                            )
                            next_recalled_records = merge_session_recalled_memories(
                                prev_recalled_records, new_recalled_items, max_records=record_limit,
                            )
                            sent_recalled_memories = [
                                {
                                    "content": item["content"],
                                    "backfilled": bool(item.get("backfilled")),
                                    **({"rewoken": True} if item.get("rewoken") else {}),
                                }
                                for item in sent_recalled_items
                                if item.get("content")
                            ]
                            prev_seen_notices = set(active_state.get("seen_notice_channels") or ())
                            omit_data_notice = bool(dedup_enabled and "data" in prev_seen_notices)
                            omit_state_notice = bool(dedup_enabled and "state" in prev_seen_notices)
                            next_seen_notices = sorted(
                                prev_seen_notices
                                | ({"data"} if kept_data else set())
                                | ({"state"} if kept_state else set())
                            )
                            delta_messages = delta_conv + kept_data + kept_state
                            delta_images = list(_collect_cli_image_paths(delta_messages))
                            delta_audios = (
                                list(_collect_cli_media_paths(delta_messages, "audio/"))
                                if include_audio
                                else []
                            )
                            if allow_delta_images or not delta_images:
                                delta_prompt = _build_cli_prompt(
                                    delta_messages,
                                    include_image_refs=False,
                                    include_audio_refs=False,
                                    omit_state_notice=omit_state_notice,
                                    omit_data_notice=omit_data_notice,
                                )
                                full_chars = len(full_prompt)
                                sent_chars = len(delta_prompt)
                                next_meta = {
                                    "instructions_sig": instructions_sig,
                                    "conv_fps": conv_fps,
                                    "turn_count": next_turn,
                                    "thread_turn_limit": max_incremental_turns,
                                    "slow_context_hashes": next_hashes,
                                    "seen_notice_channels": next_seen_notices,
                                    "session_recalled_memories": next_recalled_records,
                                    "carried_memories": carried_memories,
                                    "sent_recalled_memories": sent_recalled_memories,
                                    "_recall_sent_flags": {
                                        item["fp"]: (bool(item.get("backfilled")), bool(item.get("rewoken")))
                                        for item in sent_recalled_items
                                    },
                                    "_recall_skipped_fps": sorted(skipped_recalled_fps),
                                    "deduped_recalled_count": deduped_recalled_count,
                                    "backfilled_recalled_count": backfilled_recalled_count,
                                    "ever_injected_revocable_slots": sorted(
                                        session_ever_slots | _extract_revocable_slots(next_hashes)
                                    ),
                                    "cache_miss_reason": "",
                                    "deduped_slots": deduped_slots,
                                    "deduped_saved_chars": saved_chars,
                                    "full_prompt_chars": full_chars,
                                    "sent_prompt_chars": sent_chars,
                                    "prompt_saved_chars": max(0, full_chars - sent_chars),
                                    "context_section_chars": {
                                        "instructions": 0,
                                        "conversation": _channel_chars(delta_conv),
                                        "data": _channel_chars(kept_data),
                                        "state": _channel_chars(kept_state),
                                    },
                                    "turn_audio_paths": delta_audios,
                                }
                                return delta_prompt, delta_images, True, next_meta
                            miss_reason = "delta_images_blocked"

        full_chars = len(full_prompt)
        _, initial_sent_items, initial_new_items, _, _, _, _ = _dedup_incremental_recalled_memories(
            data,
            None,
            current_turn=1,
            enabled=False,
        )
        initial_sent_recalled = [
            {"content": item["content"], "backfilled": False}
            for item in initial_sent_items
            if item.get("content")
        ]
        initial_seen_notices = sorted(
            ({"data"} if data else set()) | ({"state"} if state else set())
        )
        fresh_meta = {
            "instructions_sig": instructions_sig,
            "conv_fps": conv_fps,
            "turn_count": 1,
            "thread_turn_limit": max_incremental_turns,
            "slow_context_hashes": fresh_slow_hashes,
            "seen_notice_channels": initial_seen_notices,
            "session_recalled_memories": merge_session_recalled_memories(None, initial_new_items, max_records=record_limit),
            "carried_memories": [],
            "sent_recalled_memories": initial_sent_recalled,
            "_recall_sent_flags": {item["fp"]: (False, False) for item in initial_sent_items},
            "deduped_recalled_count": 0,
            "backfilled_recalled_count": 0,
            "ever_injected_revocable_slots": sorted(_extract_revocable_slots(fresh_slow_hashes)),
            "cache_miss_reason": miss_reason,
            "deduped_slots": [],
            "deduped_saved_chars": 0,
            "full_prompt_chars": full_chars,
            "sent_prompt_chars": full_chars,
            "prompt_saved_chars": 0,
            "context_section_chars": {
                "instructions": _channel_chars(instructions) + _channel_chars(transcript_notes),
                "conversation": _channel_chars(real_conv),
                "data": _channel_chars(data),
                "state": _channel_chars(state),
            },
            "turn_audio_paths": list(full_audio_paths),
        }
        return full_prompt, list(full_image_paths), False, fresh_meta

    return resolve_turn


def _build_agy_session_resolver(
    messages: list,
    *,
    full_prompt: str,
    model: str,
    effort: str,
    agent: str,
    allow_delta_images: bool = False,
    roster_signature=None,
    private_scope: str | None = None,
):
    """构建 AGY 增量续写解析器；旧线路仍禁止在文本热会话内发送原图。"""
    return _build_cli_session_resolver(
        messages,
        capability_name="agy_session_cache",
        max_incremental_turns=_AGY_SESSION_MAX_INCREMENTAL_TURNS,
        full_prompt=full_prompt,
        full_image_paths=(),
        sig_extra={"model": model, "effort": effort, "agent": agent},
        allow_delta_images=allow_delta_images,
        roster_signature=roster_signature,
        private_scope=private_scope,
    )


def _split_codex_chat_messages(messages: list, *, isolated_companion: bool = False) -> tuple[str, list]:
    """将消息开头连续的 system 消息提升到 Codex 原生 developerInstructions 通道。"""
    system_parts: list[str] = []
    idx = 0
    while idx < len(messages) and messages[idx].get("role") == "system":
        text = _strip_replacement_chars(str(messages[idx].get("content") or "")).strip()
        if text:
            system_parts.append(text)
        idx += 1
    developer_parts = list(system_parts)
    dev_note = _CODEX_ISOLATED_DEVELOPER_INSTRUCTIONS if isolated_companion else _CODEX_CHAT_DEVELOPER_INSTRUCTIONS
    if dev_note:
        developer_parts.append(dev_note)
    return "\n\n".join(developer_parts), messages[idx:]


def _build_codex_thread_resolver(
    messages: list,
    *,
    full_prompt: str,
    full_image_paths: tuple[str, ...],
    model: str,
    effort: str,
    verbosity: str,
    reasoning_summary: str,
    instructions_file: Path | None = None,
    developer_instructions: str = "",
    full_audio_paths: tuple[str, ...] = (),
    include_audio: bool = False,
    roster_signature=None,
    isolated_companion: bool = False,
    private_scope: str | None = None,
):
    """为符合条件的聊天对话构建同一线程增量续写解析器；不满足时返回 None 走一次性会话。"""
    dev_digest = hashlib.sha256(developer_instructions.encode("utf-8")).hexdigest()[:16] if developer_instructions else ""
    sig_extra = {
        "model": model,
        "effort": effort,
        "verbosity": verbosity,
        "summary": reasoning_summary,
        "instructions_file": str(instructions_file or _CODEX_COMPANION_INSTRUCTIONS_FILE),
        "developer_digest": dev_digest,
        "include_audio": bool(include_audio),
    }
    if isolated_companion:
        sig_extra["isolated_companion"] = True
    return _build_cli_session_resolver(
        messages,
        capability_name="prompt_cache_layout",
        max_incremental_turns=_CODEX_THREAD_MAX_INCREMENTAL_TURNS,
        full_prompt=full_prompt,
        full_image_paths=full_image_paths,
        sig_extra=sig_extra,
        allow_delta_images=True,
        full_audio_paths=full_audio_paths,
        include_audio=include_audio,
        roster_signature=roster_signature,
        private_scope=private_scope,
    )


@logged_ai_call("codex_cli")
async def call_codex_cli(messages: list, model: str, meta: dict | None = None,
                         temperature: float | None = None, max_tokens: int | None = None,
                         reasoning_effort: str | None = None,
                         verbosity: str | None = None,
                         *, include_audio: bool = False):
    """通过请求级 Codex App Server 会话增量返回正文与可读推理摘要。"""
    isolated_companion = bool((meta or {}).get("_isolated_companion"))
    developer_instructions, remaining_messages = _split_codex_chat_messages(
        messages, isolated_companion=isolated_companion,
    )
    image_paths = _collect_cli_image_paths(remaining_messages)
    audio_paths = _collect_cli_media_paths(remaining_messages, "audio/") if include_audio else ()
    prompt = _build_cli_prompt(remaining_messages, include_image_refs=False, include_audio_refs=False)

    node = shutil.which("node") or "node"
    if not get_codex_script():
        yield "[CodexCLI错误] 未找到 Codex CLI，请检查 Connor-Codex/node_modules/@openai/codex 是否已安装"
        return

    instructions_file = _resolve_codex_instructions_file(meta)
    if not instructions_file.is_file():
        yield "[CodexCLI错误] 陪伴模式基础指令文件缺失，已停止启动 Codex CLI"
        return

    if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
        effort = reasoning_effort if reasoning_effort is not None else meta.get("reasoning_effort")
    else:
        effort = reasoning_effort if reasoning_effort is not None else _chat_effort(meta)
    requested_effort = (
        meta.get("_requested_reasoning_effort")
        if (meta and "_requested_reasoning_effort" in meta)
        else normalize_effort_token(effort)
    )
    env = _build_codex_chat_environment()
    try:
        effort_norm = _normalize_codex_reasoning_effort(
            effort,
            model=model,
            codex_home=Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else None,
        )
    except ValueError as exc:
        yield f"[配置错误] {exc}"
        return
    verbosity_norm = normalize_codex_verbosity(
        verbosity
        or (meta.get("model_verbosity") if meta else None)
        or (meta.get("codex_verbosity") if meta else None)
        or SETTINGS.get("codex_verbosity")
    )
    reasoning_summary_val = _codex_reasoning_summary()
    workspace = _codex_chat_workspace()

    main_chat = _should_use_persistent_cli_session(meta)
    try:
        dynamic = main_chat and effort_norm is not None and supports_turn_effort(env.get("CODEX_HOME"), model)
        # 支持配置更新的模型固定启动基线，切档只发到本轮，不替换进程或改变线程签名。
        baseline = "low" if dynamic else effort_norm
        cmd = _build_codex_chat_command(
            node,
            get_codex_script(),
            workspace,
            model,
            image_paths=image_paths,
            reasoning_effort=baseline,
            verbosity=verbosity_norm,
            reasoning_summary=reasoning_summary_val,
            main_chat=main_chat,
            instructions_file=instructions_file,
            allow_view_image=not isolated_companion,
        )
        cli_version = await get_cli_version("codex_cli", [node, get_codex_script(), "--version"])
        record_runtime_info(
            provider="codex_cli",
            model_id=model,
            endpoint="stdio://codex-app-server",
            api_interface="codex_app_server_jsonrpc",
            environment={
                "cli_version": cli_version,
                "sandbox": "read-only",
                "approval_policy": "never",
                "view_image": not isolated_companion,
                "isolated_companion": isolated_companion,
                "image_count": len(image_paths),
                "audio_count": len(audio_paths),
            },
        )
        actual_sent_params = {
            "model_verbosity": verbosity_norm,
            "reasoning_summary": reasoning_summary_val,
        }
        effort_notes: list[str] = []
        if (meta or {}).get("_effort_note"):
            effort_notes.append(str(meta["_effort_note"]))
        if effort_norm is not None:
            actual_sent_params["reasoning_effort"] = effort_norm
            effort_notes.append("已发送给 Codex App Server（协议未回执上游最终执行档位）")
        else:
            effort_notes.append("未向 Codex 发送档位覆盖值（沿用 Codex 自身配置）")
        record_generation_params(
            actual_sent=actual_sent_params,
            requested={"reasoning_effort": requested_effort},
            unsupported=("temperature", "top_p", "max_tokens", "seed"),
            field_aliases={"reasoning_effort": "turn/start.effort" if dynamic else "model_reasoning_effort"},
            notes={"reasoning_effort": "；".join(effort_notes)} if effort_notes else None,
        )

        async with _codex_semaphore():
            resolve_turn = (
                _build_codex_thread_resolver(
                    remaining_messages,
                    full_prompt=prompt,
                    full_image_paths=image_paths,
                    full_audio_paths=audio_paths,
                    include_audio=include_audio,
                    model=model,
                    effort=baseline,
                    verbosity=verbosity_norm,
                    reasoning_summary=reasoning_summary_val,
                    instructions_file=instructions_file,
                    developer_instructions=developer_instructions,
                    roster_signature=_room_roster_signature(meta),
                    isolated_companion=isolated_companion,
                    private_scope=(meta or {}).get("_private_cli_scope"),
                )
                if main_chat
                else None
            )
            stream_kwargs: dict = {
                "env": env,
                "cwd": workspace,
                "model": model,
                "prompt": prompt,
                "image_paths": list(image_paths),
                "audio_paths": list(audio_paths),
                "reasoning_summary": reasoning_summary_val,
                "developer_instructions": developer_instructions,
                "forbid_native_tools": True,
                # 与启动参数 features.view_image 保持一致：完整权限聊天保留看图，隔离陪伴不放行。
                "allow_image_view": not isolated_companion,
                "runtime_meta": meta,
            }
            if dynamic and effort_norm is not None:
                stream_kwargs["effort"] = effort_norm
            prompt_logged = False
            if resolve_turn is not None:
                scope_key = _codex_session_scope_key(meta)
                stream_kwargs["session_key"] = f"codex:{scope_key}"
                stream_kwargs["resolve_turn"] = resolve_turn

                async def _on_turn_resolved(turn_prompt, turn_images, reused, next_meta):
                    nonlocal prompt_logged
                    prompt_logged = True
                    _note_cli_session_turn(meta, next_meta, reused)
                    turn_audios = tuple((next_meta or {}).get("turn_audio_paths") or ())
                    await record_cli_prompt(
                        turn_prompt,
                        instructions_file=instructions_file,
                        developer=developer_instructions,
                        images=(*turn_images, *turn_audios),
                    )
                    update_runtime_info({
                        "environment": _build_session_runtime_environment(reused, next_meta)
                    })

                stream_kwargs["on_turn_resolved"] = _on_turn_resolved
            else:
                prompt_logged = True
                await record_cli_prompt(
                    prompt,
                    instructions_file=instructions_file,
                    developer=developer_instructions,
                    images=(*image_paths, *audio_paths),
                )

            async with aclosing(own_stream(stream_codex_app_server(cmd, **stream_kwargs))) as source:
                async for event in source:
                    if event.kind == "text_delta" and event.text:
                        yield event.text
                    elif event.kind == "reasoning_delta" and event.text:
                        if meta is not None:
                            current = str(meta.get("reasoning_content") or "")
                            meta["reasoning_content"] = current + event.text
                        yield StreamActivity()
                    elif event.kind == "usage":
                        _apply_codex_usage_meta(
                            meta,
                            _normalize_codex_app_server_usage(event.usage),
                        )
                        yield StreamActivity()
                    elif event.kind == "activity":
                        yield StreamActivity()
            if not prompt_logged:
                await record_cli_prompt(
                    prompt,
                    instructions_file=instructions_file,
                    developer=developer_instructions,
                    images=(*image_paths, *audio_paths),
                )
    except FileNotFoundError as error:
        yield f"[CodexCLI错误] 无法启动 Codex CLI 进程：{error}"
    except Exception as e:
        yield f"[CodexCLI错误] {e}"


@logged_ai_call("codex_sentinel")
async def call_codex_sentinel(
    prompt: str,
    *,
    model: str = "gpt-5.6-luna",
    image_b64: str | None = None,
    mime_type: str = "image/jpeg",
    timeout: int = 60,
    use_chat_slot: bool = True,
) -> str:
    """Run one isolated Luna sentinel turn through the local Codex login."""
    if not get_codex_script():
        raise RuntimeError("未找到 Codex CLI，无法使用 GPT-5.6 Luna 哨兵线路")

    node = shutil.which("node") or "node"
    has_image = bool(image_b64)
    command = _build_codex_sentinel_command(
        node, get_codex_script(), allow_view_image=has_image
    )
    env = _build_codex_chat_environment()
    cli_version = await get_cli_version("codex_cli", [node, get_codex_script(), "--version"])
    record_runtime_info(
        provider="codex_sentinel",
        model_id=model,
        endpoint="stdio://codex-app-server",
        api_interface="codex_app_server_jsonrpc",
        environment={
            "cli_version": cli_version,
            "sandbox": "read-only",
            "approval_policy": "never",
            "has_image": has_image,
        },
    )
    record_generation_params(
        actual_sent={
            "reasoning_effort": "none",
            "model_verbosity": "low",
            "reasoning_summary": "none",
        },
        unsupported=("temperature", "top_p", "max_tokens", "seed"),
        field_aliases={"reasoning_effort": "model_reasoning_effort"},
    )

    async def _run(workspace: str, image_paths: list[str]) -> str:
        chunks: list[str] = []
        # The post-sentinel has its own serial worker and must not reserve a
        # foreground chat slot. Existing callers retain their original limit.
        async with (_codex_semaphore() if use_chat_slot else nullcontext()):
            await record_cli_prompt(
                prompt,
                instructions_file=_CODEX_SENTINEL_INSTRUCTIONS_FILE,
                developer=_CODEX_SENTINEL_INSTRUCTIONS,
                images=image_paths,
            )
            async for event in stream_codex_app_server(
                command,
                env=env,
                cwd=workspace,
                model=model,
                prompt=prompt,
                image_paths=image_paths,
                reasoning_summary="none",
                forbid_native_tools=True,
                allow_image_view=has_image,
            ):
                if event.kind == "text_delta" and event.text:
                    chunks.append(event.text)
        return "".join(chunks).strip()

    with tempfile.TemporaryDirectory(prefix="aionshome-sentinel-") as temp_dir:
        image_paths: list[str] = []
        if image_b64:
            suffix = mimetypes.guess_extension(mime_type) or ".jpg"
            image_path = Path(temp_dir) / f"sentinel_input{suffix}"
            image_path.write_bytes(base64.b64decode(image_b64))
            image_paths.append(str(image_path))
        try:
            return await asyncio.wait_for(
                _run(temp_dir, image_paths),
                timeout=max(1, int(timeout)),
            )
        except TimeoutError as error:
            raise RuntimeError(f"GPT-5.6 Luna 哨兵调用超过 {timeout} 秒") from error


# ── 非流式调用（收集流式输出） ────────────────────
def _cleanup_model_raw_responses(log_dir: Path = MODEL_RAW_RESPONSE_DIR, now: float | None = None) -> int:
    """删除超过三天的非流式模型原始响应日志。"""
    cutoff = float(now if now is not None else time.time()) - MODEL_RAW_RESPONSE_RETENTION_SECONDS
    if not log_dir.exists():
        return 0
    removed = 0
    for path in log_dir.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _save_model_raw_response(
    *,
    messages: list,
    model_key: str,
    trace_label: str,
    raw_response: str,
    filtered_response: str,
    error: str = "",
    started_at: float,
    finished_at: float,
    usage: dict | None = None,
    log_dir: Path = MODEL_RAW_RESPONSE_DIR,
) -> Path | None:
    """保存模型调用的原始返回和请求上下文，供近三天故障追踪。"""
    if is_private_model_call():
        return None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        _cleanup_model_raw_responses(log_dir, finished_at)
        safe_label = re.sub(r"[^0-9A-Za-z_.-]+", "_", trace_label or "simple_ai_call").strip("_")[:60]
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(started_at))
        path = log_dir / f"{stamp}_{safe_label or 'simple_ai_call'}_{uuid.uuid4().hex[:8]}.json"
        payload = {
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": round(max(0.0, finished_at - started_at), 3),
            "trace_label": trace_label or "simple_ai_call",
            "model_key": model_key,
            "provider": (MODELS.get(model_key) or {}).get("provider", "unknown"),
            "request_messages": messages,
            "raw_response": raw_response,
            "filtered_response": filtered_response,
            "error": error,
            "usage": usage or {},
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return path
    except Exception as exc:
        print(f"[model_raw_response] 保存失败: {exc}")
        return None


# 服务启动时也执行一次，避免长时间没有新调用时遗留过期日志。
_cleanup_model_raw_responses()


_INTERACTIVE_SIMPLE_AI_LABELS = frozenset({"english_corner_generation"})


async def simple_ai_call(
    messages: list,
    model_key: str,
    temperature: float | None = None,
    *,
    trace_label: str = "simple_ai_call",
    include_device_context: bool = False,
    usage: dict | None = None,
    priority: int | None = None,
) -> str:
    """收集 stream_ai 的全部 chunk并留存三天原始响应，返回过滤状态行后的正文。"""
    model_key = resolve_model_key(model_key)
    started_at = time.time()
    full_text = ""
    raw_chunks = []
    error = ""
    if priority is not None:
        prio_ctx = antigravity_cli.agy_priority_context(priority)
    elif (
        trace_label not in _INTERACTIVE_SIMPLE_AI_LABELS
        and antigravity_cli.current_agy_priority() < antigravity_cli.PRIORITY_BACKGROUND
    ):
        prio_ctx = antigravity_cli.agy_priority_context(antigravity_cli.PRIORITY_BACKGROUND)
    else:
        prio_ctx = nullcontext()
    try:
        with prio_ctx:
            async for chunk in stream_ai(
                messages,
                model_key,
                meta=usage,
                temperature=temperature,
                include_device_context=include_device_context,
            ):
                raw_chunks.append(chunk)
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        return full_text
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _save_model_raw_response(
            messages=messages,
            model_key=model_key,
            trace_label=trace_label,
            raw_response="".join(raw_chunks),
            filtered_response=full_text,
            error=error,
            started_at=started_at,
            finished_at=time.time(),
            usage=usage,
        )


# ── 哨兵代看：为不支持视觉的模型描述图片 ─────────────
_IMAGE_MIME_PREFIXES = ("image/",)

def _messages_have_images(messages: list) -> bool:
    """检查消息列表中是否存在图片附件"""
    for m in messages:
        if m.get("role") != "user":
            continue
        atts = m.get("attachments", [])
        if isinstance(atts, str):
            try: atts = json.loads(atts) if atts else []
            except: atts = []
        for att in atts:
            fpath = _resolve_attachment_path(att)
            if fpath and fpath.exists():
                mime = mimetypes.guess_type(str(fpath))[0] or ""
                if mime.startswith("image/"):
                    return True
    return False


async def _sentinel_describe_images(messages: list, *, allowed_image_paths: set[str] | None = None) -> list:
    """用哨兵模型识别消息中的图片，将描述注入文本并剥离图片附件。
    优先使用用户配置的哨兵模型，失败则回退到 gemini-3.1-flash-lite。"""
    from memory import _call_sentinel_vision
    scfg = get_sentinel_config()

    result = []
    for m in messages:
        nm = dict(m)
        atts = nm.get("attachments", [])
        if isinstance(atts, str):
            try: atts = json.loads(atts) if atts else []
            except: atts = []

        if nm.get("role") != "user" or not atts:
            result.append(nm)
            continue

        img_descs = []
        non_img_atts = []
        for att in atts:
            fpath = _resolve_attachment_path(att)
            if not fpath or not fpath.exists():
                non_img_atts.append(att)
                continue
            mime = mimetypes.guess_type(str(fpath))[0] or ""
            if not mime.startswith("image/"):
                non_img_atts.append(att)
                continue
            if allowed_image_paths is not None:
                fpath = fpath.resolve()
                if str(fpath) not in allowed_image_paths:
                    continue
            # 识图
            img_b64 = base64.b64encode(fpath.read_bytes()).decode()
            prompt = "请详细描述这张图片的内容，包括画面中的人物、物体、文字、场景、颜色、构图等关键信息。用中文回答，尽量简洁但不遗漏重要细节。"
            desc = None
            try:
                desc = await _call_sentinel_vision(scfg, prompt, img_b64, mime, timeout=30)
            except Exception as e:
                print(f"[Vision Fallback] 哨兵模型识图失败: {e}，尝试回退 gemini-3.1-flash-lite")
                # 回退到 Gemini flash-lite
                fallback_cfg = {
                    "base_url": "",
                    "api_key": get_key("gemini_free"),
                    "model": "gemini-3.1-flash-lite",
                    "use_openai": False,
                }
                try:
                    desc = await _call_sentinel_vision(fallback_cfg, prompt, img_b64, mime, timeout=30)
                except Exception as e2:
                    print(f"[Vision Fallback] 回退模型也失败: {e2}")
            if desc:
                img_descs.append(f"[图片内容：{desc}]")
            else:
                img_descs.append("[图片内容：识别失败]")

        # 将图片描述注入到消息文本前面
        if img_descs:
            desc_text = "\n".join(img_descs)
            nm["content"] = f"{desc_text}\n{nm.get('content', '')}".strip()
        nm["attachments"] = non_img_atts
        result.append(nm)
    return result


# ── 统一调度 ──────────────────────────────────────
def with_current_device_context(
    messages: list,
    *,
    insert_at: int | None = None,
    existing_context: list | None = None,
) -> list:
    """把设备当前状态并进上下文。

    指定 insert_at 时作为运行时状态消息插入（指令通道，不再配一条伪造的确认
    回复）；不指定时沿用旧行为，挂到最后一条真实用户发言上。

    ``existing_context`` 用于跨通道查重：设备状态可能已经在别处（例如
    ``build_context_segments`` 放进状态通道）注入过，此时不应再插一份。
    """
    prepared = [dict(message) for message in messages]
    seen_sources = list(prepared) + list(existing_context or [])
    if any(
        "【设备当前状态】" in str(message.get("content") or "")
        for message in seen_sources
    ):
        return prepared
    try:
        from activity import get_device_context_for_prompt
        device_context = get_device_context_for_prompt()
    except Exception:
        device_context = ""
    if not device_context:
        return prepared

    if insert_at is not None:
        index = max(0, min(len(prepared), int(insert_at)))
        runtime = context_message(CTX_RUNTIME, device_context)
        if runtime is not None:
            prepared.insert(index, runtime)
        return prepared

    for index in range(len(prepared) - 1, -1, -1):
        message = prepared[index]
        if message.get("role") not in ("user", "cam_user", "cam_trigger"):
            continue
        if is_data_message(message):
            # 资料通道只放记录，运行时状态不混进去
            continue
        content = str(message.get("content") or "").rstrip()
        message["content"] = f"{content}\n\n{device_context}".strip()
        return prepared
    prepared.append({"role": "user", "content": device_context})
    return prepared



# ── SIWC sidecar (Sign in with ChatGPT plan usage) ──
def _siwc_text_messages(messages: list) -> list[dict]:
    """Flatten multimodal history to text-only roles SIWC accepts."""
    out: list[dict] = []
    for raw in messages or []:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "user")
        content = raw.get("content")
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict):
                    if isinstance(part.get("text"), str):
                        parts.append(part["text"])
                    elif part.get("type") in ("text", "input_text") and isinstance(part.get("text"), str):
                        parts.append(part["text"])
                    elif isinstance(part.get("content"), str):
                        parts.append(part["content"])
            content = "\n".join(p for p in parts if p)
        elif content is None:
            content = ""
        else:
            content = str(content)
        content = content.strip()
        if not content:
            continue
        if role in ("cam_user", "cam_trigger"):
            role = "user"
        elif role == "cam_log":
            role = "assistant"
        out.append({"role": role, "content": content})
    return out


@logged_ai_call("siwc")
async def call_siwc(messages: list, model: str, meta: dict | None = None,
                    temperature: float | None = None, max_tokens: int | None = None,
                    request_timeout: float = 180):
    """Stream chat via local SIWC sidecar OpenAI-compatible SSE."""
    base = get_siwc_base_url()
    url = f"{base}/v1/chat/completions"
    api_messages = _siwc_text_messages(messages)
    if not api_messages:
        yield "[SIWC错误] 没有可发送的文本消息"
        return
    payload = {
        "model": (model or "").strip(),
        "messages": api_messages,
        "stream": True,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    # SIWC Responses reasoning.effort (optional; sidecar validates allowed values)
    if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
        effort = normalize_effort_token(meta.get("reasoning_effort")) or ""
    else:
        effort = normalize_effort_token((meta and meta.get("reasoning_effort")) or SETTINGS.get("siwc_reasoning_effort")) or ""
    if effort:
        payload["reasoning_effort"] = effort
    if not payload["model"]:
        yield "[SIWC错误] 缺少模型名"
        return
    await record_sent_messages(api_messages, payload=payload)
    _record_openai_request_log(
        "siwc",
        payload["model"],
        url,
        payload,
        api_interface="siwc_openai_chat_completions",
        unsupported=("top_p", "seed"),
        requested={"reasoning_effort": (meta or {}).get("_requested_reasoning_effort", effort or None)},
        notes={"reasoning_effort": (meta or {}).get("_effort_note") or "未设置推理档位，未向 sidecar 发送 reasoning_effort"}
        if ("reasoning_effort" not in payload or (meta or {}).get("_effort_note"))
        else None,
    )
    runtime_state = {}
    try:
        async with acquire_http_client(httpx, timeout=request_timeout) as client:
            try:
                async with client.stream("POST", url, json=payload) as resp:
                    own_stream(resp)
                    if resp.status_code != 200:
                        body = await resp.aread()
                        detail = _decode_relay_body(body)
                        if meta is not None:
                            meta["provider_error"] = f"HTTP {resp.status_code}: {detail}"
                        if resp.status_code in (401, 403):
                            yield f"[SIWC错误] {detail}（请确认 sidecar 已登录且 sharing=true：npm run session）"
                        else:
                            yield f"[SIWC错误] HTTP {resp.status_code}: {detail}"
                        return
                    async for line in resp.aiter_lines():
                        data = _openai_sse_data(line)
                        if data is None:
                            continue
                        if data == "[DONE]":
                            return
                        try:
                            chunk = json.loads(data)
                        except Exception:
                            continue
                        _capture_openai_chunk_runtime(chunk, runtime_state, meta)
                        if isinstance(chunk, dict) and chunk.get("error"):
                            err = chunk["error"]
                            msg = err.get("message") if isinstance(err, dict) else str(err)
                            if meta is not None:
                                meta["provider_error"] = msg
                            yield f"[SIWC错误] {msg}"
                            return
                        choice = chunk["choices"][0] if chunk.get("choices") else {}
                        delta = choice.get("delta") or {}
                        if delta.get("content"):
                            yield delta["content"]
            except httpx.ConnectError:
                if meta is not None:
                    meta["provider_error"] = f"connect_error:{base}"
                yield (
                    f"[SIWC错误] 无法连接 sidecar {base}。"
                    "请先在 D:\\AionsHome-siwc-sidecar 运行 npm run serve（需 Clash 7897）。"
                )
                return
    except httpx.TimeoutException:
        if meta is not None:
            meta["provider_timeout"] = request_timeout
        raise


def _chat_effort_with_source(meta, *, native=False, cfg=None) -> tuple[str | None, bool]:
    """返回 (effort, is_explicit)，严格区分显式窗口/调用配置与隐式全局默认。"""
    meta = meta or {}
    if meta.get("_reasoning_effort_unset"):
        return None, True
    if meta.get("reasoning_effort") is not None:
        return normalize_effort_token(meta["reasoning_effort"]), True
    room = meta.get("_room_log") or {}
    room_id = room.get("room_id") or meta.get("_room_id")
    if room_id:
        explicit = window_effort_explicit("room", room_id, native=native)
        if explicit is not None:
            return normalize_effort_token(explicit), True
    elif meta.get("_conv_id") and "_round_index" not in meta:
        explicit = window_effort_explicit("private", meta["_conv_id"], native=native)
        if explicit is not None:
            return normalize_effort_token(explicit), True
    if (cfg or {}).get("provider") == "custom_openai":
        # 自定义线路未覆写时沿用自己的路由设置，而非全局档位。
        if cfg.get("use_default_reasoning_effort") is False:
            return normalize_effort_token(cfg.get("reasoning_effort", "high")), True
        return None, False
    if native:
        return normalize_effort_token(SETTINGS.get("ai302_effort", "high")), False
    return normalize_effort_token(SETTINGS.get("siwc_reasoning_effort")), False


def _chat_effort(meta, *, native=False):
    val, _ = _chat_effort_with_source(meta, native=native)
    if val is not None:
        return val
    return "high" if native else "medium"


async def stream_ai(messages: list, model_key: str, meta: dict | None = None, temperature: float | None = None, max_tokens: int | None = None, cancel_event=None, *, include_device_context: bool = True, request_timeout: float = 120):
    if include_device_context:
        messages = with_current_device_context(messages)
    messages = apply_prompt_cache_layout(messages, scope_key=_codex_session_scope_key(meta))
    model_key = resolve_model_key(model_key)
    normalized = []
    for m in messages:
        nm = dict(m)
        if nm["role"] in ("cam_user", "cam_trigger"):
            nm["role"] = "user"
        elif nm["role"] == "cam_log":
            nm["role"] = "assistant"
        normalized.append(nm)
    cfg = MODELS.get(model_key)
    if not cfg:
        yield f"[错误] 未知模型: {model_key}"
        return
    if is_model_deprecated(model_key):
        yield f"[错误] 模型线路已停用: {model_key}"
        return

    normalized = filter_audio_attachments_for_model(
        normalized,
        include_audio=bool(cfg.get("audio", False)),
    )

    # 非视觉模型 + 消息含图片 → 哨兵代看
    if not cfg.get("vision", True) and _messages_have_images(normalized):
        yield f"{CLI_STATUS_PREFIX}哨兵模型正在识别图片内容..."
        normalized = await _sentinel_describe_images(normalized)
        yield f"{CLI_STATUS_PREFIX}图片处理完成，正在等待模型回复..."
    call_meta = meta if meta is not None else {}
    if cfg["provider"] != "codex_sentinel":
        is_native_302 = cfg["provider"] == "302.ai"
        raw_effort, is_explicit = _chat_effort_with_source(call_meta, native=is_native_302, cfg=cfg)
        effort_check = validate_effort_for_model(model_key, raw_effort, explicit=is_explicit, cfg=cfg)
        if effort_check["error"]:
            yield f"[配置错误] {effort_check['error']}"
            return
        call_meta["_requested_reasoning_effort"] = effort_check["requested_effort"]
        call_meta["_effort_note"] = effort_check["note"]
        call_meta["_effort_validated"] = True
        if effort_check["effective_effort"] is not None:
            call_meta["reasoning_effort"] = effort_check["effective_effort"]
        else:
            call_meta.pop("reasoning_effort", None)
            call_meta["_reasoning_effort_unset"] = True
    call_meta["_model_key"] = model_key
    call_meta["_model_cfg_meta"] = {
        k: v
        for k, v in (
            ("route_id", cfg.get("route_id")),
            ("route_name", cfg.get("name")),
            ("vision", cfg.get("vision")),
            ("audio", cfg.get("audio")),
            ("video", cfg.get("video")),
        )
        if v is not None
    }
    async def _raw_chunks():
        if cfg["provider"] == "siliconflow":
            async for chunk in call_siliconflow(normalized, cfg["model"], call_meta, temperature, max_tokens):
                yield chunk
        elif cfg["provider"] in ("gemini", "vertex"):
            if cfg["provider"] == "vertex":
                vertex_effort = (
                    call_meta.get("reasoning_effort")
                    if (call_meta and (call_meta.get("_effort_validated") or call_meta.get("_reasoning_effort_unset")))
                    else ((call_meta and call_meta.get("reasoning_effort")) or SETTINGS.get("siwc_reasoning_effort"))
                )
                async for chunk in call_vertex(
                    normalized, cfg["model"], call_meta, temperature, max_tokens,
                    include_audio=bool(cfg.get("audio", False)),
                    reasoning_effort=vertex_effort,
                ):
                    yield chunk
            else:
                async for chunk in call_gemini(
                    normalized, cfg["model"], call_meta, temperature, max_tokens,
                    include_audio=bool(cfg.get("audio", False)),
                ):
                    yield chunk
        elif cfg["provider"] == "aipro":
            async for chunk in call_aipro(normalized, cfg["model"], call_meta, temperature, max_tokens):
                yield chunk
        elif cfg["provider"] == "302.ai":
            from anthropic_messages import call_302
            async with aclosing(call_302(normalized, cfg, call_meta, max_tokens, cancel_event, request_timeout)) as source:
                async for chunk in source:
                    yield chunk
        elif cfg["provider"] == "custom_openai":
            async for chunk in call_custom_openai(normalized, cfg, call_meta, temperature, max_tokens, request_timeout=request_timeout):
                yield chunk
        elif cfg["provider"] == "deepseek":
            async for chunk in call_deepseek(normalized, cfg["model"], call_meta, temperature, max_tokens, request_timeout=request_timeout):
                yield chunk
        elif cfg["provider"] == "minimax":
            async for chunk in call_minimax(normalized, cfg["model"], call_meta, temperature, max_tokens, request_timeout=request_timeout):
                yield chunk
        elif cfg["provider"] == "dtmaas":
            async for chunk in call_dtmaas(normalized, cfg["model"], call_meta, temperature, max_tokens, request_timeout=request_timeout):
                yield chunk
        elif cfg["provider"] == "gemini_cli":
            async for chunk in call_gemini_cli(normalized, cfg["model"], call_meta, temperature, max_tokens):
                yield chunk
        elif cfg["provider"] == "antigravity_cli":
            agy_effort = (
                call_meta.get("reasoning_effort")
                if (call_meta and (call_meta.get("_effort_validated") or call_meta.get("_reasoning_effort_unset")))
                else ((call_meta and call_meta.get("reasoning_effort")) or SETTINGS.get("siwc_reasoning_effort"))
            )
            async with aclosing(call_antigravity_cli(normalized, cfg["model"], call_meta, temperature, max_tokens, effort=agy_effort)) as source:
                async for chunk in source:
                    yield chunk
        elif cfg["provider"] == "antigravity_acp":
            async with aclosing(call_antigravity_acp(normalized, cfg["model"], call_meta)) as source:
                async for chunk in source:
                    yield chunk
        elif cfg["provider"] == "kiro_acp":
            async with aclosing(call_kiro_acp(normalized, cfg["model"], call_meta, timeout=request_timeout)) as source:
                async for chunk in source:
                    yield chunk
        elif cfg["provider"] == "codex_cli":
            codex_effort = (
                call_meta.get("reasoning_effort")
                if (call_meta and (call_meta.get("_effort_validated") or call_meta.get("_reasoning_effort_unset")))
                else ((call_meta and call_meta.get("reasoning_effort")) or SETTINGS.get("siwc_reasoning_effort"))
            )
            codex_verbosity = (
                (call_meta and (call_meta.get("model_verbosity") or call_meta.get("codex_verbosity")))
                or SETTINGS.get("codex_verbosity")
            )
            async with aclosing(call_codex_cli(
                normalized, cfg["model"], call_meta, temperature, max_tokens,
                reasoning_effort=codex_effort, verbosity=codex_verbosity,
                include_audio=bool(cfg.get("audio", False)),
            )) as source:
                async for chunk in source:
                    yield chunk
        elif cfg["provider"] == "siwc":
            async for chunk in call_siwc(normalized, cfg["model"], call_meta, temperature, max_tokens, request_timeout=request_timeout):
                yield chunk
        else:
            yield f"[错误] 未知 provider: {cfg.get('provider')}"

    # 通用召回记忆滚动保留：除 vertex（在 _stream_gemini 内自带诊断协同）外，
    # 其余普通 HTTP API 线路在此统一复用 native_working_memory，不再为各 Provider 重复实现。
    general_working: dict = {}
    if cfg["provider"] in ("gemini", "siliconflow", "aipro", "custom_openai", "302.ai", "siwc", "deepseek", "minimax", "dtmaas"):
        normalized, general_working = await native_working_memory.prepare(normalized, call_meta)
        if general_working:
            call_meta["_working_memory_env"] = general_working
            if not await native_working_memory.still_current(call_meta, general_working["working_memory"]["entries"]):
                yield "[模型错误] 会话、记忆或权限已改变，请重新发送。"
                return

    think_filter = ThinkTagReasoningFilter(call_meta)
    stream_ok = True
    async with aclosing(_raw_chunks()) as source:
        async for chunk in source:
            if cancel_event and cancel_event.is_set():
                stream_ok = False
                return
            if isinstance(chunk, StreamActivity):
                yield chunk
                continue
            if isinstance(chunk, str) and chunk.startswith(CLI_STATUS_PREFIX):
                yield chunk
                continue
            if isinstance(chunk, str) and chunk.startswith("[") and "错误" in chunk[:24]:
                stream_ok = False
            visible = think_filter.feed(chunk)
            if visible:
                yield visible
            elif chunk:
                # A real content chunk can be entirely hidden inside <think> tags.
                yield StreamActivity()

    tail = think_filter.flush()
    if tail and not (cancel_event and cancel_event.is_set()):
        yield tail
    if general_working and stream_ok and not (cancel_event and cancel_event.is_set()) and not call_meta.get("provider_error"):
        native_working_memory.completed(call_meta)
