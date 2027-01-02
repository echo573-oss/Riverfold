"""通用人格测试窗口共享核心（独立实验表、配置快照、工具拦截与流式生成）。

设计边界：
- 本模块不依赖具体人格名称、正式聊天表名、人格文件路径或记忆库实现。
- 具体人格通过 `PersonaAdapter` 薄适配层接入。
- 实验数据全部落入独立表 `persona_lab_*`，与正式聊天及记忆链路物理隔离。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import aiosqlite

import native_working_memory
from active_memory_search import (
    MEMORY_SEARCH_COMMAND_RE,
    continue_memory_search,
    extract_memory_search_requests,
    format_memory_search_context,
    search_actor_memories,
)
from ai_providers import CLI_STATUS_PREFIX, StreamActivity, stream_ai
from config import (
    MODELS,
    SETTINGS,
    iter_visible_models,
    normalize_codex_verbosity,
    resolve_model_key,
)
from context_builder import strip_tool_commands
from database import get_db

# ── 敏感凭据字段过滤（快照与日志绝不保存任何密钥或令牌，不误伤 max_tokens / *_tokens 计数） ──
_CREDENTIAL_KEY_RE = re.compile(
    r"(api[_-]?key|secret|password|passwd|credential|authorization|cookie|private[_-]?key|"
    r"(?:^|_)(?:access|refresh|auth|bearer|id|session|oauth|api)_?token$|^token$)",
    re.IGNORECASE,
)

# ── Provider 能力与工具隔离策略（与 ai_providers.py 实际支持保持一致） ──
_PROVIDER_LAB_POLICY: dict[str, dict[str, Any]] = {
    "codex_cli": {
        "allowed": True,
        "reason": "",
        "isolation_note": "App Server 只读沙盒且进程层已禁用全部工具，支持独立 Base Instructions 与 Verbosity",
        "supports": {
            "base_instructions": True,
            "verbosity": True,
            "reasoning_effort": True,
            "temperature": False,
            "max_tokens": False,
        },
    },
    "antigravity_cli": {
        "allowed": True,
        "reason": "",
        "isolation_note": "已强制 deny 写入/命令/MCP/URL 并拦截原生工具调用",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": True,
            "temperature": False,
            "max_tokens": False,
        },
    },
    "antigravity_acp": {
        "allowed": True,
        "reason": "",
        "isolation_note": "ACP 陪伴权限校验强制 deny 写入/命令/MCP/URL",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": True,
            "temperature": False,
            "max_tokens": False,
        },
    },
    "kiro_acp": {
        "allowed": True,
        "reason": "",
        "isolation_note": "ACP 启动参数显式 tools=[] 且拒绝所有权限请求",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": True,
            "temperature": False,
            "max_tokens": False,
        },
    },
    "vertex": {
        "allowed": True,
        "reason": "",
        "isolation_note": "纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": True,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "gemini": {
        "allowed": True,
        "reason": "",
        "isolation_note": "纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": False,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "siliconflow": {
        "allowed": True,
        "reason": "",
        "isolation_note": "纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": False,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "aipro": {
        "allowed": True,
        "reason": "",
        "isolation_note": "纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": False,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "302.ai": {
        "allowed": True,
        "reason": "",
        "isolation_note": "纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": False,
            "temperature": False,
            "max_tokens": True,
        },
    },
    "custom_openai": {
        "allowed": True,
        "reason": "",
        "isolation_note": "纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": True,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "siwc": {
        "allowed": True,
        "reason": "",
        "isolation_note": "纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": True,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "deepseek": {
        "allowed": True,
        "reason": "",
        "isolation_note": "DeepSeek 官方纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": True,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "minimax": {
        "allowed": True,
        "reason": "",
        "isolation_note": "MiniMax 官方纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": True,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "dtmaas": {
        "allowed": True,
        "reason": "",
        "isolation_note": "蚂蚁数科 DTMaaS 纯 HTTP 推理接口，无本机工具权限",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": False,
            "temperature": True,
            "max_tokens": True,
        },
    },
    "gemini_cli": {
        "allowed": False,
        "reason": "Gemini CLI 缺乏进程级全工具硬禁控参数，暂不在测试窗口开放",
        "isolation_note": "暂不开放",
        "supports": {
            "base_instructions": False,
            "verbosity": False,
            "reasoning_effort": False,
            "temperature": False,
            "max_tokens": False,
        },
    },
}

_VALID_REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_VALID_VERBOSITIES = ("low", "medium", "high")
_VALID_PERSONA_MODES = ("inherit", "replace", "append")
_VALID_MEMORY_RECALL_MODES = ("off", "branch_cutoff", "all")
_VALID_SCENE_TIME_MODES = ("current", "branch_anchor")

# ── 文本协议工具/记忆写入指令拦截正则（测试窗口一律记录并拦截，不执行任何真实副作用） ──
_INTERCEPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "memory_write",
        re.compile(
            r"\[\s*M[\u200b\u200c\u200d\ufeff]*E[\u200b\u200c\u200d\ufeff]*M[\u200b\u200c\u200d\ufeff]*O[\u200b\u200c\u200d\ufeff]*R[\u200b\u200c\u200d\ufeff]*Y\s*[：:]\s*([^\]]+)\]",
            re.IGNORECASE,
        ),
    ),
    ("moment_post", re.compile(r"\[MOMENT:(.+?)(?:\|(true|false))?\]", re.IGNORECASE)),
    ("smart_home", re.compile(r"\[HOME:([^\]]+)\]", re.IGNORECASE)),
    ("toy_control", re.compile(r"\[TOY:(\d|STOP)\]", re.IGNORECASE)),
    ("pet_action", re.compile(r"\[PET:([a-z_\-]+)\]", re.IGNORECASE)),
    ("schedule_alarm", re.compile(r"\[ALARM:([^\]]+)\]", re.IGNORECASE)),
    ("schedule_reminder", re.compile(r"\[REMINDER:([^\]]+)\]", re.IGNORECASE)),
    ("schedule_monitor", re.compile(r"\[MONITOR:([^\]]+)\]", re.IGNORECASE)),
    ("schedule_delete", re.compile(r"\[DEL_SCHEDULE:([^\]]+)\]", re.IGNORECASE)),
    ("schedule_list", re.compile(r"\[LIST_SCHEDULES\]", re.IGNORECASE)),
    ("wish_write", re.compile(r"\[WISH:([^\]]+)\]", re.IGNORECASE)),
    ("selfie_gen", re.compile(r"\[SELFIE:\s*([^\]]+)\]", re.IGNORECASE)),
    ("image_draw", re.compile(r"\[DRAW:\s*([^\]]+)\]", re.IGNORECASE)),
    ("poi_search", re.compile(r"\[POI_SEARCH:([^\]]+)\]", re.IGNORECASE)),
    ("band_vibrate", re.compile(r"\[BAND_VIBRATE:([^\]]+)\]", re.IGNORECASE)),
    ("wallet_transfer", re.compile(r"\[转账[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]")),
    ("activity_check", re.compile(r"\[查看动态:(\d+)\]")),
    ("video_call", re.compile(r"\[视频电话\]")),
    ("mcp_call", re.compile(r"\[MCP:([^\]]+)\]", re.IGNORECASE)),
    ("web_search", re.compile(r"\[SEARCH:([^\]]+)\]", re.IGNORECASE)),
    ("music_play", re.compile(r"\[MUSIC:([^\]]+)\]", re.IGNORECASE)),
    ("memory_search", MEMORY_SEARCH_COMMAND_RE),
    ("future_letter_request", re.compile(r"[\[［【]\s*FUTURE_LETTER_REQUEST\s*[：:]\s*([^\]］】]+)[\]］】]", re.IGNORECASE)),
)
# 支持原生热会话的 CLI / App Server / ACP Provider
_HOT_SESSION_PROVIDERS = frozenset({"codex_cli", "antigravity_cli", "antigravity_acp", "kiro_acp"})
# 外部闭源 Harness 可能自行注入真实当前日期元数据，无法通过小家启动参数彻底关闭
_HARNESS_REAL_DATE_PROVIDERS = frozenset({"antigravity_cli", "antigravity_acp", "kiro_acp"})
_META_TAG_RE = re.compile(r"\s*<meta>.*?</meta>", re.DOTALL)


# ── 适配器协议与注册表 ──
@dataclass
class AdapterContextResult:
    """适配器构建出的单轮模型输入与可观测只读召回结果。"""
    messages: list[dict[str, Any]]
    recalled_memories: list[dict[str, Any]] = field(default_factory=list)
    recalled_raw: list[dict[str, Any]] = field(default_factory=list)
    surfaced_raw: list[dict[str, Any]] = field(default_factory=list)
    recall_keywords: list[str] = field(default_factory=list)
    recall_query: str = ""
    recall_source: str = ""


class PersonaAdapter(ABC):
    """人格测试薄适配层最小接口（仅负责接入各自现有人格配置与只读上下文能力）。"""

    persona_id: str

    @abstractmethod
    def get_display_name(self) -> str:
        """从现行配置动态读取该人格的显示名（禁止硬编码）。"""

    @abstractmethod
    def get_formal_config(self) -> dict[str, Any]:
        """只读读取该人格当前生效的正式配置基线（不含凭据）。"""

    @abstractmethod
    async def build_turn_context(
        self,
        *,
        window: dict[str, Any],
        lab_messages: list[dict[str, Any]],
        user_content: str,
        effective_config: dict[str, Any],
    ) -> AdapterContextResult:
        """构建发往模型的完整消息列表并只读召回该人格有权访问的真实记忆。"""


_ADAPTER_REGISTRY: dict[str, PersonaAdapter] = {}


def register_persona_adapter(adapter: PersonaAdapter) -> None:
    pid = str(adapter.persona_id or "").strip().lower()
    if not pid:
        raise ValueError("persona_id 不能为空")
    _ADAPTER_REGISTRY[pid] = adapter


def get_persona_adapter(persona_id: str) -> PersonaAdapter:
    pid = str(persona_id or "").strip().lower()
    if pid not in _ADAPTER_REGISTRY:
        raise KeyError(f"未注册的人格适配器: {persona_id}")
    return _ADAPTER_REGISTRY[pid]


def list_persona_adapters() -> list[dict[str, Any]]:
    items = []
    for pid, adapter in _ADAPTER_REGISTRY.items():
        formal = sanitize_no_credentials(adapter.get_formal_config())
        items.append({
            "persona_id": pid,
            "display_name": adapter.get_display_name(),
            "formal_config": formal,
        })
    return items


# ── 数据库独立实验表建表与启动恢复 ──
async def ensure_persona_lab_schema(db) -> None:
    """创建人格测试独立实验表（物理隔离，不改动任何正式聊天与记忆表）。"""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS persona_lab_windows (
            id TEXT PRIMARY KEY,
            persona_id TEXT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'idle',
            config_overrides TEXT NOT NULL DEFAULT '{}',
            config_snapshot TEXT NOT NULL DEFAULT '{}',
            auto_chat_config TEXT NOT NULL DEFAULT '{}',
            auto_chat_state TEXT NOT NULL DEFAULT '{}',
            branch_meta TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    try:
        await db.execute("ALTER TABLE persona_lab_windows ADD COLUMN branch_meta TEXT NOT NULL DEFAULT '{}'")
    except Exception:
        pass
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_plab_windows_persona_updated "
        "ON persona_lab_windows(persona_id, updated_at DESC)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS persona_lab_messages (
            id TEXT PRIMARY KEY,
            window_id TEXT NOT NULL,
            role TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'human',
            content TEXT NOT NULL,
            raw_content TEXT,
            blocked_tools TEXT NOT NULL DEFAULT '[]',
            recalled_memories TEXT NOT NULL DEFAULT '[]',
            model_key TEXT,
            reasoning_content TEXT,
            usage_json TEXT,
            created_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_plab_messages_window_created "
        "ON persona_lab_messages(window_id, created_at ASC)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS persona_lab_logs (
            id TEXT PRIMARY KEY,
            window_id TEXT NOT NULL,
            message_id TEXT,
            caller_role TEXT NOT NULL,
            model_key TEXT,
            provider TEXT,
            system_log_id TEXT,
            usage_json TEXT,
            duration_ms INTEGER,
            status TEXT NOT NULL,
            error TEXT,
            created_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_plab_logs_window_created "
        "ON persona_lab_logs(window_id, created_at DESC)"
    )


async def recover_interrupted_lab_windows() -> int:
    """服务启动时将意外中断的 running 实验窗口降级为 paused，避免擅自消耗模型额度。"""
    now = time.time()
    count = 0
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, auto_chat_state FROM persona_lab_windows WHERE status = 'running'"
        )
        rows = await cur.fetchall()
        for row in rows:
            state = _safe_json_loads(row["auto_chat_state"], {})
            state["status"] = "paused"
            state["pause_reason"] = "服务重启已自动暂停，可手动继续"
            state["updated_at"] = now
            await db.execute(
                "UPDATE persona_lab_windows SET status='paused', auto_chat_state=?, updated_at=? WHERE id=?",
                (json.dumps(state, ensure_ascii=False), now, row["id"]),
            )
            count += 1
        if count:
            await db.commit()
    return count


# ── 工具函数：安全 JSON、凭据过滤、Provider 能力解析 ──
def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except Exception:
        return default


def sanitize_no_credentials(data: Any) -> Any:
    """递归移除任何可能包含 API Key / Token / Secret 的键，确保不落入配置快照。"""
    if isinstance(data, dict):
        cleaned = {}
        for k, v in data.items():
            if _CREDENTIAL_KEY_RE.search(str(k)):
                continue
            cleaned[k] = sanitize_no_credentials(v)
        return cleaned
    if isinstance(data, list):
        return [sanitize_no_credentials(item) for item in data]
    return data


def get_model_lab_capabilities(model_key: str) -> dict[str, Any]:
    """基于现行 MODELS 与 ai_providers 能力返回指定模型在测试窗口中的真实支持情况。

    注意：绝不静默把被禁用/未知/已停用模型回退成另一个可用模型。
    """
    raw_key = str(model_key or "").strip()
    if raw_key in MODELS:
        resolved = raw_key
        cfg = MODELS[raw_key]
    else:
        cand = resolve_model_key(raw_key) if raw_key else ""
        # 只有显式规范化（如 AGY 前缀别名）且与输入对应时才接受；拒绝回退成无关默认模型
        if raw_key and cand in MODELS and (cand == raw_key or raw_key.startswith("AGY · ")):
            resolved = cand
            cfg = MODELS[cand]
        else:
            resolved = raw_key
            cfg = None
    if not cfg:
        return {
            "model_key": raw_key,
            "resolved_key": resolved,
            "name": raw_key or "未知模型",
            "provider": "unknown",
            "model_id": "",
            "allowed_in_lab": False,
            "disabled_reason": f"未知模型配置: {raw_key}",
            "isolation_note": "未通过沙盒策略检查",
            "supports": {
                "base_instructions": False,
                "verbosity": False,
                "reasoning_effort": False,
                "temperature": False,
                "max_tokens": False,
            },
        }
    provider = str(cfg.get("provider") or "unknown")
    policy = _PROVIDER_LAB_POLICY.get(provider)
    if policy is None:
        return {
            "model_key": resolved,
            "resolved_key": resolved,
            "name": str(cfg.get("name") or resolved),
            "provider": provider,
            "model_id": str(cfg.get("model") or ""),
            "allowed_in_lab": False,
            "disabled_reason": f"接入方式 {provider} 尚未完成工具隔离审计，暂不在测试窗口开放",
            "isolation_note": "默认拒绝未审计线路",
            "supports": {
                "base_instructions": False,
                "verbosity": False,
                "reasoning_effort": False,
                "temperature": False,
                "max_tokens": False,
            },
        }
    supports = dict(policy["supports"])
    from reasoning_effort import get_model_effort_capability
    effort_capability = get_model_effort_capability(resolved, cfg=cfg)
    supports["reasoning_effort"] = effort_capability["state"] != "unsupported"
    harness_may_inject_real_date = provider in _HARNESS_REAL_DATE_PROVIDERS
    return {
        "model_key": resolved,
        "resolved_key": resolved,
        "name": str(cfg.get("name") or resolved),
        "provider": provider,
        "model_id": str(cfg.get("model") or ""),
        "allowed_in_lab": bool(policy["allowed"]),
        "disabled_reason": str(policy["reason"]),
        "isolation_note": str(policy["isolation_note"]),
        "harness_may_inject_real_date": harness_may_inject_real_date,
        "real_date_warning": (
            f"底层客户端（{provider}）可能自带真实当前日期元数据，原时空模式下无法彻底屏蔽"
            if harness_may_inject_real_date
            else ""
        ),
        "supports": supports,
        "effort_capability": effort_capability,
    }


def list_lab_models() -> list[dict[str, Any]]:
    """列出全部可见模型及其在测试窗口中的可用性与真实参数支持。"""
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key, _cfg in iter_visible_models():
        if key in seen:
            continue
        seen.add(key)
        results.append(get_model_lab_capabilities(key))
    return results


def resolve_effective_config(
    formal_config: dict[str, Any],
    overrides: dict[str, Any] | None = None,
    *,
    persona_id: str = "",
    branch_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """根据正式配置与局部覆盖生成实际生效的配置快照（含被忽略的不支持参数说明）。"""
    formal = sanitize_no_credentials(formal_config or {})
    ov = sanitize_no_credentials(overrides or {})
    bm = branch_meta if isinstance(branch_meta, dict) else {}
    tt_meta = bm.get("time_travel") if isinstance(bm.get("time_travel"), dict) else {}

    # 1. 模型与接入方式
    model_key = str(ov.get("model_key") or formal.get("model_key") or "").strip()
    if not model_key:
        for item in list_lab_models():
            if item["allowed_in_lab"]:
                model_key = item["model_key"]
                break
    caps = get_model_lab_capabilities(model_key)
    if not caps["allowed_in_lab"]:
        raise ValueError(caps["disabled_reason"] or f"模型 {model_key} 暂不可在测试窗口使用")

    supports = caps["supports"]
    ignored_unsupported: dict[str, str] = {}

    # 2. 人设提示词（独立于 Base Instructions 与上下文规则）
    persona_mode = str(ov.get("persona_mode") or "inherit").strip().lower()
    if persona_mode not in _VALID_PERSONA_MODES:
        persona_mode = "inherit"
    formal_persona = str(formal.get("persona_text") or "")
    persona_override_text = str(ov.get("persona_text") or "")
    if persona_mode == "replace":
        effective_persona = persona_override_text
    elif persona_mode == "append" and persona_override_text.strip():
        effective_persona = (
            f"{formal_persona.rstrip()}\n\n{persona_override_text.strip()}"
            if formal_persona.strip()
            else persona_override_text.strip()
        )
    else:
        persona_mode = "inherit"
        effective_persona = formal_persona

    # 3. 独立 Base Instructions（仅 Codex CLI / App Server 支持）
    base_instructions_mode = str(ov.get("base_instructions_mode") or "inherit").strip().lower()
    if base_instructions_mode not in _VALID_PERSONA_MODES:
        base_instructions_mode = "inherit"
    formal_base = str(formal.get("base_instructions") or "")
    base_override_text = str(ov.get("base_instructions") or "")
    effective_base_instructions: str | None = None
    if supports["base_instructions"]:
        if base_instructions_mode == "replace" and base_override_text.strip():
            effective_base_instructions = base_override_text
        elif base_instructions_mode == "append" and base_override_text.strip():
            effective_base_instructions = (
                f"{formal_base.rstrip()}\n\n{base_override_text.strip()}"
                if formal_base.strip()
                else base_override_text.strip()
            )
        else:
            base_instructions_mode = "inherit"
            effective_base_instructions = formal_base
    else:
        if base_instructions_mode != "inherit" or base_override_text.strip():
            ignored_unsupported["base_instructions"] = f"当前接入方式（{caps['provider']}）不支持独立 Base Instructions"
        base_instructions_mode = "unsupported"
        effective_base_instructions = None

    # 4. 推理强度（区分未设置 / 关闭推理 none / 具体档位；绝不对显式不兼容值静默改写）
    from reasoning_effort import normalize_effort_token, validate_effort_for_model

    raw_effort = ov.get("reasoning_effort")
    has_explicit_override = raw_effort is not None and str(raw_effort).strip() != ""
    effective_effort: str | None = None
    effort_warning: str = ""
    if supports["reasoning_effort"]:
        if has_explicit_override:
            eff_res = validate_effort_for_model(model_key, raw_effort, explicit=True)
            if eff_res["error"]:
                # 保留历史/显式配置原值，记录不兼容提示，在发送时显式拦截而非静默改写
                effective_effort = normalize_effort_token(raw_effort)
                effort_warning = eff_res["error"]
            else:
                effective_effort = eff_res["effective_effort"]
        elif raw_effort == "":
            # 显式清空：表示未设置（走模型/上游默认）
            effective_effort = None
        else:
            # 未覆写时继承正式配置或全局默认（隐式来源：若不适用于目标模型则按模型默认处理，不强行塞入不兼容值）
            inherited = formal.get("reasoning_effort") or SETTINGS.get("siwc_reasoning_effort")
            eff_res = validate_effort_for_model(model_key, inherited, explicit=False)
            effective_effort = eff_res["effective_effort"]
    elif has_explicit_override:
        effort_warning = validate_effort_for_model(model_key, raw_effort)["error"] or ""
        ignored_unsupported["reasoning_effort"] = effort_warning

    # 5. Verbosity（仅 Codex）
    raw_verbosity = ov.get("verbosity")
    effective_verbosity: str | None = None
    if supports["verbosity"]:
        effective_verbosity = normalize_codex_verbosity(
            raw_verbosity or formal.get("verbosity") or SETTINGS.get("codex_verbosity")
        )
    elif raw_verbosity not in (None, ""):
        ignored_unsupported["verbosity"] = f"当前接入方式（{caps['provider']}）不支持 Verbosity 设置"

    # 6. Temperature
    raw_temp = ov.get("temperature")
    effective_temp: float | None = None
    if supports["temperature"]:
        if raw_temp not in (None, ""):
            try:
                effective_temp = max(0.0, min(2.0, float(raw_temp)))
            except (TypeError, ValueError):
                raise ValueError("temperature 必须是 0 到 2 之间的数字")
        elif formal.get("temperature") is not None:
            effective_temp = float(formal["temperature"])
    elif raw_temp not in (None, ""):
        ignored_unsupported["temperature"] = f"当前接入方式（{caps['provider']}）不支持 Temperature 参数"

    # 7. Max tokens
    raw_max_tokens = ov.get("max_tokens")
    effective_max_tokens: int | None = None
    if supports["max_tokens"]:
        if raw_max_tokens not in (None, ""):
            try:
                effective_max_tokens = max(64, min(65536, int(raw_max_tokens)))
            except (TypeError, ValueError):
                raise ValueError("max_tokens 必须是 64 到 65536 之间的整数")
        elif formal.get("max_tokens") is not None:
            effective_max_tokens = int(formal["max_tokens"])
    elif raw_max_tokens not in (None, ""):
        ignored_unsupported["max_tokens"] = f"当前接入方式（{caps['provider']}）不支持最大输出长度参数"

    # 8. 场景时间、记忆召回、实时近况、系统能力与跨窗口背景设置（建窗给合理默认值，之后全部允许手动调整）
    raw_tt_mode = str(ov.get("time_travel_mode") or tt_meta.get("mode") or "").strip().lower()
    time_travel_mode = raw_tt_mode if raw_tt_mode in ("original", "lookback") else ""

    scene_anchor_ts: float | None = None
    for raw_anchor in (ov.get("scene_anchor_ts"), tt_meta.get("anchor_ts"), bm.get("source_message_created_at")):
        if raw_anchor not in (None, ""):
            try:
                scene_anchor_ts = float(raw_anchor)
                break
            except (TypeError, ValueError):
                continue

    scene_entered_at: float | None = None
    for raw_entered in (ov.get("scene_entered_at"), tt_meta.get("entered_at"), bm.get("branched_at")):
        if raw_entered not in (None, ""):
            try:
                scene_entered_at = float(raw_entered)
                break
            except (TypeError, ValueError):
                continue

    has_branch_anchor = scene_anchor_ts is not None
    default_historical_timeline = has_branch_anchor and time_travel_mode != "lookback"

    raw_scene_time_mode = str(ov.get("scene_time_mode") or "").strip().lower()
    if raw_scene_time_mode in _VALID_SCENE_TIME_MODES:
        scene_time_mode = raw_scene_time_mode
    else:
        scene_time_mode = "branch_anchor" if default_historical_timeline else "current"
    if scene_time_mode == "branch_anchor" and not has_branch_anchor:
        scene_time_mode = "current"

    raw_recall_mode = str(ov.get("memory_recall_mode") or "").strip().lower()
    if raw_recall_mode in _VALID_MEMORY_RECALL_MODES:
        memory_recall_mode = raw_recall_mode
    elif "include_memory_recall" in ov and ov["include_memory_recall"] is not None:
        memory_recall_mode = "all" if bool(ov["include_memory_recall"]) else "off"
    else:
        memory_recall_mode = "branch_cutoff" if default_historical_timeline else "all"
    if memory_recall_mode == "branch_cutoff" and not has_branch_anchor:
        memory_recall_mode = "all"

    include_memory_recall = memory_recall_mode != "off"
    memory_cutoff_ts = scene_anchor_ts if memory_recall_mode == "branch_cutoff" else None

    include_live_context = (
        bool(ov["include_live_context"])
        if "include_live_context" in ov and ov["include_live_context"] is not None
        else (not default_historical_timeline)
    )
    include_cross_messages = (
        bool(ov["include_cross_messages"])
        if "include_cross_messages" in ov and ov["include_cross_messages"] is not None
        else False
    )
    include_system_capabilities = (
        bool(ov["include_system_capabilities"])
        if "include_system_capabilities" in ov and ov["include_system_capabilities"] is not None
        else False
    )
    raw_limit = ov.get("context_limit")
    if raw_limit not in (None, ""):
        try:
            context_limit = max(4, min(120, int(raw_limit)))
        except (TypeError, ValueError):
            context_limit = int(formal.get("context_limit") or 30)
    else:
        context_limit = int(formal.get("context_limit") or 30)

    # 9. 其他额外上下文指令（区分于人设和 Base Instructions）
    extra_instructions = str(ov.get("extra_instructions") or "").strip()

    # 10. 主动记忆搜索开关（显式关闭时禁用；branch_cutoff 模式下自动按 memory_cutoff_ts 严格截断）
    disable_active_memory_search = bool(ov.get("disable_active_memory_search", False))

    return {
        "snapshot_version": 1,
        "captured_at": time.time(),
        "persona_id": persona_id,
        "model_key": caps["model_key"],
        "model_name": caps["name"],
        "provider": caps["provider"],
        "model_id": caps["model_id"],
        "isolation_note": caps["isolation_note"],
        "harness_may_inject_real_date": bool(caps.get("harness_may_inject_real_date", False)),
        "real_date_warning": str(caps.get("real_date_warning") or ""),
        "supports": supports,
        "effort_capability": caps.get("effort_capability"),
        "effort_warning": effort_warning,
        "persona_mode": persona_mode,
        "persona_text": effective_persona,
        "base_instructions_mode": base_instructions_mode,
        "base_instructions": effective_base_instructions,
        "extra_instructions": extra_instructions,
        "reasoning_effort": effective_effort,
        "verbosity": effective_verbosity,
        "temperature": effective_temp,
        "max_tokens": effective_max_tokens,
        "memory_recall_mode": memory_recall_mode,
        "memory_cutoff_ts": memory_cutoff_ts,
        "include_memory_recall": include_memory_recall,
        "include_live_context": include_live_context,
        "include_cross_messages": include_cross_messages,
        "include_system_capabilities": include_system_capabilities,
        "disable_active_memory_search": disable_active_memory_search,
        "time_travel_mode": time_travel_mode,
        "scene_time_mode": scene_time_mode,
        "scene_anchor_ts": scene_anchor_ts,
        "scene_entered_at": scene_entered_at,
        "context_limit": context_limit,
        "ignored_unsupported": ignored_unsupported,
        "formal_baseline_model_key": str(formal.get("model_key") or ""),
    }


# ── 工具指令拦截 ──
def intercept_lab_tool_commands(
    raw_text: str,
    *,
    allow_future_letter: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """提取并拦截回复中的协议指令（记忆写入、设备控制、发动态等），零副作用执行。

    时空旅行窗口允许 AI 触发 `future_letter_request`（重逢来信），此时标记为 `executed=True`
    并交由外层异步投递到正式「寄往以后」信箱，其余工具依然全部拦截。
    """
    text = str(raw_text or "")
    if not text:
        return "", []
    blocked: list[dict[str, Any]] = []
    cleaned = text
    for kind, pattern in _INTERCEPT_PATTERNS:
        for match in pattern.finditer(text):
            if kind == "future_letter_request" and allow_future_letter:
                blocked.append({
                    "kind": kind,
                    "raw": match.group(0),
                    "hint": str(match.group(1) or "").strip(),
                    "executed": True,
                    "reason": "时空旅行重逢来信已放行，正在后台写入正式信箱",
                })
            else:
                blocked.append({
                    "kind": kind,
                    "raw": match.group(0),
                    "executed": False,
                    "reason": "测试窗口已拦截真实副作用",
                })
        cleaned = pattern.sub("", cleaned)
    cleaned = strip_tool_commands(cleaned)
    cleaned = _META_TAG_RE.sub("", cleaned).strip()
    return cleaned, blocked


# ── Usage 标准化（绝不用 0 替代未知数据） ──
def extract_lab_usage(
    meta: dict[str, Any] | None, *, duration_ms: int | None = None,
    visible_reply_chars: int | None = None,
) -> dict[str, Any]:
    from system_logs import read_usage_metrics

    m = meta or {}
    usage = read_usage_metrics(m)
    if usage["total_tokens"] is None and usage["input_tokens"] is not None and usage["output_tokens"] is not None:
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    return {
        **usage, "duration_ms": duration_ms, "system_log_id": m.get("system_log_id"),
        "visible_reply_chars": visible_reply_chars,
    }


# ── 窗口 / 消息 / 日志 数据操作 ──
def _row_to_window(row: aiosqlite.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "persona_id": row["persona_id"],
        "title": row["title"],
        "status": row["status"],
        "config_overrides": _safe_json_loads(row["config_overrides"], {}),
        "config_snapshot": _safe_json_loads(row["config_snapshot"], {}),
        "auto_chat_config": _safe_json_loads(row["auto_chat_config"], {}),
        "auto_chat_state": _safe_json_loads(row["auto_chat_state"], {}),
        "branch_meta": _safe_json_loads(row["branch_meta"], {}) if "branch_meta" in keys else {},
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_message(row: aiosqlite.Row) -> dict[str, Any]:
    attachments: list[dict[str, Any]] = []
    if row["role"] == "system" and row["source"] == "future_letter_sealed" and row["raw_content"]:
        parsed = _safe_json_loads(row["raw_content"], [])
        if isinstance(parsed, list):
            attachments = [item for item in parsed if isinstance(item, dict)]
    return {
        "id": row["id"],
        "window_id": row["window_id"],
        "role": row["role"],
        "source": row["source"],
        "content": row["content"],
        "raw_content": row["raw_content"],
        "attachments": attachments,
        "blocked_tools": _safe_json_loads(row["blocked_tools"], []),
        "recalled_memories": _safe_json_loads(row["recalled_memories"], []),
        "model_key": row["model_key"],
        "reasoning_content": row["reasoning_content"],
        "usage": _safe_json_loads(row["usage_json"], {}) if row["usage_json"] else None,
        "created_at": row["created_at"],
    }


def _row_to_log(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "window_id": row["window_id"],
        "message_id": row["message_id"],
        "caller_role": row["caller_role"],
        "model_key": row["model_key"],
        "provider": row["provider"],
        "system_log_id": row["system_log_id"],
        "usage": _safe_json_loads(row["usage_json"], {}) if row["usage_json"] else None,
        "duration_ms": row["duration_ms"],
        "status": row["status"],
        "error": row["error"],
        "created_at": row["created_at"],
    }


async def create_lab_window(
    persona_id: str,
    *,
    title: str = "",
    config_overrides: dict[str, Any] | None = None,
    branch_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    adapter = get_persona_adapter(persona_id)
    formal = adapter.get_formal_config()
    clean_overrides = sanitize_no_credentials(config_overrides or {})
    clean_branch_meta = sanitize_no_credentials(branch_meta or {}) if isinstance(branch_meta, dict) else {}
    snapshot = resolve_effective_config(
        formal,
        clean_overrides,
        persona_id=adapter.persona_id,
        branch_meta=clean_branch_meta,
    )

    window_id = f"plab_{uuid.uuid4().hex[:12]}"
    now = time.time()
    display_title = (title or "").strip() or f"测试 · {snapshot['model_name']}"

    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO persona_lab_windows
            (id, persona_id, title, status, config_overrides, config_snapshot, auto_chat_config, auto_chat_state, branch_meta, created_at, updated_at)
            VALUES (?, ?, ?, 'idle', ?, ?, '{}', '{}', ?, ?, ?)
            """,
            (
                window_id,
                adapter.persona_id,
                display_title,
                json.dumps(clean_overrides, ensure_ascii=False),
                json.dumps(snapshot, ensure_ascii=False),
                json.dumps(clean_branch_meta, ensure_ascii=False),
                now,
                now,
            ),
        )
        await db.commit()
    return await get_lab_window(window_id)


