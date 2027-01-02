"""统一模型推理档位能力解析、校验与协议转换（单一权威来源）。

核心原则：
1. 动态能力声明优先于静态定义；细化到具体 (provider, model_id)。
2. 明确区分三态：supported（已知支持）、unsupported（已知不支持）、unknown（能力未知）。
3. 明确区分三种值语义：None/""（未设置，走上游默认）、"none"（关闭推理）、具体推理档位。
4. 禁止对显式用户/窗口配置做未经告知的静默升档、降档或回退。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from codex_chat_profile import read_codex_model_effort_spec

# ── 语义分类与展示标签 ──────────────────────────────────────────

# Codex 目录中明确属于非对话性质（自动任务委派 / 长时间持续运行）的档位，按语义过滤而非写死档位数量上限。
NON_CHAT_CODEX_EFFORT_REASONS: dict[str, str] = {
    "ultra": "自动任务委派模式，不适用于纯陪伴聊天",
    "persistent": "长任务持续运行模式，不适用于纯陪伴聊天",
}

# 能力未知线路（如 custom_openai / siwc）提供给用户手动选择的常规档位，不宣称模型实际支持。
UNKNOWN_CONFIGURABLE_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
UNKNOWN_CONFIGURABLE_EFFORTS_WITH_NONE: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh", "max")

EFFORT_LABELS: dict[str, str] = {
    "": "未设置（默认）",
    "none": "关闭推理",
    "minimal": "极低",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "更高",
    "max": "最高",
}

# 仅作为动态目录缺失时的已知静态兜底（绝不覆盖动态声明）
_STATIC_CODEX_KNOWN_MODELS: dict[str, tuple[tuple[str, ...], str]] = {
    "gpt-6.3-astra": (("low", "medium", "high", "xhigh", "max"), "low"),
    "gpt-6.2-astra": (("low", "medium", "high", "xhigh", "max"), "low"),
    "gpt-6.2-sol": (("low", "medium", "high", "xhigh", "max"), "low"),
    "gpt-6.1-terra": (("low", "medium", "high", "xhigh", "max"), "low"),
    "gpt-6.1-sol": (("low", "medium", "high", "xhigh", "max"), "low"),
    "gpt-6-astra": (("low", "medium", "high", "xhigh", "max"), "low"),
    "gpt-6-sol": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gpt-5.6-sol": (("low", "medium", "high", "xhigh", "max"), "low"),
    "gpt-5.6-luna": (("low", "medium", "high", "xhigh", "max"), "medium"),
}

_STATIC_KIRO_MODEL_EFFORTS: dict[str, tuple[tuple[str, ...], str]] = {
    "kimi-k3": (("low", "high", "max"), "high"),
    "claude-opus-5.5": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gpt-5.6-sol": (("low", "medium", "high", "xhigh", "max"), "medium"),
}

_STATIC_AGY_MODEL_EFFORTS: dict[str, tuple[tuple[str, ...], str]] = {
    "claude-opus-5-5": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gemini-4-neon": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gemini-4-carbon": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gemini-4-argon": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gemini-4-hydrogen": (("low", "medium", "high", "xhigh", "max"), "medium"),
    "gemini-3.8-flash": (("low", "medium", "high", "xhigh", "max"), "medium"),
}

_KNOWN_UNSUPPORTED_PROVIDERS = frozenset({
    "dtmaas",
    "gemini",
    "siliconflow",
    "aipro",
    "gemini_cli",
})

# 已知支持推理强度的合法词集合（用于全局设置层做基础语法清洗，动态目录新档位在具体模型校验时自动放行）
KNOWN_EFFORT_TOKENS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


def normalize_effort_token(value: Any) -> str | None:
    """将原始输入归一化为小写档位字符串；None / 空串 / 'default' / 'auto' 统一视作未设置（None）。"""
    if value is None:
        return None
    raw = str(value).strip().lower()
    if not raw or raw in ("default", "auto"):
        return None
    return raw


def _default_codex_paths(codex_home: Path | None = None) -> tuple[Path | None, Path | None]:
    chat_home = Path(codex_home) if codex_home else None
    if chat_home is None:
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            chat_home = Path(local_app) / "AionsHome" / "codex-chat"
        else:
            chat_home = Path.home() / ".aionshome" / "codex-chat"
    src_root = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    return chat_home, src_root / "models_cache.json"


def _make_capability(
    *,
    state: str,
    source: str,
    supported_efforts: list[str],
    configurable_efforts: list[str],
    default_effort: str | None = None,
    allow_unset: bool = True,
    filtered_non_chat_efforts: list[str] | None = None,
    note: str = "",
) -> dict[str, Any]:
    return {
        "state": state,  # "supported" | "unsupported" | "unknown"
        "source": source,  # "dynamic" | "static" | "unknown"
        "supported_efforts": list(supported_efforts),
        "configurable_efforts": list(configurable_efforts),
        "default_effort": default_effort,
        "allow_unset": bool(allow_unset and state != "unsupported"),
        "supports_none": "none" in supported_efforts,
        "filtered_non_chat_efforts": list(filtered_non_chat_efforts or ()),
        "note": note,
        "labels": {lvl: EFFORT_LABELS.get(lvl, lvl) for lvl in configurable_efforts},
    }


def _resolve_codex_capability(
    model_id: str,
    *,
    codex_home: Path | None = None,
    source_cache: Path | None = None,
) -> dict[str, Any]:
    chat_home, default_src = _default_codex_paths(codex_home)
    cache_src = source_cache if source_cache is not None else default_src
    spec = read_codex_model_effort_spec(model_id, chat_home=chat_home, source_cache=cache_src)
    if spec and spec.get("levels"):
        supported: list[str] = []
        filtered: list[str] = []
        for item in spec["levels"]:
            eff = item["effort"]
            desc = item.get("description", "").lower()
            if eff in NON_CHAT_CODEX_EFFORT_REASONS or "delegation" in desc or "long-running tasks" in desc:
                if eff not in filtered:
                    filtered.append(eff)
                continue
            if eff and eff not in supported:
                supported.append(eff)
        default_lvl = spec.get("default_level")
        if default_lvl and default_lvl not in supported:
            default_lvl = supported[0] if supported else None
        note = ""
        if filtered:
            note = f"已按聊天场景语义过滤非对话档位：{'、'.join(filtered)}"
        return _make_capability(
            state="supported" if supported else "unsupported",
            source="dynamic",
            supported_efforts=supported,
            configurable_efforts=supported,
            default_effort=default_lvl,
            filtered_non_chat_efforts=filtered,
            note=note,
        )

    slug = str(model_id or "").strip().lower()
    if slug in _STATIC_CODEX_KNOWN_MODELS:
        levels, default_lvl = _STATIC_CODEX_KNOWN_MODELS[slug]
        return _make_capability(
            state="supported",
            source="static",
            supported_efforts=list(levels),
            configurable_efforts=list(levels),
            default_effort=default_lvl,
            note="未找到本地 Codex 模型目录缓存，暂用已知静态声明",
        )
    return _make_capability(
        state="unknown",
        source="unknown",
        supported_efforts=[],
        configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS),
        default_effort=None,
        note="未获取到该 Codex 模型的动态能力声明，手动档位是否生效以上游为准",
    )


def get_model_effort_capability(
    model_key: str | None,
    *,
    cfg: dict[str, Any] | None = None,
    codex_home: Path | None = None,
    source_cache: Path | None = None,
) -> dict[str, Any]:
    """按具体模型与接入线路解析推理档位能力（单一权威入口）。"""
    from config import MODELS, get_key, normalize_antigravity_base_model, resolve_model_key

    resolved_key = resolve_model_key(model_key) if model_key else ""
    model_cfg = cfg if isinstance(cfg, dict) else (MODELS.get(resolved_key) if resolved_key else None)
    if not isinstance(model_cfg, dict):
        return _make_capability(
            state="unknown",
            source="unknown",
            supported_efforts=[],
            configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS),
            default_effort=None,
            note="未知模型配置，无法确认推理档位支持情况",
        )

    provider = str(model_cfg.get("provider") or "").strip().lower()
    model_id = str(model_cfg.get("model") or "").strip()
    model_id_lower = model_id.lower()

    if provider in _KNOWN_UNSUPPORTED_PROVIDERS:
        return _make_capability(
            state="unsupported",
            source="static",
            supported_efforts=[],
            configurable_efforts=[],
            default_effort=None,
            allow_unset=False,
            note=f"当前线路（{provider}）不支持推理强度设置",
        )

    if provider == "codex_cli":
        return _resolve_codex_capability(model_id, codex_home=codex_home, source_cache=source_cache)

    if provider == "deepseek":
        direct_key = bool(get_key("deepseek"))
        minimax_key = bool(get_key("minimax"))
        if model_id_lower in ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4.1-flash"):
            if not direct_key and minimax_key:
                levels = ["low", "medium", "high", "xhigh", "max"]
                return _make_capability(
                    state="supported",
                    source="static",
                    supported_efforts=levels,
                    configurable_efforts=levels,
                    default_effort="medium",
                    note="当前未配独立 DeepSeek Key，复用 MiniMax Token Plan 路由",
                )
            levels = ["none", "low", "high", "max"]
            return _make_capability(
                state="supported",
                source="static",
                supported_efforts=levels,
                configurable_efforts=levels,
                default_effort="high",
                note="DeepSeek V4.1 Flash 支持关闭推理（none）及 low / high / max",
            )
        return _make_capability(
            state="unknown",
            source="unknown",
            supported_efforts=[],
            configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS_WITH_NONE),
            default_effort=None,
            note="该 DeepSeek 模型未维护具体档位声明，手动档位以上游为准",
        )

    if provider == "minimax":
        if model_id_lower in ("minimax-m4",):
            levels = ["low", "medium", "high", "xhigh", "max"]
            return _make_capability(
                state="supported",
                source="static",
                supported_efforts=levels,
                configurable_efforts=levels,
                default_effort="medium",
                note="MiniMax M4 始终开启自适应思考，不支持关闭推理（none）",
            )
        return _make_capability(
            state="unknown",
            source="unknown",
            supported_efforts=[],
            configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS),
            default_effort=None,
            note="该 MiniMax 模型未维护具体档位声明，手动档位以上游为准",
        )

    if provider == "vertex":
        if model_id_lower.startswith("gemini-"):
            levels = ["low", "medium", "high"]
            return _make_capability(
                state="supported",
                source="static",
                supported_efforts=levels,
                configurable_efforts=levels,
                default_effort="medium",
                note="Vertex Gemini thinkingLevel 支持 low / medium / high（协议发送时转为大写）",
            )
        return _make_capability(
            state="unknown",
            source="unknown",
            supported_efforts=[],
            configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS),
            default_effort=None,
            note="该 Vertex 模型未维护具体档位声明，手动档位以上游为准",
        )

    if provider == "302.ai":
        if model_cfg.get("adaptive"):
            levels = ["low", "medium", "high", "xhigh", "max"]
            return _make_capability(
                state="supported",
                source="static",
                supported_efforts=levels,
                configurable_efforts=levels,
                default_effort="high",
                note="302.AI 原生 Adaptive Thinking 支持 low / medium / high / xhigh / max",
            )
        return _make_capability(
            state="unsupported",
            source="static",
            supported_efforts=[],
            configurable_efforts=[],
            default_effort=None,
            allow_unset=False,
            note="该 302.AI 模型未启用自适应思考档位",
        )

    if provider == "kiro_acp":
        if model_id_lower in _STATIC_KIRO_MODEL_EFFORTS:
            levels, default_lvl = _STATIC_KIRO_MODEL_EFFORTS[model_id_lower]
            return _make_capability(
                state="supported",
                source="static",
                supported_efforts=list(levels),
                configurable_efforts=list(levels),
                default_effort=default_lvl,
                note="连接 Kiro ACP 后仍以实时会话返回的 effortLevel 选项为准",
            )
        return _make_capability(
            state="unknown",
            source="unknown",
            supported_efforts=[],
            configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS),
            default_effort=None,
            note="未连接 Kiro ACP 前无法确认该模型档位，连接后按上游实时选项校验",
        )

    if provider in ("antigravity_acp", "antigravity_cli"):
        base_slug = normalize_antigravity_base_model(model_id).lower()
        if base_slug in _STATIC_AGY_MODEL_EFFORTS:
            levels, default_lvl = _STATIC_AGY_MODEL_EFFORTS[base_slug]
            return _make_capability(
                state="supported",
                source="static",
                supported_efforts=list(levels),
                configurable_efforts=list(levels),
                default_effort=default_lvl,
                note="连接 AGY ACP 后仍以实时会话返回的 thought_level 选项为准",
            )
        return _make_capability(
            state="unknown",
            source="unknown",
            supported_efforts=[],
            configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS),
            default_effort=None,
            note="未获取到该 AGY 模型的明确档位声明，手动档位以上游实时校验为准",
        )

    if provider == "custom_openai":
        if model_cfg.get("use_default_reasoning_effort") is True:
            return _make_capability(
                state="unsupported",
                source="static",
                supported_efforts=[],
                configurable_efforts=[],
                default_effort=None,
                allow_unset=False,
                note="当前自定义路由已设为「按中转站默认不发送推理档位」",
            )
        return _make_capability(
            state="unknown",
            source="unknown",
            supported_efforts=[],
            configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS_WITH_NONE),
            default_effort=None,
            note="自定义线路无法获取上游能力声明，手动档位是否生效以上游实际支持为准",
        )

    if provider == "siwc":
        return _make_capability(
            state="unknown",
            source="unknown",
            supported_efforts=[],
            configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS),
            default_effort=None,
            note="SIWC 线路无法动态获取模型能力声明，手动档位是否生效以上游实际支持为准",
        )

    return _make_capability(
        state="unknown",
        source="unknown",
        supported_efforts=[],
        configurable_efforts=list(UNKNOWN_CONFIGURABLE_EFFORTS),
        default_effort=None,
        note=f"线路 {provider or 'unknown'} 未声明推理档位能力",
    )


def format_supported_efforts(efforts: list[str]) -> str:
    return "、".join(efforts) if efforts else "无"


def validate_effort_for_model(
    model_key: str | None,
    raw_effort: Any,
    *,
    explicit: bool = True,
    cfg: dict[str, Any] | None = None,
    codex_home: Path | None = None,
    source_cache: Path | None = None,
) -> dict[str, Any]:
    """校验并解析本次请求应使用的推理档位，绝不对显式配置静默降档或回退。

    返回字段：
    - requested_effort: str | None（用户/调用方请求的规范化档位；None 表示未设置）
    - effective_effort: str | None（实际应发送的档位；None 表示不发送或走上游默认）
    - error: str | None（显式配置不兼容时返回可读错误，调用方应中止发送）
    - note: str | None（日志说明，如隐式全局默认跳过或能力未知提示）
    - capability: dict（对应模型的能力声明）
    """
    cap = get_model_effort_capability(model_key, cfg=cfg, codex_home=codex_home, source_cache=source_cache)
    requested = normalize_effort_token(raw_effort)
    state = cap["state"]
    label = str(model_key or (cfg or {}).get("model") or "当前模型")

    if requested is None:
        return {
            "requested_effort": None,
            "effective_effort": None,
            "error": None,
            "note": None,
            "capability": cap,
        }

    if state == "unsupported":
        note = cap.get("note") or "当前模型不支持推理强度设置"
        return {
            "requested_effort": requested,
            "effective_effort": None,
            "error": f"{note}（已保留原档位「{requested}」，可切回原模型或清除设置）" if explicit else None,
            "note": None if explicit else note,
            "capability": cap,
        }

    if state == "unknown":
        return {
            "requested_effort": requested,
            "effective_effort": requested,
            "error": None,
            "note": cap.get("note") or "能力未知线路，已按请求原样透传（是否生效以上游为准）",
            "capability": cap,
        }

    # state == "supported"
    supported = cap["supported_efforts"]
    if requested in supported:
        return {
            "requested_effort": requested,
            "effective_effort": requested,
            "error": None,
            "note": None,
            "capability": cap,
        }

    if explicit:
        return {
            "requested_effort": requested,
            "effective_effort": None,
            "error": (
                f"模型「{label}」不支持推理档位「{requested}」，"
                f"实际支持：{format_supported_efforts(supported)}（已保留原配置未自动改写，请切换档位后重试）"
            ),
            "note": None,
            "capability": cap,
        }

    # 隐式全局默认（如后台任务或未单独配置窗口沿用了全局 siwc_reasoning_effort）不适用于该模型时，
    # 不强发不兼容档位，回退为未指定（由模型走自身默认），并记录日志说明，避免破坏后台任务或次级入口。
    return {
        "requested_effort": None,
        "effective_effort": cap.get("default_effort"),
        "error": None,
        "note": (
            f"未单独配置本调用档位，全局默认「{requested}」不在该模型支持范围内，"
            + (f"已改按模型默认档位 {cap['default_effort']} 发送" if cap.get("default_effort") else "已按未设置（上游默认）发送")
        ),
        "capability": cap,
    }
