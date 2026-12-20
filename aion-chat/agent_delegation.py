"""通用人格自主委托 Agent 基础设施。

核心职责：
- 独立任务队列与持久化（data/agent_delegation/delegation.sqlite3，不修改 chat.db）
- 通用执行器注册与适配层（第一阶段内置 Antigravity Desktop Sidecar，未来可扩展 Codex/AGY CLI/Kiro/Claude Code）
- 能力发现与简洁提示词生成（不硬编码人格名称、数量、模型或固定执行器）
- 隐私边界控制（仅传人格明确提供的意图与背景，不泄露完整人格提示词/私人记忆/聊天记录）
- 完整异步闭环：发起 -> 派发 -> 回传 -> 后台多模态验收 -> 有限返工 -> 自主交付
- 区分取消排队任务与主动中止正在执行的任务
"""

from __future__ import annotations

import residents
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname
from uuid import uuid4

from config import DATA_DIR, UPLOADS_DIR
from agent_delegation_policy import (
    PERMISSION_TIERS,
    build_policy_guidance_lines,
    effective_capabilities,
    evaluate_action_safety,
    is_actor_executor_allowed,
    load_policy_config,
    save_policy_config,
)


log = logging.getLogger("agent_delegation")

CAPABILITY_KEY = "agent_delegation"
DEFAULT_EXECUTOR_ID = "antigravity_desktop"
BRIDGE_HEARTBEAT_TTL = 60.0
DISPATCH_LEASE_SECONDS = 60.0
MAX_REPORT_IMAGE_BYTES = 20 * 1024 * 1024
ALLOWED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
ALLOWED_OPEN_SUFFIXES = {
    ".html", ".htm", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg",
    ".pdf", ".mp4", ".webm", ".mp3", ".wav", ".m4a", ".ogg", ".txt",
}
_DIR_FALLBACK_MEDIA_SUFFIXES = {".mp4", ".webm", ".pdf", ".mp3", ".wav", ".m4a", ".ogg"}

BASE_DIR = Path(__file__).resolve().parent
REPORT_SCRIPT_PATH = BASE_DIR / "scripts" / "agent_delegation_report.py"

# 支持通用写法 [委托任务:...] / [委托:...] 以及兼容原版 [桌面托付:...]
DELEGATION_CMD_PATTERN = re.compile(
    r"(?:\[\s*(?:委托任务|委托|桌面托付)\s*[：:]\s*([^\]]+)\]"
    r"|［\s*(?:委托任务|委托|桌面托付)\s*[：:]\s*([^］]+)］"
    r"|【\s*(?:委托任务|委托|桌面托付)\s*[：:]\s*([^】]+)】)"
)
_DELEGATION_OPEN_RE = re.compile(r"([\[［【])\s*(委托任务|委托|桌面托付)\s*[：:]")
_BRACKET_CLOSE_MAP = {"[": "]", "［": "］", "【": "】"}
_ALL_CLOSE_BRACKETS = frozenset(_BRACKET_CLOSE_MAP.values())

_SURPRISE_KINDS = {"surprise", "惊喜", "礼物"}
_RESEARCH_KINDS = {"research", "研究", "调研", "查资料"}
_CREATIVE_KINDS = {"creative", "创作", "美工", "插画", "作品"}
_TASK_KINDS = {"task", "任务", "干活", "工作", "协助"}
_AUTO_EXECUTOR_ALIASES = {"", "auto", "自动", "任意", "default"}


def iter_delegation_commands(text: str) -> list[tuple[int, int, str, str]]:
    """返回 [(start, end, tag, body), ...]，容忍内部嵌套括号和全半角混用。"""
    raw = text or ""
    results: list[tuple[int, int, str, str]] = []
    pos = 0
    n = len(raw)
    while pos < n:
        match = _DELEGATION_OPEN_RE.search(raw, pos)
        if not match:
            break
        open_ch = match.group(1)
        tag = match.group(2)
        root_close = _BRACKET_CLOSE_MAP[open_ch]
        body_start = match.end()
        stack = [root_close]
        fallback_close = -1
        matched_end = -1
        idx = body_start
        while idx < n:
            ch = raw[idx]
            if ch in _BRACKET_CLOSE_MAP:
                if len(stack) == 1 and fallback_close >= 0 and _DELEGATION_OPEN_RE.match(raw, idx):
                    matched_end = fallback_close
                    break
                stack.append(_BRACKET_CLOSE_MAP[ch])
            elif ch in _ALL_CLOSE_BRACKETS:
                if ch == stack[-1]:
                    stack.pop()
                    if not stack:
                        matched_end = idx
                        break
                elif len(stack) == 1:
                    fallback_close = idx
            idx += 1
        if matched_end < 0 and fallback_close >= 0:
            matched_end = fallback_close
        if matched_end < 0:
            break
        results.append((match.start(), matched_end + 1, tag, raw[body_start:matched_end]))
        pos = matched_end + 1
    return results


def has_delegation_command(text: str) -> bool:
    return bool(iter_delegation_commands(text))


def strip_delegation_commands(text: str, *, strip_unclosed: bool = False) -> str:
    raw = text or ""
    spans = iter_delegation_commands(raw)
    if spans:
        parts: list[str] = []
        cursor = 0
        for start, end, _, _ in spans:
            parts.append(raw[cursor:start])
            cursor = end
        parts.append(raw[cursor:])
        raw = "".join(parts)
    if strip_unclosed:
        unclosed = _DELEGATION_OPEN_RE.search(raw)
        if unclosed:
            raw = raw[:unclosed.start()]
    return raw


def _is_enabled() -> bool:
    try:
        from capabilities import is_capability_enabled
        return bool(is_capability_enabled(CAPABILITY_KEY))
    except Exception:
        return True


def resolve_actor_label(actor: str) -> str:
    """动态解析人格显示名，不硬编码人格名称与数量。"""
    from chatroom import get_chatroom_names
    return residents.legacy_directory(get_chatroom_names()).history(actor).name


def _resolve_python_executable() -> str:
    venv_py = BASE_DIR.parent / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable or "python"


def _strip_code_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _find_balanced_json_object(text: str) -> str:
    start = text.find("{")
    if start < 0:
        return ""
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : idx + 1]
    return ""


def _parse_review_verdict(raw: str) -> dict[str, Any]:
    cleaned = _strip_code_fence(raw)
    if not cleaned:
        return {}
    candidates = [cleaned]
    extracted = _find_balanced_json_object(cleaned)
    if extracted and extracted != cleaned:
        candidates.append(extracted)
    for item in candidates:
        try:
            parsed = json.loads(item)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    return {}