async def list_lab_windows(persona_id: str | None = None) -> list[dict[str, Any]]:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if persona_id:
            pid = str(persona_id).strip().lower()
            cur = await db.execute(
                """
                SELECT w.*,
                       (SELECT COUNT(*) FROM persona_lab_messages m WHERE m.window_id = w.id) AS message_count
                FROM persona_lab_windows w
                WHERE w.persona_id = ?
                ORDER BY w.updated_at DESC
                """,
                (pid,),
            )
        else:
            cur = await db.execute(
                """
                SELECT w.*,
                       (SELECT COUNT(*) FROM persona_lab_messages m WHERE m.window_id = w.id) AS message_count
                FROM persona_lab_windows w
                ORDER BY w.updated_at DESC
                """
            )
        rows = await cur.fetchall()
    result = []
    for row in rows:
        item = _row_to_window(row)
        item["message_count"] = int(row["message_count"] or 0)
        result.append(item)
    return result


async def get_lab_window(window_id: str) -> dict[str, Any] | None:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT w.*,
                   (SELECT COUNT(*) FROM persona_lab_messages m WHERE m.window_id = w.id) AS message_count
            FROM persona_lab_windows w
            WHERE w.id = ?
            """,
            (window_id,),
        )
        row = await cur.fetchone()
    if not row:
        return None
    item = _row_to_window(row)
    item["message_count"] = int(row["message_count"] or 0)
    return item


async def update_lab_window_config(
    window_id: str,
    config_overrides: dict[str, Any],
) -> dict[str, Any]:
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    adapter = get_persona_adapter(window["persona_id"])
    # 若仅修改部分字段，则合并覆盖项并重新生成实际生效快照。
    incoming = sanitize_no_credentials(config_overrides or {})
    merged_overrides = {
        **dict(window.get("config_overrides") or {}),
        **incoming,
    }
    if "memory_recall_mode" in incoming and incoming["memory_recall_mode"] in _VALID_MEMORY_RECALL_MODES:
        merged_overrides["include_memory_recall"] = incoming["memory_recall_mode"] != "off"
    elif "include_memory_recall" in incoming and "memory_recall_mode" not in incoming:
        merged_overrides.pop("memory_recall_mode", None)
    formal = adapter.get_formal_config()
    snapshot = resolve_effective_config(
        formal,
        merged_overrides,
        persona_id=window["persona_id"],
        branch_meta=window.get("branch_meta") or {},
    )
    now = time.time()
    async with get_db() as db:
        await db.execute(
            """
            UPDATE persona_lab_windows
            SET config_overrides=?, config_snapshot=?, updated_at=?
            WHERE id=?
            """,
            (
                json.dumps(merged_overrides, ensure_ascii=False),
                json.dumps(snapshot, ensure_ascii=False),
                now,
                window_id,
            ),
        )
        await db.commit()
    native_working_memory.clear("lab", f"{window_id}:candidate_model")
    return await get_lab_window(window_id)


async def update_lab_window_branch_meta(
    window_id: str,
    updater,
) -> dict[str, Any]:
    """安全更新测试/时空旅行窗口的 branch_meta 元数据（零表结构变更）。"""
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    current_meta = dict(window.get("branch_meta") or {})
    next_meta = updater(current_meta) if callable(updater) else dict(updater or {})
    clean_meta = sanitize_no_credentials(next_meta if isinstance(next_meta, dict) else current_meta)
    now = time.time()
    async with get_db() as db:
        await db.execute(
            "UPDATE persona_lab_windows SET branch_meta=?, updated_at=? WHERE id=?",
            (json.dumps(clean_meta, ensure_ascii=False), now, window_id),
        )
        await db.commit()
    return await get_lab_window(window_id)


async def rename_lab_window(window_id: str, title: str) -> dict[str, Any]:
    clean_title = (title or "").strip()
    if not clean_title:
        raise ValueError("窗口名称不能为空")
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    now = time.time()
    async with get_db() as db:
        await db.execute(
            "UPDATE persona_lab_windows SET title=?, updated_at=? WHERE id=?",
            (clean_title[:80], now, window_id),
        )
        await db.commit()
    return await get_lab_window(window_id)


async def clone_lab_window(
    window_id: str,
    *,
    title: str = "",
    config_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """复制指定测试窗口的配置创建新空测试窗口（不复制聊天记录）。"""
    source = await get_lab_window(window_id)
    if not source:
        raise KeyError(f"来源测试窗口不存在: {window_id}")
    merged_overrides = {
        **dict(source.get("config_overrides") or {}),
        **sanitize_no_credentials(config_overrides or {}),
    }
    # 若原窗口快照保存了生效配置（如旧的正式配置快照），默认继承其模型与关键参数
    src_snap = source.get("config_snapshot") or {}
    if "model_key" not in merged_overrides and src_snap.get("model_key"):
        merged_overrides["model_key"] = src_snap["model_key"]
    new_title = (title or "").strip() or f"{source['title']}（副本）"
    return await create_lab_window(
        source["persona_id"],
        title=new_title,
        config_overrides=merged_overrides,
    )


async def delete_lab_window(window_id: str) -> bool:
    cancel_lab_generation(window_id)
    native_working_memory.clear("lab", f"{window_id}:candidate_model")
    async with get_db() as db:
        cur = await db.execute("DELETE FROM persona_lab_windows WHERE id=?", (window_id,))
        await db.execute("DELETE FROM persona_lab_messages WHERE window_id=?", (window_id,))
        await db.execute("DELETE FROM persona_lab_logs WHERE window_id=?", (window_id,))
        await db.commit()
        return cur.rowcount > 0


async def list_lab_messages(window_id: str, *, offset: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
    """默认取最新一页；显式 offset 仍从最早消息起算，返回顺序始终为正序。"""
    limit = max(1, min(500, int(limit)))
    order = "created_at DESC, rowid DESC" if offset is None else "created_at ASC, rowid ASC"
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            f"SELECT * FROM persona_lab_messages WHERE window_id = ? ORDER BY {order} LIMIT ? OFFSET ?",
            (window_id, limit, max(0, int(offset or 0))),
        )
        rows = await cur.fetchall()
        if offset is None:
            rows.reverse()
        # 在窗口消息的权限范围内，按消息 ID 一次取齐对应调用。
        messages = [_row_to_message(r) for r in rows]
        older = [m for m in messages if m["role"] == "assistant" and
                 "visible_reply_chars" not in (m.get("usage") or {})]
        if older:
            placeholders = ",".join("?" for _ in older)
            cur = await db.execute(
                f"SELECT * FROM persona_lab_logs WHERE window_id = ? AND message_id IN ({placeholders})",
                (window_id, *(m["id"] for m in older)),
            )
            call_rows = await cur.fetchall()
    if older:
        calls = [_row_to_log(row) for row in call_rows]
        await _hydrate_lab_log_usage(calls, {m["id"]: m for m in older})
        by_message: dict[str, list[dict]] = {}
        for call in calls:
            by_message.setdefault(call["message_id"], []).append(call["usage"])
        for msg in older:
            use = dict(msg["usage"] or {})
            if usages := by_message.get(msg["id"]):
                historic_total = use.get("total_tokens")
                use.update(_merge_lab_usages(usages))
                if historic_total is not None:
                    use["total_tokens"] = historic_total
            use["visible_reply_chars"] = _lab_visible_chars(msg["content"])
            msg["usage"] = use
    return messages


async def save_lab_message(
    window_id: str,
    *,
    role: str,
    source: str,
    content: str,
    raw_content: str | None = None,
    blocked_tools: list[dict[str, Any]] | None = None,
    recalled_memories: list[dict[str, Any]] | None = None,
    model_key: str | None = None,
    reasoning_content: str | None = None,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    msg_id = f"plm_{uuid.uuid4().hex[:12]}"
    now = time.time()
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO persona_lab_messages
            (id, window_id, role, source, content, raw_content, blocked_tools, recalled_memories, model_key, reasoning_content, usage_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg_id,
                window_id,
                role,
                source,
                content,
                raw_content,
                json.dumps(blocked_tools or [], ensure_ascii=False),
                json.dumps(recalled_memories or [], ensure_ascii=False),
                model_key,
                reasoning_content,
                json.dumps(usage, ensure_ascii=False) if usage is not None else None,
                now,
            ),
        )
        await db.execute(
            "UPDATE persona_lab_windows SET updated_at=? WHERE id=?",
            (now, window_id),
        )
        await db.commit()
    return {
        "id": msg_id,
        "window_id": window_id,
        "role": role,
        "source": source,
        "content": content,
        "raw_content": raw_content,
        "blocked_tools": blocked_tools or [],
        "recalled_memories": recalled_memories or [],
        "model_key": model_key,
        "reasoning_content": reasoning_content,
        "usage": usage,
        "created_at": now,
    }


async def seed_lab_branch_snapshot_messages(
    window_id: str,
    snapshot_messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """将固定分支前情快照批量写入实验消息表（source='branch_snapshot'，与后续实验对话严格隔离）。"""
    if not snapshot_messages:
        return []
    now = time.time()
    total = len(snapshot_messages)
    inserted: list[dict[str, Any]] = []
    async with get_db() as db:
        for idx, item in enumerate(snapshot_messages):
            role = "assistant" if item.get("role") == "assistant" else "user"
            content = str(item.get("content") or "")
            raw_ts = item.get("created_at")
            try:
                ts = float(raw_ts) if raw_ts is not None else now
            except (TypeError, ValueError):
                ts = now
            # 确保快照时间严格早于当前新建窗口时刻，避免时钟漂移导致排序错位
            max_ts = now - 0.001 * (total - idx)
            created_at = min(ts, max_ts)
            msg_id = f"plm_{uuid.uuid4().hex[:12]}"
            await db.execute(
                """
                INSERT INTO persona_lab_messages
                (id, window_id, role, source, content, raw_content, blocked_tools, recalled_memories, model_key, reasoning_content, usage_json, created_at)
                VALUES (?, ?, ?, 'branch_snapshot', ?, NULL, '[]', '[]', NULL, NULL, NULL, ?)
                """,
                (msg_id, window_id, role, content, created_at),
            )
            inserted.append({
                "id": msg_id,
                "window_id": window_id,
                "role": role,
                "source": "branch_snapshot",
                "content": content,
                "raw_content": None,
                "blocked_tools": [],
                "recalled_memories": [],
                "model_key": None,
                "reasoning_content": None,
                "usage": None,
                "created_at": created_at,
            })
        await db.execute(
            "UPDATE persona_lab_windows SET updated_at=? WHERE id=?",
            (now, window_id),
        )
        await db.commit()
    return inserted


async def record_lab_call_log(
    window_id: str,
    *,
    message_id: str | None,
    caller_role: str,
    model_key: str,
    provider: str,
    system_log_id: str | None,
    usage: dict[str, Any] | None,
    duration_ms: int | None,
    status: str,
    error: str | None = None,
) -> dict[str, Any]:
    log_id = f"pll_{uuid.uuid4().hex[:12]}"
    now = time.time()
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO persona_lab_logs
            (id, window_id, message_id, caller_role, model_key, provider, system_log_id, usage_json, duration_ms, status, error, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                log_id,
                window_id,
                message_id,
                caller_role,
                model_key,
                provider,
                system_log_id,
                json.dumps(usage, ensure_ascii=False) if usage is not None else None,
                duration_ms,
                status,
                error,
                now,
            ),
        )
        await db.commit()
    return {
        "id": log_id,
        "window_id": window_id,
        "message_id": message_id,
        "caller_role": caller_role,
        "model_key": model_key,
        "provider": provider,
        "system_log_id": system_log_id,
        "usage": usage,
        "duration_ms": duration_ms,
        "status": status,
        "error": error,
        "created_at": now,
    }


def _lab_visible_chars(text: str) -> int:
    return 0 if text == "（模型仅输出了被拦截的工具请求，已阻止执行）" else len(text)


async def _hydrate_lab_log_usage(logs: list[dict], messages: dict[str, dict]) -> None:
    from system_logs import read_logged_usage, read_usage_metrics

    older = [entry for entry in logs if "visible_reply_chars" not in (entry.get("usage") or {})]
    raw = await asyncio.to_thread(read_logged_usage, {
        entry["system_log_id"] for entry in older if entry["system_log_id"]
    }) if older else {}
    for entry in older:
        usage = dict(entry.get("usage") or {})
        historic = raw.get(entry["system_log_id"])
        message = messages.get(entry["message_id"]) or {}
        if historic:
            normalized = read_usage_metrics(
                {**historic, "reasoning_content": message.get("reasoning_content")},
                legacy_provider=entry["provider"],
            )
            # 不改写既有总 Token 口径，也不拿其他回合补这个回合的空值。
            for key, value in normalized.items():
                if usage.get(key) is None:
                    usage[key] = value
            if entry["provider"] == "antigravity_acp" and normalized["input_tokens"] is None and normalized["uncached_input_tokens"] is not None:
                usage.update(input_tokens=None, cached_tokens=None, cache_hit=None)
            if normalized["reasoning_tokens_status"] != "missing":
                usage.update(reasoning_tokens=normalized["reasoning_tokens"],
                             reasoning_tokens_status=normalized["reasoning_tokens_status"])
            elif entry["provider"] == "codex_cli" and usage.get("reasoning_tokens") == 0:
                usage.update(reasoning_tokens=None, reasoning_tokens_status="missing")
        if "reasoning_tokens_status" not in usage:
            usage["reasoning_tokens_status"] = "measured" if usage.get("reasoning_tokens") is not None else "missing"
        if usage.get("uncached_input_tokens") is None:
            usage["uncached_input_tokens"] = read_usage_metrics(usage)["uncached_input_tokens"]
        entry["usage"] = usage


async def list_lab_logs(window_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(300, int(limit)))
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT l.*, m.reasoning_content AS message_reasoning_content,
                CASE WHEN l.id = (
                    SELECT terminal.id FROM persona_lab_logs terminal
                    WHERE terminal.window_id = l.window_id AND terminal.message_id = l.message_id
                        AND terminal.status = 'ok'
                    ORDER BY terminal.created_at DESC, terminal.rowid DESC LIMIT 1
                ) THEN length(m.content) END AS visible_chars,
                m.content = '（模型仅输出了被拦截的工具请求，已阻止执行）' AS only_tool_notice
            FROM persona_lab_logs l LEFT JOIN persona_lab_messages m
                ON m.id = l.message_id AND m.window_id = l.window_id
            WHERE l.window_id = ?
            ORDER BY l.created_at DESC, l.rowid DESC
            LIMIT ?
            """,
            (window_id, limit),
        )
        rows = await cur.fetchall()
    logs = [_row_to_log(r) for r in rows]
    await _hydrate_lab_log_usage(logs, {
        r["message_id"]: {"reasoning_content": r["message_reasoning_content"]} for r in rows if r["message_id"]
    })
    for entry, row in zip(logs, rows, strict=True):
        if "visible_reply_chars" not in entry["usage"] and row["visible_chars"] is not None:
            entry["usage"]["visible_reply_chars"] = 0 if row["only_tool_notice"] else row["visible_chars"]
    return logs