def _url_or_path_to_local(raw: str) -> Path | None:
    clean = (raw or "").strip()
    if not clean:
        return None
    parsed = urlsplit(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme == "file":
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        local_str = url2pathname(unquote(parsed.path or ""))
        return Path(local_str).resolve() if local_str else None
    if scheme in ("http", "https"):
        return None
    try:
        return Path(clean).expanduser().resolve()
    except OSError:
        return None


def resolve_safe_open_target(
    *,
    url: str = "",
    artifact_dir: str = "",
    image_path: str = "",
    artifacts_root: Path | None = None,
) -> str:
    """返回可安全在桌面打开的目标 URL 或 file:// URI。"""
    clean_url = (url or "").strip()
    if clean_url:
        parsed = urlsplit(clean_url)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            return clean_url
        if parsed.scheme.lower() == "file":
            local = _url_or_path_to_local(clean_url)
            if local and _is_allowed_local_artifact(local, artifacts_root):
                return local.as_uri()

    if artifact_dir:
        local_dir = _url_or_path_to_local(artifact_dir)
        if local_dir and local_dir.is_dir() and _is_inside_artifacts_root(local_dir, artifacts_root):
            index_html = local_dir / "index.html"
            if index_html.is_file():
                return index_html.resolve().as_uri()
            for child in sorted(local_dir.iterdir()):
                if child.is_file() and child.suffix.lower() in _DIR_FALLBACK_MEDIA_SUFFIXES:
                    return child.resolve().as_uri()

    if image_path:
        local_img = _url_or_path_to_local(image_path)
        if local_img and _is_allowed_local_artifact(local_img, artifacts_root):
            return local_img.as_uri()
    return ""


def _is_inside_artifacts_root(path: Path, artifacts_root: Path | None) -> bool:
    if artifacts_root is None:
        return False
    try:
        return path.resolve().is_relative_to(artifacts_root.resolve())
    except (OSError, ValueError):
        return False


def _is_allowed_local_artifact(path: Path, artifacts_root: Path | None) -> bool:
    return (
        path.is_file()
        and path.suffix.lower() in ALLOWED_OPEN_SUFFIXES
        and _is_inside_artifacts_root(path, artifacts_root)
    )


# ── 执行器适配层（通用协议，Phase 1 内置 Antigravity Desktop） ───────────────────


@dataclass(frozen=True)
class ExecutorSpec:
    executor_id: str
    display_name: str
    kind: str  # sidecar_bridge | acp | app_server | cli
    capabilities: tuple[str, ...]
    description: str
    dispatch_mode: str = "poll"  # poll | push


class ExecutorAdapter:
    """外部执行器适配器基类。接入新 Harness（如 Codex/Kiro/Claude Code）只需继承并注册。"""

    spec: ExecutorSpec

    def build_execution_prompt(
        self,
        task: dict[str, Any],
        *,
        action: str,
        config: dict[str, Any],
        artifacts_dir: Path,
        report_script_path: Path,
    ) -> str:
        raise NotImplementedError

    def build_dispatch_job(
        self,
        task: dict[str, Any],
        *,
        action: str,
        config: dict[str, Any],
        artifacts_dir: Path,
        report_script_path: Path,
    ) -> dict[str, Any]:
        prompt = self.build_execution_prompt(
            task,
            action=action,
            config=config,
            artifacts_dir=artifacts_dir,
            report_script_path=report_script_path,
        )
        return {
            "task_id": task["id"],
            "executor_id": self.spec.executor_id,
            "action": action,
            "kind": task["kind"],
            "title": task["title"],
            "actor": task["actor"],
            "round_num": int(task["round_num"] or 1),
            "external_session_id": str(task.get("external_session_id") or ""),
            "agy_conversation_id": str(task.get("external_session_id") or ""),
            "artifact_dir": str(task.get("artifact_dir") or ""),
            "prompt": prompt,
        }

    def build_cancel_job(self, task: dict[str, Any]) -> dict[str, Any]:
        return {
            "task_id": task["id"],
            "executor_id": self.spec.executor_id,
            "action": "cancel",
            "title": task["title"],
            "external_session_id": str(task.get("external_session_id") or ""),
            "agy_conversation_id": str(task.get("external_session_id") or ""),
            "reason": str(task.get("cancel_reason") or "任务已取消"),
        }


class AntigravityDesktopAdapter(ExecutorAdapter):
    """第一阶段执行器：通过独立 Sidecar Bridge + agentapi 唤醒桌面端 Antigravity。"""

    spec = ExecutorSpec(
        executor_id=DEFAULT_EXECUTOR_ID,
        display_name="Antigravity 桌面端",
        kind="sidecar_bridge",
        capabilities=(
            "creative",
            "image",
            "research",
            "multimedia",
            "web_browse",
            "desktop_surprise",
            "coding",
            "file_ops",
            "packages",
        ),
        description=(
            "拥有完整工具、技能、MCP、浏览器、文件处理、图片与多媒体创作及可逆桌面动作能力，"
            "独立运行不阻塞聊天。"
        ),
        dispatch_mode="poll",
    )

    def build_execution_prompt(
        self,
        task: dict[str, Any],
        *,
        action: str,
        config: dict[str, Any],
        artifacts_dir: Path,
        report_script_path: Path,
    ) -> str:
        task_id = str(task["id"])
        actor_name = resolve_actor_label(str(task.get("actor") or ""))
        title = str(task.get("title") or "委托任务")
        intent = str(task.get("intent") or "")
        kind = str(task.get("kind") or "task")
        task_dir = Path(str(task.get("artifact_dir") or (artifacts_dir / task_id)))
        python_exe = _resolve_python_executable()
        policy_lines = "\n".join(
            f"- {line}" for line in build_policy_guidance_lines(config, artifacts_dir=artifacts_dir)
        )

        report_cmd = (
            f'"{python_exe}" "{report_script_path}" '
            f'--task-id "{task_id}" --status done '
            f'--summary "简明成果摘要" --artifact-dir "{task_dir}"'
        )
        fail_cmd = (
            f'"{python_exe}" "{report_script_path}" '
            f'--task-id "{task_id}" --status failed --summary "失败原因"'
        )

        if action == "revise":
            notes = str(task.get("latest_revision_notes") or "").strip()
            return (
                f"【小家委托返工 | {actor_name}】\n"
                f"任务 ID：`{task_id}`\n"
                f"标题：{title}\n"
                f"任务目录：`{task_dir}`\n"
                f"返工意见：\n{notes or '请按原意图继续打磨并补充清晰预览。'}\n\n"
                f"权限与安全要求：\n{policy_lines}\n\n"
                f"完成后请务必执行回传命令（有预览图请加 `--image \"图片路径\"`，有网址请加 `--url \"链接\"`）：\n"
                f"{report_cmd}\n"
                f"若确实无法完成，请执行：\n{fail_cmd}"
            )

        surprise_hint = (
            "这是一次带惊喜感的可逆创作或桌面互动，请充分发挥创意和原生工具能力，"
            "避免提前向用户剧透；若执行桌面动作请尽量不抢占用户当前窗口、键盘和鼠标。\n"
            if kind == "surprise"
            else "请充分发挥你的原生工具、技能、MCP、浏览器、文件与多媒体创作能力，高质量完成任务。\n"
        )
        return (
            f"【小家自主委托 | 发起人格：{actor_name}】\n"
            f"任务 ID：`{task_id}`\n"
            f"类型：{kind}\n"
            f"标题：{title}\n"
            f"专属产出目录：`{task_dir}`\n\n"
            f"人格提供的意图与背景资料（仅此部分，不含多余隐私）：\n{intent}\n\n"
            f"{surprise_hint}"
            f"权限与安全要求：\n{policy_lines}\n\n"
            f"执行完成后，务必调用回传脚本把结果发回小家验收（如有预览图加 `--image \"绝对路径\"`，有外部链接加 `--url \"URL\"`）：\n"
            f"{report_cmd}\n"
            f"若执行失败或被权限边界阻止，也请务必回传失败原因：\n{fail_cmd}"
        )


class ExecutorRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, ExecutorAdapter] = {}

    def register(self, adapter: ExecutorAdapter) -> None:
        self._adapters[adapter.spec.executor_id] = adapter

    def get(self, executor_id: str) -> ExecutorAdapter | None:
        return self._adapters.get((executor_id or "").strip())

    def all_adapters(self) -> list[ExecutorAdapter]:
        return list(self._adapters.values())


# ── 核心委托管理器 ─────────────────────────────────────────────────────────────


class AgentDelegationManager:
    """持久化任务队列、执行器心跳与能力发现、取消中止与后台验收返工闭环。"""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        uploads_dir: Path | None = None,
        require_actor: Callable[[str], str] = residents.require_actor,
    ) -> None:
        self.require_actor = require_actor
        self.registry = ExecutorRegistry()
        self.registry.register(AntigravityDesktopAdapter())
        self._heartbeats: dict[str, float] = {}
        self._pending_open_jobs: dict[str, list[dict[str, Any]]] = {}
        self._review_tasks: set[asyncio.Task] = set()
        self.configure(base_dir=base_dir, uploads_dir=uploads_dir)

    def configure(
        self,
        *,
        base_dir: Path | None = None,
        uploads_dir: Path | None = None,
    ) -> None:
        self._base_dir = (base_dir or (DATA_DIR / "agent_delegation")).resolve()
        self._db_path = self._base_dir / "delegation.sqlite3"
        self._config_path = self._base_dir / "config.json"
        self._artifacts_dir = self._base_dir / "artifacts"
        self._uploads_dir = (uploads_dir or UPLOADS_DIR).resolve()
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._artifacts_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            self._init_schema(conn)

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def config_path(self) -> Path:
        return self._config_path

    @property
    def artifacts_dir(self) -> Path:
        return self._artifacts_dir

    @contextmanager
    def _connect(self):
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS delegation_tasks (
                id TEXT PRIMARY KEY,
                actor TEXT NOT NULL,
                executor_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'task',
                title TEXT NOT NULL,
                intent TEXT NOT NULL,
                fingerprint TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL DEFAULT 'private',
                source_id TEXT NOT NULL DEFAULT '',
                source_msg_id TEXT NOT NULL DEFAULT '',
                trigger_origin TEXT NOT NULL DEFAULT 'chat',
                status TEXT NOT NULL DEFAULT 'queued',
                round_num INTEGER NOT NULL DEFAULT 1,
                revision_count INTEGER NOT NULL DEFAULT 0,
                external_session_id TEXT NOT NULL DEFAULT '',
                artifact_dir TEXT NOT NULL DEFAULT '',
                latest_summary TEXT NOT NULL DEFAULT '',
                latest_image_url TEXT NOT NULL DEFAULT '',
                latest_artifact_dir TEXT NOT NULL DEFAULT '',
                latest_url TEXT NOT NULL DEFAULT '',
                latest_files_json TEXT NOT NULL DEFAULT '[]',
                latest_revision_notes TEXT NOT NULL DEFAULT '',
                cancel_reason TEXT NOT NULL DEFAULT '',
                cancel_requested_at REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                dispatch_started_at REAL NOT NULL DEFAULT 0,
                running_started_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_delegation_tasks_status
                ON delegation_tasks(executor_id, status, created_at);
            CREATE INDEX IF NOT EXISTS idx_delegation_tasks_actor_created
                ON delegation_tasks(actor, created_at DESC);

            CREATE TABLE IF NOT EXISTS delegation_reports (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                round_num INTEGER NOT NULL,
                status TEXT NOT NULL,
                summary TEXT NOT NULL,
                image_path TEXT NOT NULL DEFAULT '',
                image_url TEXT NOT NULL DEFAULT '',
                artifact_dir TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                files_json TEXT NOT NULL DEFAULT '[]',
                review_decision TEXT NOT NULL DEFAULT '',
                review_notes TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_delegation_reports_task
                ON delegation_reports(task_id, created_at ASC);
            """
        )
        conn.commit()

    # ── 配置与权限 ──────────────────────────────────────────────────────────

    def get_config(self) -> dict[str, Any]:
        return load_policy_config(self._config_path)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        current = self.get_config()
        merged = dict(current)
        for key, value in (patch or {}).items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                sub = dict(merged[key])
                sub.update(value)
                merged[key] = sub
            else:
                merged[key] = value
        return save_policy_config(self._config_path, merged)

    # ── 执行器心跳与能力发现 ────────────────────────────────────────────────

    def record_heartbeat(
        self,
        executor_id: str = DEFAULT_EXECUTOR_ID,
        *,
        now: float | None = None,
    ) -> float:
        ts = time.time() if now is None else float(now)
        self._heartbeats[(executor_id or DEFAULT_EXECUTOR_ID).strip()] = ts
        return ts

    def reset_heartbeats(self) -> None:
        self._heartbeats.clear()

    def is_executor_online(
        self,
        executor_id: str = DEFAULT_EXECUTOR_ID,
        *,
        now: float | None = None,
    ) -> bool:
        ts = self._heartbeats.get((executor_id or DEFAULT_EXECUTOR_ID).strip(), 0.0)
        if ts <= 0:
            return False
        current = time.time() if now is None else float(now)
        return (current - ts) <= BRIDGE_HEARTBEAT_TTL

    def any_executor_online(self, *, now: float | None = None) -> bool:
        return any(
            self.is_executor_online(adapter.spec.executor_id, now=now)
            for adapter in self.registry.all_adapters()
        )

    def describe_executors(self, *, actor: str = "", now: float | None = None) -> list[dict[str, Any]]:
        cfg = self.get_config()
        items: list[dict[str, Any]] = []
        for adapter in self.registry.all_adapters():
            spec = adapter.spec
            allowed, deny_reason = (
                is_actor_executor_allowed(cfg, actor=actor, executor_id=spec.executor_id)
                if actor
                else (True, "")
            )
            caps = effective_capabilities(
                cfg,
                actor=actor,
                executor_id=spec.executor_id,
                executor_supported=spec.capabilities,
            )
            items.append({
                "executor_id": spec.executor_id,
                "display_name": spec.display_name,
                "kind": spec.kind,
                "online": self.is_executor_online(spec.executor_id, now=now),
                "authorized": allowed,
                "deny_reason": deny_reason,
                "capabilities": caps,
                "description": spec.description,
                "dispatch_mode": spec.dispatch_mode,
            })
        return items

    def select_executor(
        self,
        requested: str = "",
        *,
        actor: str = "",
        kind: str = "task",
        now: float | None = None,
    ) -> tuple[str | None, str]:
        req = (requested or "").strip().lower()
        cfg = self.get_config()
        if req not in _AUTO_EXECUTOR_ALIASES:
            adapter = self.registry.get(req)
            if not adapter:
                return None, f"未知执行器：{requested}"
            ok, reason = is_actor_executor_allowed(cfg, actor=actor, executor_id=adapter.spec.executor_id)
            if not ok:
                return None, reason
            if not self.is_executor_online(adapter.spec.executor_id, now=now):
                return None, f"执行器 {adapter.spec.display_name} 当前离线"
            return adapter.spec.executor_id, ""

        # 自动选择：先检查人格自身是否被禁用，再优先选择在线且已授权的执行器
        actor_policy = (cfg.get("actor_policies") or {}).get(actor) or {}
        if isinstance(actor_policy, dict) and actor_policy.get("enabled") is False:
            return None, f"人格 {actor} 的外部委托权限已关闭"

        desired_cap = "desktop_surprise" if kind == "surprise" else ("research" if kind == "research" else "creative")
        fallback_online: str | None = None
        any_online = False
        for info in self.describe_executors(actor=actor, now=now):
            if not info["online"]:
                continue
            any_online = True
            if not info["authorized"]:
                continue
            if desired_cap in info["capabilities"]:
                return info["executor_id"], ""
            if fallback_online is None:
                fallback_online = info["executor_id"]
        if fallback_online:
            return fallback_online, ""
        if not any_online:
            return None, "当前没有在线的外部执行器（离线）"
        return None, "当前没有已授权的在线外部执行器"

    def build_ability_prompt(self, *, actor: str = "", user_name: str = "用户") -> str:
        """生成发给人格的简洁能力发现与委托说明（低 Token 负担）。"""
        executors = [
            e for e in self.describe_executors(actor=actor)
            if e["online"] and e["authorized"]
        ]
        if not executors:
            return ""
        cfg = self.get_config()
        tier_name = str(cfg.get("permission_tier") or "safe_creative")
        tier_label = (PERMISSION_TIERS.get(tier_name) or {}).get("label", tier_name)

        exec_lines = []
        for e in executors:
            caps = "、".join(e["capabilities"])
            exec_lines.append(f"- `{e['executor_id']}`（{e['display_name']}，在线）：能力 [{caps}]")

        return (
            f"[委托任务:执行器或auto|标题|意图与必要背景] — 当你想委托外部 Agent 异步完成创作、插画、研究、小游戏、视频/纪念册或给{user_name}制造可逆桌面惊喜时使用。\n"
            f"当前可用执行器（授权档位：{tier_label}）：\n"
            + "\n".join(exec_lines)
            + "\n只提供完成该任务所需的意图与背景，不要泄露无关隐私；任务异步执行，完成后你会先后台验收，满意再自行决定如何交付（惊喜任务请勿提前剧透）；严禁破坏小家代码、数据库、备份或系统文件。"
        )

    # ── 任务查询、限额与创建 ────────────────────────────────────────────────

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM delegation_tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row else None

    def list_tasks(self, *, limit: int = 20, actor: str = "", status: str = "") -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit or 20), 200)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM delegation_tasks {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def list_reports(self, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM delegation_reports WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["files"] = json.loads(item.pop("files_json", "[]") or "[]")
            except ValueError:
                item["files"] = []
            out.append(item)
        return out

    def _row_to_task(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["latest_files"] = json.loads(d.pop("latest_files_json", "[]") or "[]")
        except ValueError:
            d["latest_files"] = []
        return d

    def _today_start_ts(self, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        try:
            dt = datetime.fromtimestamp(ts)
            return datetime(dt.year, dt.month, dt.day).timestamp()
        except (OSError, OverflowError, ValueError):
            return max(0.0, ts - (ts % 86400.0))

    def count_actor_tasks_today(
        self,
        actor: str,
        *,
        trigger_origin: str = "",
        now: float | None = None,
    ) -> int:
        day_start = self._today_start_ts(now)
        with self._connect() as conn:
            if trigger_origin:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM delegation_tasks
                    WHERE actor = ? AND trigger_origin = ? AND created_at >= ? AND status != 'cancelled'
                    """,
                    (actor, trigger_origin, day_start),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM delegation_tasks
                    WHERE actor = ? AND created_at >= ? AND status != 'cancelled'
                    """,
                    (actor, day_start),
                ).fetchone()
        return int(row["cnt"] or 0) if row else 0

    def can_actor_dispatch_autonomy(self, actor: str, *, now: float | None = None) -> bool:
        cfg = self.get_config()
        limit = int((cfg.get("limits") or {}).get("autonomy_daily_limit_per_actor", 2))
        if limit <= 0:
            return False
        actor_policy = (cfg.get("actor_policies") or {}).get(actor) or {}
        if isinstance(actor_policy, dict) and actor_policy.get("enabled") is False:
            return False
        return self.count_actor_tasks_today(actor, trigger_origin="autonomy", now=now) < limit

    def _compute_fingerprint(self, actor: str, executor_id: str, title: str, intent: str) -> str:
        raw = f"{actor.strip().lower()}|{executor_id.strip().lower()}|{title.strip().lower()}|{intent.strip().lower()[:300]}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def create_task(
        self,
        *,
        actor: str,
        title: str,
        intent: str,
        executor_id: str = "auto",
        kind: str = "task",
        source_type: str = "private",
        source_id: str = "",
        source_msg_id: str = "",
        trigger_origin: str = "chat",
        now: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """校验权限、在线状态、频率与防重后入队，返回 (task, error_reason)。"""
        try:
            clean_actor = self.require_actor(actor)
        except residents.IdentityError:
            return None, "人格未注册或委托权限已关闭"
        if source_type not in ("private", "chatroom") or (source_type == "chatroom" and not source_id):
            return None, "缺少有效的委托来源"
        clean_title = (title or "").strip()[:120] or "委托任务"
        clean_intent = (intent or "").strip()[:4000]
        if not clean_intent:
            return None, "任务意图不能为空"

        cfg = self.get_config()
        limits = cfg.get("limits") or {}
        ts = time.time() if now is None else float(now)

        # 频率与预算限制
        actor_policy = (cfg.get("actor_policies") or {}).get(clean_actor) or {}
        daily_limit = int(
            actor_policy.get("daily_limit")
            if isinstance(actor_policy, dict) and actor_policy.get("daily_limit") is not None
            else limits.get("daily_limit_per_actor", 12)
        )
        if self.count_actor_tasks_today(clean_actor, now=ts) >= daily_limit:
            return None, f"今日委托次数已达上限（{daily_limit}）"
        if trigger_origin == "autonomy" and not self.can_actor_dispatch_autonomy(clean_actor, now=ts):
            return None, "今日自主委托次数已达上限"

        # 粗粒度安全预检（拒绝明显不可逆高危破坏意图）
        safety = evaluate_action_safety(
            action_type="execute",
            command_text=clean_intent,
            config=cfg,
            artifacts_root=self._artifacts_dir,
        )
        if not safety.allowed:
            return None, safety.reason

        selected_exec, exec_err = self.select_executor(
            executor_id,
            actor=clean_actor,
            kind=kind,
            now=ts,
        )
        if not selected_exec:
            return None, exec_err

        # 防重复执行
        fp = self._compute_fingerprint(clean_actor, selected_exec, clean_title, clean_intent)
        dedup_window = int(limits.get("dedup_window_seconds", 120))
        if dedup_window > 0:
            with self._connect() as conn:
                dup = conn.execute(
                    """
                    SELECT id, status FROM delegation_tasks
                    WHERE fingerprint = ? AND created_at >= ?
                      AND status IN ('queued', 'dispatching', 'running', 'reviewing', 'pending_revise')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (fp, ts - dedup_window),
                ).fetchone()
            if dup:
                return None, f"相同任务正在执行或排队中（{dup['id']}），已避免重复派发"

        task_id = f"dlg_{int(ts * 1000)}_{uuid4().hex[:6]}"
        task_artifact_dir = self._artifacts_dir / task_id
        task_artifact_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_artifacts_index()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO delegation_tasks (
                    id, actor, executor_id, kind, title, intent, fingerprint,
                    source_type, source_id, source_msg_id, trigger_origin,
                    status, round_num, revision_count, artifact_dir,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 1, 0, ?, ?, ?)
                """,
                (
                    task_id,
                    clean_actor,
                    selected_exec,
                    kind,
                    clean_title,
                    clean_intent,
                    fp,
                    source_type,
                    source_id,
                    source_msg_id,
                    trigger_origin,
                    str(task_artifact_dir),
                    ts,
                    ts,
                ),
            )
            conn.commit()
        return self.get_task(task_id), ""

    def _ensure_artifacts_index(self) -> None:
        index_path = self._artifacts_dir / "INDEX.md"
        if not index_path.exists():
            index_path.write_text(
                "# 小家委托作品与任务产出目录\n\n"
                "本目录由 AionsHome 自主委托模块自动维护，每个子目录对应一次任务产出，并纳入系统备份。\n",
                encoding="utf-8",
            )

    # ── 指令解析与聊天集成 ──────────────────────────────────────────────────

    def parse_command_body(self, raw_body: str, *, tag: str = "委托任务") -> tuple[str, str, str, str] | None:
        """解析指令体，返回 (executor_id, kind, title, intent)。"""
        parts = [p.strip() for p in (raw_body or "").split("|")]
        parts = [p for p in parts if p]
        if len(parts) < 2:
            return None

        if tag == "桌面托付":
            # 兼容原版：[桌面托付:task或surprise|标题|意图]
            if len(parts) >= 3:
                raw_kind, title, intent = parts[0].lower(), parts[1], "|".join(parts[2:]).strip()
            else:
                raw_kind, title, intent = "task", parts[0], parts[1]
            kind = "surprise" if raw_kind in _SURPRISE_KINDS else "task"
            return DEFAULT_EXECUTOR_ID, kind, title, intent

        # 通用写法：[委托任务:执行器或auto|标题|意图] 或 [委托任务:类型|标题|意图] 或 [委托任务:标题|意图]
        if len(parts) == 2:
            return "auto", "task", parts[0], parts[1]

        first = parts[0].strip().lower()
        title = parts[1]
        intent = "|".join(parts[2:]).strip()
        if first in _SURPRISE_KINDS:
            return "auto", "surprise", title, intent
        if first in _RESEARCH_KINDS:
            return "auto", "research", title, intent
        if first in _CREATIVE_KINDS:
            return "auto", "creative", title, intent
        if first in _TASK_KINDS:
            return "auto", "task", title, intent
        if first in _AUTO_EXECUTOR_ALIASES or self.registry.get(first):
            inferred_kind = "surprise" if any(k in title for k in ("惊喜", "壁纸", "礼物")) else "task"
            return first or "auto", inferred_kind, title, intent
        return "auto", "task", parts[0], "|".join(parts[1:]).strip()

    async def process_commands(
        self,
        text: str,
        *,
        sender: str,
        source_type: str = "private",
        source_id: str = "",
        source_msg_id: str = "",
        save_system_message: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        """从人格回复中提取并派发委托指令，剥离指令标记，保留惊喜不提前剧透设计。"""
        spans = iter_delegation_commands(text or "")
        if not spans:
            return text
        cleaned = strip_delegation_commands(text or "").strip()
        if not _is_enabled():
            return cleaned

        for _, _, tag, body in spans:
            parsed = self.parse_command_body(body, tag=tag)
            if not parsed:
                continue
            executor_id, kind, title, intent = parsed
            task, err = self.create_task(
                actor=sender,
                title=title,
                intent=intent,
                executor_id=executor_id,
                kind=kind,
                source_type=source_type,
                source_id=source_id,
                source_msg_id=source_msg_id,
                trigger_origin="chat",
            )
            if task and save_system_message:
                # 惊喜不提前剧透，普通任务可留一条低调系统回执
                if task["kind"] != "surprise":
                    try:
                        await save_system_message(
                            f"已异步委托「{task['title']}」（{task['executor_id']}），完成后将自动验收汇报。"
                        )
                    except Exception:
                        pass
            elif err:
                log.info("Delegation command skipped for %s: %s", sender, err)
        return cleaned

    # ── 派发、租约、超时与双模式取消 ────────────────────────────────────────

    def poll_next_dispatch(
        self,
        *,
        executor_id: str = DEFAULT_EXECUTOR_ID,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        exec_id = (executor_id or DEFAULT_EXECUTOR_ID).strip()
        adapter = self.registry.get(exec_id)
        if not adapter:
            return None

        ts = time.time() if now is None else float(now)
        cfg = self.get_config()
        timeout_sec = int((cfg.get("limits") or {}).get("task_timeout_seconds", 900))

        # 1) 优先投递 open_display（已完成验收的安全展示任务）
        open_q = self._pending_open_jobs.get(exec_id)
        if open_q:
            return open_q.pop(0)

        with self._connect() as conn:
            # 回收过期派发租约
            conn.execute(
                """
                UPDATE delegation_tasks
                SET status = CASE WHEN revision_count > 0 THEN 'pending_revise' ELSE 'queued' END,
                    dispatch_started_at = 0,
                    updated_at = ?
                WHERE executor_id = ? AND status = 'dispatching'
                  AND dispatch_started_at > 0 AND (? - dispatch_started_at) > ?
                """,
                (ts, exec_id, ts, DISPATCH_LEASE_SECONDS),
            )
            # 标记超时未回传的运行中任务
            conn.execute(
                """
                UPDATE delegation_tasks
                SET status = 'failed',
                    last_error = '任务执行超时，未收到执行器回传',
                    updated_at = ?
                WHERE executor_id = ? AND status = 'running'
                  AND running_started_at > 0 AND (? - running_started_at) > ?
                """,
                (ts, exec_id, ts, timeout_sec),
            )

            # 2) 高优先级：正在中止的任务，通知 Bridge 立即停止后台执行
            cancelling_row = conn.execute(
                """
                SELECT * FROM delegation_tasks
                WHERE executor_id = ? AND status = 'cancelling'
                ORDER BY cancel_requested_at ASC LIMIT 1
                """,
                (exec_id,),
            ).fetchone()
            if cancelling_row:
                conn.commit()
                return adapter.build_cancel_job(self._row_to_task(cancelling_row))

            if not _is_enabled():
                conn.commit()
                return None

            # 3) 正常派发：pending_revise / queued
            row = conn.execute(
                """
                SELECT * FROM delegation_tasks
                WHERE executor_id = ? AND status IN ('pending_revise', 'queued')
                ORDER BY CASE WHEN status = 'pending_revise' THEN 0 ELSE 1 END, created_at ASC
                LIMIT 1
                """,
                (exec_id,),
            ).fetchone()
            if not row:
                conn.commit()
                return None

            self.require_actor(row["actor"])
            action = "revise" if row["status"] == "pending_revise" else "create"
            conn.execute(
                """
                UPDATE delegation_tasks
                SET status = 'dispatching', dispatch_started_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (ts, ts, row["id"]),
            )
            conn.commit()
            task = self._row_to_task(row)

        return adapter.build_dispatch_job(
            task,
            action=action,
            config=cfg,
            artifacts_dir=self._artifacts_dir,
            report_script_path=REPORT_SCRIPT_PATH,
        )

    def mark_dispatched(
        self,
        task_id: str,
        *,
        ok: bool,
        external_session_id: str = "",
        error: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        clean_session = (external_session_id or "").strip()
        clean_err = (error or "").strip()[:1000]
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM delegation_tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"unknown task: {task_id}")
            if row["status"] in ("cancelled", "cancelling"):
                # 若派发途中用户已发起取消，记录会话 ID 以便 Bridge 执行真正中止
                next_session = clean_session or str(row["external_session_id"] or "")
                conn.execute(
                    "UPDATE delegation_tasks SET external_session_id = ?, dispatch_started_at = 0, updated_at = ? WHERE id = ?",
                    (next_session, ts, task_id),
                )
                conn.commit()
                return self.get_task(task_id) or {}

            next_session = clean_session or str(row["external_session_id"] or "")
            if ok:
                conn.execute(
                    """
                    UPDATE delegation_tasks
                    SET status = 'running',
                        external_session_id = ?,
                        last_error = '',
                        dispatch_started_at = 0,
                        running_started_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (next_session, ts, ts, task_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE delegation_tasks
                    SET status = 'failed',
                        external_session_id = ?,
                        last_error = ?,
                        dispatch_started_at = 0,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (next_session, clean_err or "executor dispatch failed", ts, task_id),
                )
            conn.commit()
        return self.get_task(task_id) or {}

    def cancel_task(
        self,
        task_id: str,
        *,
        reason: str = "用户或人格主动取消",
        now: float | None = None,
    ) -> dict[str, Any]:
        """区分取消排队任务（立即生效）与中止运行中任务（下发中止控制指令给执行器）。"""
        ts = time.time() if now is None else float(now)
        clean_reason = (reason or "已取消").strip()[:300]
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM delegation_tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"unknown task: {task_id}")
            status = str(row["status"] or "")
            if status in ("done", "failed", "cancelled"):
                return {"ok": True, "mode": "already_terminal", "task": self._row_to_task(row)}

            if status in ("queued", "pending_revise"):
                conn.execute(
                    """
                    UPDATE delegation_tasks
                    SET status = 'cancelled',
                        cancel_reason = ?,
                        cancel_requested_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_reason, ts, ts, task_id),
                )
                conn.commit()
                return {"ok": True, "mode": "immediate_queue_cancel", "task": self.get_task(task_id)}

            # dispatching / running / reviewing -> 需要执行器实际中止
            conn.execute(
                """
                UPDATE delegation_tasks
                SET status = 'cancelling',
                    cancel_reason = ?,
                    cancel_requested_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (clean_reason, ts, ts, task_id),
            )
            conn.commit()
        return {"ok": True, "mode": "active_abort_requested", "task": self.get_task(task_id)}

    def mark_cancelled(
        self,
        task_id: str,
        *,
        ok: bool = True,
        detail: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """由执行器/Bridge 确认运行中任务已实际中止后调用。"""
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM delegation_tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"unknown task: {task_id}")
            note = (detail or "").strip()[:500]
            conn.execute(
                """
                UPDATE delegation_tasks
                SET status = 'cancelled',
                    last_error = CASE WHEN ? THEN last_error ELSE ? END,
                    dispatch_started_at = 0,
                    updated_at = ?
                WHERE id = ?
                """,
                (1 if ok else 0, note or "中止确认异常，已强制标记取消", ts, task_id),
            )
            conn.commit()
        return self.get_task(task_id) or {}

    # ── 成果回传、后台多模态验收与返工闭环 ─────────────────────────────────

    def _stage_report_image(self, task_id: str, round_num: int, image_path: str) -> str:
        raw_path = (image_path or "").strip()
        if not raw_path:
            return ""
        src = Path(raw_path)
        if not src.is_file():
            return ""
        suffix = src.suffix.lower()
        if suffix not in ALLOWED_IMAGE_SUFFIXES:
            return ""
        try:
            size = src.stat().st_size
        except OSError:
            return ""
        if size <= 0 or size > MAX_REPORT_IMAGE_BYTES:
            return ""
        dest_dir = self._uploads_dir / "agent-delegation"
        dest_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{task_id}_r{round_num}_{uuid4().hex[:8]}{suffix}"
        dest = dest_dir / filename
        shutil.copy2(src, dest)
        return f"/uploads/agent-delegation/{filename}"

    def receive_report(
        self,
        task_id: str,
        *,
        status: str,
        summary: str,
        image_path: str = "",
        artifact_dir: str = "",
        url: str = "",
        files: list[str] | None = None,
        trigger_review: bool = True,
    ) -> dict[str, Any]:
        task = self.get_task(task_id)
        if not task:
            raise KeyError(f"unknown task: {task_id}")
        if task["status"] in ("done", "cancelled", "cancelling"):
            raise ValueError(f"task {task_id} is already {task['status']}")

        norm_status = "failed" if str(status).strip().lower() == "failed" else "done"
        clean_summary = (summary or "").strip() or ("任务执行失败" if norm_status == "failed" else "执行器已完成")
        round_num = int(task["round_num"] or 1)
        image_url = self._stage_report_image(task_id, round_num, image_path)
        clean_files = [str(f).strip() for f in (files or []) if str(f).strip()][:20]
        report_id = f"rep_{int(time.time() * 1000)}_{uuid4().hex[:6]}"
        now = time.time()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO delegation_reports (
                    id, task_id, round_num, status, summary,
                    image_path, image_url, artifact_dir, url, files_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_id,
                    task_id,
                    round_num,
                    norm_status,
                    clean_summary,
                    str(image_path or "").strip(),
                    image_url,
                    str(artifact_dir or "").strip(),
                    str(url or "").strip(),
                    json.dumps(clean_files, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE delegation_tasks
                SET status = 'reviewing',
                    latest_summary = ?,
                    latest_image_url = ?,
                    latest_artifact_dir = ?,
                    latest_url = ?,
                    latest_files_json = ?,
                    last_error = CASE WHEN ? = 'failed' THEN ? ELSE '' END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    clean_summary,
                    image_url,
                    str(artifact_dir or "").strip(),
                    str(url or "").strip(),
                    json.dumps(clean_files, ensure_ascii=False),
                    norm_status,
                    clean_summary,
                    now,
                    task_id,
                ),
            )
            conn.commit()

        if trigger_review:
            try:
                loop = asyncio.get_running_loop()
                bg = loop.create_task(self._review_and_finalize(task_id, report_id))
                self._review_tasks.add(bg)
                bg.add_done_callback(self._review_tasks.discard)
            except RuntimeError:
                pass

        return {
            "ok": True,
            "task_id": task_id,
            "report_id": report_id,
            "status": "reviewing",
            "image_url": image_url,
        }

    def _build_review_prompt(self, task: dict[str, Any], report: dict[str, Any]) -> str:
        cfg = self.get_config()
        max_revisions = int((cfg.get("limits") or {}).get("max_revisions", 2))
        remaining = max(0, max_revisions - int(task.get("revision_count") or 0))
        files_text = ", ".join(report.get("files") or []) or "无"
        return (
            "你之前委托外部 Agent 执行了一项任务，现在收到了执行结果，请你以自己的身份做后台验收。\n"
            f"任务标题：{task['title']}\n"
            f"任务类型：{task['kind']}\n"
            f"你的原始意图：{task['intent']}\n"
            f"执行状态：{report['status']}\n"
            f"执行摘要：{report['summary']}\n"
            f"产出目录：{report.get('artifact_dir') or task.get('artifact_dir') or '无'}\n"
            f"产出文件：{files_text}\n"
            f"相关链接：{report.get('url') or '无'}\n"
            f"剩余可返工次数：{remaining}\n\n"
            "请只输出一个 JSON 对象，不要附加额外解释：\n"
            '{\n'
            '  "decision": "accept 或 revise",\n'
            '  "revision_notes": "若选择 revise，写清楚需要修改或补足的具体意见；否则留空",\n'
            '  "notify_user": true,\n'
            '  "user_message": "若接受并通知用户，用你平常和用户说话的自然口吻写一句交付话术；否则留空",\n'
            '  "attach_image": true,\n'
            '  "open_on_desktop": false\n'
            '}'
        )

    async def _call_actor_ephemeral(self, actor: str, messages: list[dict[str, Any]]) -> str:
        """以一次性干净会话唤醒对应人格做验收/通知，不硬编码人格名称与模型。"""
        import autonomy
        return await autonomy._call_actor(actor, messages)

    def _require_host_actor(self, task):
        # 队列策略可以收紧准入，但不能替现役宿主授予人格或投递权限。
        key = task.get("actor")
        if self.require_actor(key) != key:
            raise residents.IdentityError()
        return residents.require_actor(key)

    async def _review_with_actor(self, task: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
        self._require_host_actor(task)
        prompt = self._build_review_prompt(task, report)
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    f"你是 {resolve_actor_label(task['actor'])}，正在后台验收你委托外部 Agent 完成的成果。"
                    "请严格返回 JSON。"
                ),
            },
            {"role": "user", "content": prompt},
        ]
        raw = await self._call_actor_ephemeral(str(task["actor"]), messages)
        return _parse_review_verdict(raw)

    async def _deliver_actor_message(
        self,
        task: dict[str, Any],
        content: str,
        *,
        attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        cleaned = (content or "").strip()
        if not cleaned:
            return
        actor = self._require_host_actor(task)
        source_type = str(task.get("source_type") or "private").strip()
        source_id = str(task.get("source_id") or "").strip()

        import autonomy
        if source_type == "chatroom":
            if not source_id:
                raise residents.IdentityError()
            await autonomy._save_autonomy_chatroom_message(
                source_id,
                actor,
                cleaned,
                attachments=attachments or [],
            )
            return
        if source_type != "private":
            raise residents.IdentityError()
        await autonomy._save_private_message(
            actor,
            cleaned,
            attachments=attachments or [],
            auto_tts=True,
        )

    async def _review_and_finalize(self, task_id: str, report_id: str) -> dict[str, Any]:
        task = self.get_task(task_id)
        if not task or task["status"] in ("cancelled", "cancelling"):
            return {"ok": False, "error": "task_cancelled_or_missing"}

        self._require_host_actor(task)
        reports = self.list_reports(task_id)
        report = next((r for r in reports if r["id"] == report_id), reports[-1] if reports else None)
        if not report:
            return {"ok": False, "error": "report_not_found"}

        try:
            verdict = await self._review_with_actor(task, report)
        except residents.IdentityError:
            raise
        except Exception as exc:
            log.warning("Backstage review failed for %s: %s", task_id, exc)
            verdict = {}

        # 再次确认验收期间未被取消
        latest_task = self.get_task(task_id)
        if not latest_task or latest_task["status"] in ("cancelled", "cancelling"):
            return {"ok": False, "error": "task_cancelled_during_review"}
        if self._require_host_actor(latest_task) != task["actor"]:
            raise residents.IdentityError()

        cfg = self.get_config()
        max_revisions = int((cfg.get("limits") or {}).get("max_revisions", 2))
        decision = str(verdict.get("decision") or "accept").strip().lower()
        revision_notes = str(verdict.get("revision_notes") or "").strip()
        revision_count = int(task.get("revision_count") or 0)
        can_revise = revision_count < max_revisions and _is_enabled()

        now = time.time()
        if decision == "revise" and revision_notes and can_revise:
            next_rev = revision_count + 1
            next_round = int(task.get("round_num") or 1) + 1
            with self._connect() as conn:
                conn.execute(
                    "UPDATE delegation_reports SET review_decision = 'revise', review_notes = ? WHERE id = ?",
                    (revision_notes, report_id),
                )
                conn.execute(
                    """
                    UPDATE delegation_tasks
                    SET status = 'pending_revise',
                        revision_count = ?,
                        round_num = ?,
                        latest_revision_notes = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (next_rev, next_round, revision_notes, now, task_id),
                )
                conn.commit()
            return {"ok": True, "decision": "revise", "round_num": next_round}

        report_failed = report.get("status") == "failed"
        final_status = "failed" if report_failed else "done"
        notify_user = True if verdict.get("notify_user") is None else bool(verdict.get("notify_user"))
        user_message = str(verdict.get("user_message") or "").strip()
        if not user_message and notify_user:
            if report_failed:
                user_message = f"刚才委托外部助手处理「{task['title']}」时遇到点问题：{report.get('summary') or '未完成'}。"
            elif task.get("kind") == "surprise":
                user_message = f"给你准备了个小惊喜（「{task['title']}」），记得去看看。"
            else:
                user_message = f"「{task['title']}」已经做好了：{report.get('summary') or '已完成'}。"

        with self._connect() as conn:
            conn.execute(
                "UPDATE delegation_reports SET review_decision = ?, review_notes = ? WHERE id = ?",
                ("failed" if report_failed else "accept", revision_notes, report_id),
            )
            conn.execute(
                "UPDATE delegation_tasks SET status = ?, updated_at = ? WHERE id = ?",
                (final_status, now, task_id),
            )
            conn.commit()

        # 如验收要求在桌面打开作品且当前策略允许，则入队 open_display
        desktop_grants = cfg.get("preauthorized_desktop_actions") or {}
        if (
            not report_failed
            and bool(verdict.get("open_on_desktop"))
            and bool(desktop_grants.get("open_artifact", True))
        ):
            safe_target = resolve_safe_open_target(
                url=str(report.get("url") or ""),
                artifact_dir=str(report.get("artifact_dir") or task.get("artifact_dir") or ""),
                image_path=str(report.get("image_path") or ""),
                artifacts_root=self._artifacts_dir,
            )
            if safe_target:
                self._pending_open_jobs.setdefault(task["executor_id"], []).append({
                    "task_id": task_id,
                    "executor_id": task["executor_id"],
                    "action": "open_display",
                    "title": task["title"],
                    "target": safe_target,
                })

        attachments: list[dict[str, Any]] = []
        attach_img = True if verdict.get("attach_image") is None else bool(verdict.get("attach_image"))
        if attach_img and report.get("image_url"):
            attachments.append({"type": "image", "url": report["image_url"]})

        if notify_user and user_message:
            try:
                await self._deliver_actor_message(task, user_message, attachments=attachments)
            except Exception as exc:
                notify_user = False
                log.warning("Failed to deliver delegation message for %s: %s", task_id, exc)

        return {
            "ok": True,
            "decision": "failed" if report_failed else "accept",
            "status": final_status,
            "notified": notify_user,
        }

    # ── 上下文注入与多样性历史 ──────────────────────────────────────────────

    def recent_context_text(self, actor: str = "", *, hours: float = 6.0, limit: int = 3) -> str:
        since = time.time() - max(0.5, float(hours)) * 3600.0
        with self._connect() as conn:
            if actor:
                rows = conn.execute(
                    """
                    SELECT id, actor, executor_id, kind, title, status, latest_summary
                    FROM delegation_tasks
                    WHERE actor = ? AND updated_at >= ?
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (actor, since, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, actor, executor_id, kind, title, status, latest_summary
                    FROM delegation_tasks
                    WHERE updated_at >= ?
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (since, limit),
                ).fetchall()
        if not rows:
            return ""
        lines = ["近期外部委托任务状态："]
        for r in rows:
            summary = f"（{r['latest_summary'][:80]}）" if r["latest_summary"] else ""
            lines.append(
                f"- [{r['status']}] {r['title']} -> {r['executor_id']}{summary}"
            )
        return "\n".join(lines)

    def recent_history_for_variety(self, *, limit: int = 5) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT title, kind, status FROM delegation_tasks
                WHERE status != 'cancelled'
                ORDER BY created_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [f"{r['title']}（{r['kind']}/{r['status']}）" for r in rows]


agent_delegation_mgr = AgentDelegationManager()


async def process_delegation_commands(
    text: str,
    *,
    sender: str,
    source_type: str = "private",
    source_id: str = "",
    source_msg_id: str = "",
    save_system_message: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    return await agent_delegation_mgr.process_commands(
        text,
        sender=sender,
        source_type=source_type,
        source_id=source_id,
        source_msg_id=source_msg_id,
        save_system_message=save_system_message,
    )