async def get_window_usage_summary(window_id: str) -> dict[str, Any]:
    """沿用最近 300 条调用口径；只在可配对的样本上计算缓存命中率。"""
    logs = await list_lab_logs(window_id, limit=300)
    buckets: dict[str, dict[str, Any]] = {}
    for role in ("candidate_model", "auto_agent"):
        role_logs = [entry for entry in logs if entry["caller_role"] == role]
        usages = [entry["usage"] or {} for entry in role_logs]
        measurable_cache = [
            u for u in usages if u.get("input_tokens") is not None
            and u.get("cached_tokens") is not None and u["cached_tokens"] <= u["input_tokens"]
        ]
        cache_input = sum(u["input_tokens"] for u in measurable_cache)
        count_hits = sum(u.get("cache_hit") is True for u in usages)
        count_known = sum(type(u.get("cache_hit")) is bool for u in usages)
        measured = [u for u in usages if u.get("reasoning_tokens_status") == "measured"]
        buckets[role] = {
            "calls": len(role_logs),
            "error_calls": sum(1 for entry in role_logs if entry["status"] == "error"),
            "cancelled_calls": sum(1 for entry in role_logs if entry["status"] == "cancelled"),
            **{key: _sum_known(usages, key) for key in (
                "input_tokens", "output_tokens", "cached_tokens", "uncached_input_tokens", "visible_reply_chars"
            )},
            "cache_hit_calls": count_hits if count_known else None,
            "cache_known_calls": count_known,
            "cache_hit_rate": round(100 * sum(u["cached_tokens"] for u in measurable_cache) / cache_input, 2)
                if cache_input else None,
            "reasoning_tokens": _sum_known(measured, "reasoning_tokens"),
            "reasoning_tokens_measured_calls": len(measured),
            "reasoning_tokens_unreliable_calls": sum(u.get("reasoning_tokens_status") == "unreliable_merged" for u in usages),
            "reasoning_tokens_missing_calls": sum(u.get("reasoning_tokens_status", "missing") == "missing" for u in usages),
            "total_duration_ms": _sum_known(role_logs, "duration_ms"),
        }
    return buckets


# ── 单窗口生成锁与取消控制（窗口间完全隔离） ──
_window_locks: dict[str, asyncio.Lock] = {}
_active_cancel_events: dict[str, asyncio.Event] = {}


def get_window_lock(window_id: str) -> asyncio.Lock:
    lock = _window_locks.get(window_id)
    if lock is None:
        lock = asyncio.Lock()
        _window_locks[window_id] = lock
    return lock


def is_lab_generating(window_id: str) -> bool:
    return window_id in _active_cancel_events


def cancel_lab_generation(window_id: str) -> bool:
    ev = _active_cancel_events.get(window_id)
    if ev is not None:
        ev.set()
        return True
    return False


def _build_provider_call_args(
    window: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    caller_role: str = "candidate_model",
) -> tuple[str, dict[str, Any], float | None, int | None]:
    """根据生效快照构造调用 stream_ai 的参数与强隔离 meta。

    - 支持原生热会话的 CLI / App Server / ACP：优先复用现有热会话机制，
      按 (persona_id, window_id, caller_role) 分配独立隔离的 _lab_session_key。
    - 普通 HTTP API：通过独立 _turn_id + _lab_window_id 复用通用 native_working_memory 滚动保留机制。
    """
    model_key = str(snapshot.get("model_key") or "")
    caps = get_model_lab_capabilities(model_key)
    if not caps["allowed_in_lab"]:
        raise ValueError(caps["disabled_reason"] or f"模型 {model_key} 不可在测试窗口使用")

    supports = caps["supports"]
    provider = caps["provider"]
    lab_session_key = f"plab:{window['persona_id']}:{window['id']}:{caller_role}"
    meta: dict[str, Any] = {
        "_sandbox_no_tools": True,
        "_source": f"persona_lab:{window['persona_id']}:{window['id']}:{caller_role}",
        "_lab_window_id": window["id"],
        "_lab_persona_id": window["persona_id"],
        "_lab_caller_role": caller_role,
        "_turn_id": f"plabt_{uuid.uuid4().hex[:12]}",
    }
    if provider in _HOT_SESSION_PROVIDERS:
        # 复用原生热会话机制，每个实验窗口与调用角色完全独立，绝不与正式主聊天串线
        meta["_lab_session_key"] = lab_session_key
    else:
        meta["_ephemeral_session"] = False
    if not snapshot.get("include_system_capabilities", False):
        # 关闭系统能力时切换为隔离陪伴开发指令，避免 Codex 提示模型已授权使用【系统能力】块
        meta["_isolated_companion"] = True
    if snapshot.get("effort_warning"):
        raise ValueError(str(snapshot["effort_warning"]))
    if supports["reasoning_effort"]:
        if snapshot.get("reasoning_effort"):
            meta["reasoning_effort"] = snapshot["reasoning_effort"]
        else:
            # 显式留空表示未设置（走上游默认），不让下游回退读取全局 siwc_reasoning_effort
            meta["_reasoning_effort_unset"] = True
    if supports["verbosity"] and snapshot.get("verbosity"):
        meta["model_verbosity"] = snapshot["verbosity"]
    if (
        supports["base_instructions"]
        and snapshot.get("base_instructions_mode") in ("replace", "append")
        and snapshot.get("base_instructions")
    ):
        meta["_codex_base_instructions_override"] = str(snapshot["base_instructions"])

    temperature = snapshot.get("temperature") if supports["temperature"] else None
    max_tokens = snapshot.get("max_tokens") if supports["max_tokens"] else None
    return caps["model_key"], meta, temperature, max_tokens


def lab_dialogue(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只保留对话双方的发言，界面轻提示不占用对话条数。"""
    return [m for m in (messages or ()) if m.get("role") in ("user", "assistant")]


def _lab_timeline_for_working_memory(lab_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": m.get("id"),
            "sender": "assistant" if m.get("role") == "assistant" else "user",
            "content": m.get("content", ""),
        }
        for m in lab_dialogue(lab_messages)
    ]


def _sum_known(entries: list[dict], key: str) -> int | None:
    vals = [item[key] for item in entries if item.get(key) is not None]
    return sum(vals) if vals else None


def _merge_lab_usages(usages: list[dict[str, Any]]) -> dict[str, Any]:
    """合并同一对话回合内的用量；无法得到完整推理数时不伪造合计。"""
    valid = [u for u in usages if isinstance(u, dict)]
    if not valid:
        return extract_lab_usage(None)
    if len(valid) == 1:
        return dict(valid[0])

    totals = {k: _sum_known(valid, k) for k in (
        "input_tokens", "output_tokens", "total_tokens", "cached_tokens", "duration_ms"
    )}
    if totals["total_tokens"] is None and totals["input_tokens"] is not None and totals["output_tokens"] is not None:
        totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"]
    hits = [u.get("cache_hit") for u in valid if u.get("cache_hit") is not None]
    statuses = [u.get("reasoning_tokens_status") for u in valid]
    reasoning_status = "measured" if all(s == "measured" for s in statuses) else (
        "unreliable_merged" if "unreliable_merged" in statuses else "missing"
    )
    log_ids = [u["system_log_id"] for u in valid if u.get("system_log_id")]
    return {
        **totals,
        "cache_hit": any(hits) if hits else None,
        "uncached_input_tokens": _sum_known(valid, "uncached_input_tokens")
            if all(u.get("uncached_input_tokens") is not None for u in valid) else None,
        "reasoning_tokens": _sum_known(valid, "reasoning_tokens") if reasoning_status == "measured" else None,
        "reasoning_tokens_status": reasoning_status,
        "visible_reply_chars": _sum_known(valid, "visible_reply_chars"),
        "system_log_id": log_ids[-1] if log_ids else None,
        "call_count": len(valid),
    }


async def _await_with_cancel(coro, *, cancel_event: asyncio.Event, timeout: float):
    """等待异步操作，同时响应 cancel_event 立即中止。"""
    if cancel_event.is_set():
        coro.close()
        raise asyncio.CancelledError()
    work_task = asyncio.create_task(coro)
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait(
            {work_task, cancel_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done:
            work_task.cancel()
            try:
                await work_task
            except BaseException:
                pass
            raise asyncio.CancelledError()
        if work_task in done:
            return work_task.result()
        work_task.cancel()
        try:
            await work_task
        except BaseException:
            pass
        raise asyncio.TimeoutError()
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
            try:
                await cancel_task
            except BaseException:
                pass


def lab_memory_recall(
    window: dict[str, Any] | None,
    effective_config: dict[str, Any] | None,
) -> tuple[bool, float | None]:
    cfg = effective_config or {}
    mode = cfg.get("memory_recall_mode")
    if not mode:
        return bool(cfg.get("include_memory_recall", True)), None
    if mode != "branch_cutoff":
        return mode == "all", None
    bm = (window or {}).get("branch_meta") or {}
    tt = bm.get("time_travel") if isinstance(bm, dict) else None
    for raw in (
        cfg.get("memory_cutoff_ts"),
        cfg.get("scene_anchor_ts"),
        tt.get("anchor_ts") if isinstance(tt, dict) else None,
        bm.get("source_message_created_at") if isinstance(bm, dict) else None,
    ):
        if raw not in (None, ""):
            try:
                return True, float(raw)
            except (TypeError, ValueError):
                continue
    # 缺失历史锚点时不允许退化为全库搜索。
    return False, None


async def _run_readonly_memory_search_followup(
    *,
    window: dict[str, Any],
    snapshot: dict[str, Any],
    base_messages: list[dict[str, Any]],
    first_raw_text: str,
    original_question: str,
    model_key: str,
    base_meta: dict[str, Any],
    temperature: float | None,
    max_tokens: int | None,
    cancel_event: asyncio.Event,
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]], bool]:
    """在测试窗口内执行受控的只读主动记忆搜索与二次回复（复用正式聊天机制，零写入副作用）。

    返回 (final_text, search_trace_entries, followup_call_records, was_cancelled)。
    """
    recall_enabled, cutoff_ts = lab_memory_recall(window, snapshot)
    if not recall_enabled or snapshot.get("disable_active_memory_search"):
        return None, [], [], False

    _, requests = extract_memory_search_requests(first_raw_text)
    if not requests:
        return None, [], [], False

    actor = str(window["persona_id"]).strip().lower()
    if actor not in ("aion", "connor"):
        return None, [], [], False

    if cancel_event.is_set():
        return None, [], [], True

    search_now = None
    if cutoff_ts is not None:
        from datetime import datetime
        search_now = datetime.fromtimestamp(cutoff_ts).astimezone()

    search_trace_entries: list[dict[str, Any]] = []
    followup_calls: list[dict[str, Any]] = []
    try:
        search_kwargs: dict[str, Any] = {"study_audience": (actor,)}
        if cutoff_ts is not None:
            search_kwargs["max_ts"] = cutoff_ts
            search_kwargs["now"] = search_now
        results = await _await_with_cancel(
            search_actor_memories(actor, requests, **search_kwargs),
            cancel_event=cancel_event,
            timeout=30.0,
        )
        search_context = format_memory_search_context(results, original_question)
        for req in requests:
            search_trace_entries.append({
                "id": None,
                "store": "active_memory_search",
                "type": "search_request",
                "content": f"[主动搜索] {req.query}" + (f" | open={req.source_id}" if req.source_id else ""),
                "score": None,
                "importance": None,
                "source_start_ts": None,
                "source_end_ts": None,
                "evidence_summary": f"命中 {len(results)} 条证据",
            })
        for r in results[:6]:
            search_trace_entries.append({
                "id": r.memory_id,
                "store": f"active_memory_search:{r.store}",
                "type": "history" if r.raw.get("history") else "memory",
                "content": r.content,
                "score": round(float(r.score), 4) if r.score is not None else None,
                "importance": None,
                "source_start_ts": r.occurred_at or None,
                "source_end_ts": r.occurred_end or None,
                "evidence_summary": "；".join(r.sources[:2]) if r.sources else "",
            })
    except asyncio.CancelledError:
        return None, search_trace_entries, followup_calls, True
    except Exception as exc:
        search_context = f"本轮主动记忆搜索失败（{type(exc).__name__}）；不要补造细节，按已知内容如实回答。"

    followup_messages = list(base_messages) + [
        {"role": "assistant", "content": first_raw_text},
        {"role": "user", "content": search_context},
    ]

    async def _generate_followup(msgs: list[dict[str, Any]]) -> str:
        if cancel_event.is_set():
            raise asyncio.CancelledError()
        # 严格遵守红线 #3：工具二次回复走一次性干净进程（带 _parent_log_id），绝不污染热会话与工作记忆
        followup_meta = {
            k: v for k, v in base_meta.items()
            if k not in (
                "_lab_session_key",
                "_working_memory_env",
                "prompt_tokens",
                "input_tokens",
                "completion_tokens",
                "output_tokens",
                "total_tokens",
                "cached_tokens",
                "cached_input_tokens",
                "uncached_input_tokens",
                "reasoning_tokens",
                "cache_read_input_tokens",
                "prompt_cache_hit_tokens",
                "cache_hit",
                "reasoning_content",
                "system_log_id",
                "raw",
                "provider_error",
            )
        }
        followup_meta["_ephemeral_session"] = True
        followup_meta["_parent_log_id"] = base_meta.get("system_log_id") or base_meta.get("_turn_id") or "plab_search"

        f_started = time.monotonic()
        parts: list[str] = []
        f_status = "ok"
        f_error: str | None = None
        try:
            async for chunk in stream_ai(
                msgs,
                model_key,
                meta=followup_meta,
                temperature=temperature,
                max_tokens=max_tokens,
                cancel_event=cancel_event,
                include_device_context=False,
            ):
                if cancel_event.is_set():
                    f_status = "cancelled"
                    break
                if isinstance(chunk, StreamActivity):
                    continue
                if isinstance(chunk, str) and chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                if chunk:
                    parts.append(str(chunk))
            if cancel_event.is_set():
                f_status = "cancelled"
        except asyncio.CancelledError:
            f_status = "cancelled"
            raise
        except Exception as exc:
            f_status = "error"
            f_error = str(exc)
            raise
        finally:
            f_duration_ms = round((time.monotonic() - f_started) * 1000)
            f_text = "".join(parts)
            if f_status == "ok" and f_text.startswith("[") and "错误]" in f_text[:24]:
                f_status = "error"
                f_error = f_text
            f_usage = extract_lab_usage(followup_meta, duration_ms=f_duration_ms)
            followup_calls.append({
                "model_key": model_key,
                "provider": str(snapshot.get("provider") or ""),
                "system_log_id": followup_meta.get("system_log_id"),
                "usage": f_usage,
                "duration_ms": f_duration_ms,
                "status": f_status,
                "error": f_error,
                "reasoning_content": str(followup_meta.get("reasoning_content") or "").strip() or None,
            })

        if f_status == "cancelled" or cancel_event.is_set():
            raise asyncio.CancelledError()
        return "".join(parts)

    try:
        cont_kwargs: dict[str, Any] = {"study_audience": (actor,)}
        if cutoff_ts is not None:
            cont_kwargs["max_ts"] = cutoff_ts
            cont_kwargs["now"] = search_now
        final_text = await continue_memory_search(
            actor,
            followup_messages,
            _generate_followup,
            original_question,
            **cont_kwargs,
        )
        if cancel_event.is_set():
            return None, search_trace_entries, followup_calls, True
        return final_text, search_trace_entries, followup_calls, False
    except asyncio.CancelledError:
        return None, search_trace_entries, followup_calls, True


async def run_lab_turn_stream(
    window_id: str,
    content: str,
    *,
    source: str = "human",
    save_user_message: bool = True,
    external_cancel_event: asyncio.Event | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """执行一轮测试对话并流式产出事件（绝不写入正式聊天表或正式记忆库）。"""
    clean_content = str(content or "").strip()
    if save_user_message and not clean_content:
        raise ValueError("消息内容不能为空")

    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")

    snapshot = dict(window.get("config_snapshot") or {})
    adapter = get_persona_adapter(window["persona_id"])
    model_key, call_meta, temperature, max_tokens = _build_provider_call_args(window, snapshot)

    lock = get_window_lock(window_id)
    async with lock:
        cancel_event = external_cancel_event or asyncio.Event()
        _active_cancel_events[window_id] = cancel_event
        user_msg = None
        started = time.monotonic()
        first_duration_ms: int | None = None
        raw_parts: list[str] = []
        status = "ok"
        error_text: str | None = None
        ctx_result = AdapterContextResult(messages=[])
        search_trace_entries: list[dict[str, Any]] = []
        followup_calls: list[dict[str, Any]] = []
        raw_full = ""
        first_call_status = "ok"
        first_call_error: str | None = None

        try:
            if save_user_message:
                user_msg = await save_lab_message(
                    window_id,
                    role="user",
                    source=source,
                    content=clean_content,
                )
                yield {"type": "user_message", "message": user_msg}

            all_msgs = await list_lab_messages(window_id, limit=300)
            query_text = clean_content
            if not query_text:
                for m in reversed(all_msgs):
                    if m["role"] == "user":
                        query_text = m["content"]
                        break

            ctx_result = await adapter.build_turn_context(
                window=window,
                lab_messages=all_msgs,
                user_content=query_text,
                effective_config=snapshot,
            )

            # 复用通用召回记忆滚动保留机制（对普通 API 生效，测试窗口独立命名空间，绝不碰正式状态）
            native_working_memory.begin(
                call_meta,
                model_key,
                _lab_timeline_for_working_memory(all_msgs),
                ctx_result.recalled_raw,
                ctx_result.surfaced_raw,
            )

            if ctx_result.recalled_memories:
                yield {
                    "type": "recall",
                    "recalled_memories": ctx_result.recalled_memories,
                    "recall_keywords": ctx_result.recall_keywords,
                    "recall_query": ctx_result.recall_query,
                }

            async for chunk in stream_ai(
                ctx_result.messages,
                model_key,
                meta=call_meta,
                temperature=temperature,
                max_tokens=max_tokens,
                cancel_event=cancel_event,
                include_device_context=False,
            ):
                if cancel_event.is_set():
                    status = "cancelled"
                    break
                if isinstance(chunk, StreamActivity):
                    yield {"type": "activity"}
                    continue
                if isinstance(chunk, str) and chunk.startswith(CLI_STATUS_PREFIX):
                    yield {"type": "status", "text": chunk[len(CLI_STATUS_PREFIX):]}
                    continue
                text_chunk = str(chunk or "")
                if not text_chunk:
                    continue
                raw_parts.append(text_chunk)
                yield {"type": "chunk", "content": text_chunk}

            if cancel_event.is_set():
                status = "cancelled"
            first_duration_ms = round((time.monotonic() - started) * 1000)
            raw_full = "".join(raw_parts)
            first_call_status = status
            if first_call_status == "ok" and raw_full.startswith("[") and "错误]" in raw_full[:24]:
                first_call_status = "error"
                first_call_error = raw_full
                status = "error"
                error_text = raw_full

            # 主动记忆搜索及二次回复全程保持在 _active_cancel_events 保护期内，随时响应停止/取消/人工接管
            if status == "ok" and raw_full and not cancel_event.is_set():
                followup_text, search_trace_entries, followup_calls, followup_cancelled = (
                    await _run_readonly_memory_search_followup(
                        window=window,
                        snapshot=snapshot,
                        base_messages=ctx_result.messages,
                        first_raw_text=raw_full,
                        original_question=query_text,
                        model_key=model_key,
                        base_meta=call_meta,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        cancel_event=cancel_event,
                    )
                )
                if followup_cancelled or cancel_event.is_set():
                    status = "cancelled"
                elif followup_text is not None:
                    raw_full = followup_text
                    yield {"type": "status", "text": "已按只读记忆检索结果完成补充回复"}
        except asyncio.CancelledError:
            status = "cancelled"
            if first_duration_ms is None:
                first_duration_ms = round((time.monotonic() - started) * 1000)
                first_call_status = "cancelled"
        except Exception as exc:
            status = "error"
            error_text = str(exc)
            if first_duration_ms is None:
                first_duration_ms = round((time.monotonic() - started) * 1000)
                first_call_status = "error"
                first_call_error = error_text
        finally:
            if _active_cancel_events.get(window_id) is cancel_event:
                _active_cancel_events.pop(window_id, None)

        if status == "ok" and raw_full.startswith("[") and "错误]" in raw_full[:24]:
            status = "error"
            error_text = raw_full

        first_usage = extract_lab_usage(call_meta, duration_ms=first_duration_ms)
        combined_usage = _merge_lab_usages([first_usage, *(fc["usage"] for fc in followup_calls)])
        is_time_travel = bool((window.get("branch_meta") or {}).get("time_travel"))
        visible_text, blocked_tools = intercept_lab_tool_commands(
            raw_full, allow_future_letter=is_time_travel
        )
        chars = len(visible_text) if status == "ok" else None
        combined_usage["visible_reply_chars"] = chars
        # 二次回复取代首轮可见正文；调用行只给实际呈现的回复计字符。
        for call in followup_calls:
            call["usage"]["visible_reply_chars"] = 0 if call["status"] == "ok" else None
        if followup_calls and status == "ok" and followup_text is not None:
            first_usage["visible_reply_chars"] = 0
            followup_calls[-1]["usage"]["visible_reply_chars"] = chars
        else:
            first_usage["visible_reply_chars"] = chars
        # 时空旅行窗口放行 AI 主动发起的「重逢来信」（后台独立写信，不写入正式记忆库）
        if status == "ok" and is_time_travel:
            letter_req = next(
                (b for b in blocked_tools if b.get("kind") == "future_letter_request" and b.get("executed")),
                None,
            )
            if letter_req:
                try:
                    from future_letters.aionshome_adapter import trigger_time_travel_reunion_letter

                    await trigger_time_travel_reunion_letter(
                        window_id,
                        prompt_hint=str(letter_req.get("hint") or ""),
                        auto_run=True,
                        background=True,
                    )
                    yield {"type": "status", "text": "已收到重逢来信灵感，正在后台写信并存入「寄往以后」信箱"}
                except Exception as exc:
                    letter_req["executed"] = False
                    letter_req["reason"] = f"重逢来信触发失败：{exc}"

        reasoning_parts = []
        if str(call_meta.get("reasoning_content") or "").strip():
            reasoning_parts.append(str(call_meta["reasoning_content"]).strip())
        for fc in followup_calls:
            if fc.get("reasoning_content"):
                reasoning_parts.append(fc["reasoning_content"])
        reasoning_content = "\n\n".join(reasoning_parts) or None
        all_recalled_records = list(ctx_result.recalled_memories) + search_trace_entries

        assistant_msg = None
        if status != "cancelled" and (visible_text or blocked_tools or status == "ok"):
            save_content = visible_text or ("（模型仅输出了被拦截的工具请求，已阻止执行）" if blocked_tools else "")
            if save_content:
                assistant_msg = await save_lab_message(
                    window_id,
                    role="assistant",
                    source="candidate_model",
                    content=save_content,
                    raw_content=raw_full if raw_full != save_content else None,
                    blocked_tools=blocked_tools,
                    recalled_memories=all_recalled_records,
                    model_key=model_key,
                    reasoning_content=reasoning_content,
                    usage=combined_usage,
                )
                if status == "ok":
                    call_meta["_msg_id"] = assistant_msg["id"]
                    native_working_memory.commit(call_meta, save_content)

        # 首轮 1 条 + 每次主动搜索补充回复各 1 条，零漏计、零重复统计
        msg_id = assistant_msg["id"] if assistant_msg else None
        log_record = await record_lab_call_log(
            window_id,
            message_id=msg_id,
            caller_role="candidate_model",
            model_key=model_key,
            provider=str(snapshot.get("provider") or ""),
            system_log_id=call_meta.get("system_log_id"),
            usage=first_usage,
            duration_ms=first_duration_ms,
            status=first_call_status,
            error=first_call_error,
        )
        for fc in followup_calls:
            await record_lab_call_log(
                window_id,
                message_id=msg_id,
                caller_role="candidate_model",
                model_key=fc["model_key"],
                provider=fc["provider"],
                system_log_id=fc["system_log_id"],
                usage=fc["usage"],
                duration_ms=fc["duration_ms"],
                status=fc["status"],
                error=fc["error"],
            )

        yield {
            "type": "done",
            "status": status,
            "error": error_text,
            "message": assistant_msg,
            "blocked_tools": blocked_tools,
            "recalled_memories": all_recalled_records,
            "usage": combined_usage,
            "log": log_record,
        }


async def regenerate_lab_last_turn_stream(window_id: str) -> AsyncIterator[dict[str, Any]]:
    """删除最后一条候选模型回复并基于最后一条用户消息重新生成。"""
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    native_working_memory.clear("lab", f"{window_id}:candidate_model")
    msgs = await list_lab_messages(window_id, limit=300)
    if not msgs:
        raise ValueError("当前测试窗口还没有消息")

    # 删除尾部连续的候选模型回复，保留最后一条用户消息且绝不删除冻结的分支快照消息或系统轻提示
    to_delete = []
    for m in reversed(msgs):
        if m.get("role") == "system":
            continue
        if m["role"] == "assistant" and m.get("source") != "branch_snapshot":
            to_delete.append(m["id"])
        else:
            break
    if to_delete:
        async with get_db() as db:
            placeholders = ",".join("?" for _ in to_delete)
            await db.execute(
                f"DELETE FROM persona_lab_messages WHERE window_id=? AND id IN ({placeholders})",
                (window_id, *to_delete),
            )
            await db.commit()

    remaining = await list_lab_messages(window_id, limit=300)
    last_user = next((m for m in reversed(remaining) if m["role"] == "user"), None)
    if not last_user:
        raise ValueError("没有可用于重新生成的用户消息")

    async for event in run_lab_turn_stream(
        window_id,
        last_user["content"],
        source=last_user["source"],
        save_user_message=False,
    ):
        yield event


async def reply_pending_lab_turn_stream(window_id: str) -> AsyncIterator[dict[str, Any]]:
    """对末尾已存在的待回复用户消息（如从用户消息分支而来）直接生成候选模型回复，不重复写入用户消息。"""
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    msgs = await list_lab_messages(window_id, limit=300)
    dialogue_msgs = lab_dialogue(msgs)
    if not dialogue_msgs or dialogue_msgs[-1]["role"] != "user":
        raise ValueError("当前测试窗口末尾没有待回答的用户消息")
    last_user = dialogue_msgs[-1]
    async for event in run_lab_turn_stream(
        window_id,
        last_user["content"],
        source=last_user["source"],
        save_user_message=False,
    ):
        yield event


_pending_reply_tasks: dict[str, asyncio.Task] = {}


def trigger_lab_pending_reply_background(window_id: str) -> bool:
    """在后台触发末尾待回复用户消息的生成（用于维修室 Agent 批量建窗等非流式调用）。"""
    existing = _pending_reply_tasks.get(window_id)
    if existing is not None and not existing.done():
        return False

    async def _runner() -> None:
        try:
            async for _ in reply_pending_lab_turn_stream(window_id):
                pass
        except Exception:
            pass
        finally:
            if _pending_reply_tasks.get(window_id) is asyncio.current_task():
                _pending_reply_tasks.pop(window_id, None)

    _pending_reply_tasks[window_id] = asyncio.create_task(_runner())
    return True
