"""Agent 委托权限策略、配置持久化与破坏性操作防护。

设计原则：
- 充分授权自主工作，只对可能造成重大、不可逆损失的操作设置硬保护。
- 支持用户自由切换权限档位（safe_creative / desktop_surprise / open_workspace）并随时撤销。
- 结合实际目标路径、影响范围和执行后果判断高危操作，不只做命令字符串匹配。
"""

from __future__ import annotations

import residents

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any

from config import DATA_DIR, DB_PATH


BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent

TIER_SAFE_CREATIVE = "safe_creative"
TIER_DESKTOP_SURPRISE = "desktop_surprise"
TIER_OPEN_WORKSPACE = "open_workspace"

PERMISSION_TIERS: dict[str, dict[str, Any]] = {
    TIER_SAFE_CREATIVE: {
        "label": "安全创作（默认）",
        "description": "允许在独立作品目录内读写文件、生成图文/网页/小游戏/研究整理，并回传成果。",
        "capabilities": ["creative", "image", "research", "multimedia", "web_browse"],
        "desktop_reversible": False,
        "allow_broad_workspace": False,
    },
    TIER_DESKTOP_SURPRISE: {
        "label": "桌面惊喜预授权",
        "description": "在安全创作基础上，预授权可逆桌面操作（换壁纸并备份原图、系统通知、声音播放、便签/画图留痕、打开作品等），不抢占当前窗口与键鼠。",
        "capabilities": ["creative", "image", "research", "multimedia", "web_browse", "desktop_surprise"],
        "desktop_reversible": True,
        "allow_broad_workspace": False,
    },
    TIER_OPEN_WORKSPACE: {
        "label": "开放自主工作",
        "description": "允许日常文件读写、代码执行、安装依赖、浏览器操作、桌面操作与多媒体创作自主执行；仍保留对重大不可逆破坏操作的硬保护。",
        "capabilities": [
            "creative", "image", "research", "multimedia",
            "web_browse", "desktop_surprise", "coding", "file_ops", "packages",
        ],
        "desktop_reversible": True,
        "allow_broad_workspace": True,
    },
}

# 高危不可逆操作的动作类型
HIGH_RISK_ACTIONS = frozenset({
    "format_disk",
    "wipe_directory",
    "drop_database",
    "overwrite_backup",
    "send_external",
    "payment",
    "modify_aionshome_core",
})

# 用于从命令文本辅助提取破坏意图的模式（仅作信号之一，需结合实际目标路径与范围判断）
_RECURSIVE_DELETE_PATTERNS = (
    re.compile(r"\brm\s+[^\n]*-[a-z]*r[a-z]*f|\brm\s+[^\n]*-[a-z]*f[a-z]*r", re.IGNORECASE),
    re.compile(r"\bremove-item\b[^\n]*-recurse[^\n]*-force|\bremove-item\b[^\n]*-force[^\n]*-recurse", re.IGNORECASE),
    re.compile(r"\bdel\s+/[sqf]+|\brd\s+/s\s+/q|\brmdir\s+/s\s+/q", re.IGNORECASE),
    re.compile(r"\bshutil\.rmtree\s*\(", re.IGNORECASE),
)
_FORMAT_OR_WIPE_PATTERNS = (
    re.compile(r"\b(format|diskpart|mkfs|dd\s+if=)\b", re.IGNORECASE),
    re.compile(r"\b(clear-disk|wipe|cipher\s+/w)\b", re.IGNORECASE),
)
_DB_DESTRUCTIVE_PATTERNS = (
    re.compile(r"\b(drop\s+table|drop\s+database|truncate\s+table)\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str = ""
    requires_explicit_approval: bool = False
    risk_level: str = "low"  # low | medium | high | critical
    matched_zones: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "requires_explicit_approval": self.requires_explicit_approval,
            "risk_level": self.risk_level,
            "matched_zones": list(self.matched_zones),
        }


def default_policy_config() -> dict[str, Any]:
    return {
        "permission_tier": TIER_SAFE_CREATIVE,
        # 独立预授权的可逆桌面能力（即便在 safe_creative 档也可单独开启，无需逐次确认，随时可撤销）
        "preauthorized_desktop_actions": {
            "wallpaper": False,
            "notification": False,
            "audio_playback": False,
            "open_artifact": True,
            "non_intrusive_only": True,
        },
        # 需单独授权的高敏动作（默认关闭）
        "explicit_grants": {
            "send_external": False,
            "payment": False,
            "modify_aionshome_core": False,
        },
        # 按人格自定义覆盖：{ actor_id: { "enabled": bool, "allowed_executors": [...], "allowed_capabilities": [...], "daily_limit": int } }
        "actor_policies": {},
        # 按执行器自定义覆盖：{ executor_id: { "enabled": bool, "permission_tier": str, "allowed_capabilities": [...] } }
        "executor_policies": {},
        # 频率与预算限制
        "limits": {
            "daily_limit_per_actor": 12,
            "autonomy_daily_limit_per_actor": 2,
            "max_revisions": 2,
            "task_timeout_seconds": 900,
            "dedup_window_seconds": 120,
        },
        # 额外保护路径（用户可自行补充）
        "extra_protected_paths": [],
    }


def merge_policy_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    base = default_policy_config()
    if not isinstance(raw, dict):
        return base

    tier = str(raw.get("permission_tier") or base["permission_tier"]).strip()
    if tier in PERMISSION_TIERS:
        base["permission_tier"] = tier

    for dict_key in ("preauthorized_desktop_actions", "explicit_grants"):
        incoming = raw.get(dict_key)
        if isinstance(incoming, dict):
            for k in base[dict_key]:
                if k in incoming:
                    base[dict_key][k] = bool(incoming[k])

    incoming_limits = raw.get("limits")
    if isinstance(incoming_limits, dict):
        bounds = {
            "daily_limit_per_actor": (1, 200),
            "autonomy_daily_limit_per_actor": (0, 50),
            "max_revisions": (0, 5),
            "task_timeout_seconds": (60, 7200),
            "dedup_window_seconds": (0, 3600),
        }
        for k, (lo, hi) in bounds.items():
            if k in incoming_limits:
                try:
                    val = int(incoming_limits[k])
                    base["limits"][k] = max(lo, min(hi, val))
                except (TypeError, ValueError):
                    pass

    for map_key in ("actor_policies", "executor_policies"):
        incoming_map = raw.get(map_key)
        if isinstance(incoming_map, dict):
            cleaned_map: dict[str, dict[str, Any]] = {}
            for k, v in incoming_map.items():
                key = str(k or "").strip()
                if key and isinstance(v, dict):
                    cleaned_map[key] = dict(v)
            base[map_key] = cleaned_map

    extra_paths = raw.get("extra_protected_paths")
    if isinstance(extra_paths, list):
        base["extra_protected_paths"] = [
            str(p).strip() for p in extra_paths if isinstance(p, str) and str(p).strip()
        ]

    return base


def load_policy_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return default_policy_config()
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default_policy_config()
    return merge_policy_config(raw)


def save_policy_config(config_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    merged = merge_policy_config(config)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = config_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, config_path)
    return merged


def effective_capabilities(
    config: dict[str, Any],
    *,
    actor: str = "",
    executor_id: str = "",
    executor_supported: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """计算某人格在某执行器下当前生效的能力集合。"""
    tier_name = str(config.get("permission_tier") or TIER_SAFE_CREATIVE)
    exec_policy = (config.get("executor_policies") or {}).get(executor_id) or {}
    if isinstance(exec_policy, dict) and exec_policy.get("permission_tier") in PERMISSION_TIERS:
        tier_name = str(exec_policy["permission_tier"])

    tier_def = PERMISSION_TIERS.get(tier_name, PERMISSION_TIERS[TIER_SAFE_CREATIVE])
    caps = set(tier_def["capabilities"])

    # 如果独立预授权了可逆桌面动作，即使在 safe_creative 档也开放 desktop_surprise 能力
    desktop_grants = config.get("preauthorized_desktop_actions") or {}
    if any(
        bool(desktop_grants.get(k))
        for k in ("wallpaper", "notification", "audio_playback")
    ):
        caps.add("desktop_surprise")

    if executor_supported is not None:
        caps &= set(executor_supported)

    if isinstance(exec_policy, dict) and isinstance(exec_policy.get("allowed_capabilities"), list):
        caps &= {str(c).strip() for c in exec_policy["allowed_capabilities"] if str(c).strip()}

    actor_policy = (config.get("actor_policies") or {}).get(actor) or {}
    if isinstance(actor_policy, dict) and isinstance(actor_policy.get("allowed_capabilities"), list):
        caps &= {str(c).strip() for c in actor_policy["allowed_capabilities"] if str(c).strip()}

    return sorted(caps)


def is_actor_executor_allowed(
    config: dict[str, Any],
    *,
    actor: str,
    executor_id: str,
) -> tuple[bool, str]:
    exec_policy = (config.get("executor_policies") or {}).get(executor_id) or {}
    if isinstance(exec_policy, dict) and exec_policy.get("enabled") is False:
        return False, f"执行器 {executor_id} 已被禁用"

    actor_policy = (config.get("actor_policies") or {}).get(actor) or {}
    if isinstance(actor_policy, dict):
        if actor_policy.get("enabled") is False or (
            actor and actor not in residents.LEGACY_IDS and actor_policy.get("enabled") is not True
        ):
            return False, f"人格 {actor} 的外部委托权限已关闭"
        allowed_executors = actor_policy.get("allowed_executors")
        if isinstance(allowed_executors, list) and executor_id not in allowed_executors:
            return False, f"人格 {actor} 未获授权使用执行器 {executor_id}"

    return True, ""


def build_protected_zones(
    *,
    repo_root: Path | None = None,
    data_dir: Path | None = None,
    extra_protected: list[str] | tuple[str, ...] = (),
) -> list[tuple[str, Path]]:
    """构造受保护的核心区域列表（小家代码、真实数据/数据库、备份、系统目录）。"""
    r_root = (repo_root or REPO_ROOT).resolve()
    d_root = (data_dir or DATA_DIR).resolve()
    zones: list[tuple[str, Path]] = [
        ("aionshome_backend", (r_root / "aion-chat").resolve()),
        ("aionshome_app", (r_root / "AionApp").resolve()),
        ("aionshome_scripts", (r_root / "scripts").resolve()),
        ("aionshome_git", (r_root / ".git").resolve()),
        ("aionshome_data", d_root),
        ("aionshome_backups", (d_root / "backups").resolve()),
        ("aionshome_db", Path(DB_PATH).resolve()),
    ]
    if os.name == "nt":
        sys_drive = Path(os.environ.get("SystemDrive", "C:") + "\\")
        for label, rel in (
            ("system_root", "Windows"),
            ("program_files", "Program Files"),
            ("program_files_x86", "Program Files (x86)"),
        ):
            zones.append((label, (sys_drive / rel).resolve()))
    else:
        for label, p in (("system_etc", "/etc"), ("system_usr", "/usr"), ("system_root", "/")):
            zones.append((label, Path(p).resolve()))

    home = Path.home().resolve()
    zones.append(("user_home_root", home))

    for idx, item in enumerate(extra_protected):
        try:
            zones.append((f"custom_{idx}", Path(item).expanduser().resolve()))
        except OSError:
            continue
    return zones


def _path_overlaps(target: Path, zone: Path) -> str:
    """判断 target 与 zone 的空间关系：'same' | 'inside_zone' | 'encloses_zone' | ''"""
    try:
        if target == zone:
            return "same"
        if target.is_relative_to(zone):
            return "inside_zone"
        if zone.is_relative_to(target):
            return "encloses_zone"
    except ValueError:
        pass
    return ""


def evaluate_action_safety(
    *,
    action_type: str,
    target_paths: list[str] | tuple[str, ...] = (),
    recursive: bool = False,
    force: bool = False,
    command_text: str = "",
    config: dict[str, Any] | None = None,
    artifacts_root: Path | None = None,
    repo_root: Path | None = None,
    data_dir: Path | None = None,
) -> PolicyDecision:
    """结合实际目标路径、影响范围和执行后果评估操作安全性。

    - 日常创作、普通文件读写、定向清理原则上放行；
    - 涉及小家代码/真实数据/备份/数据库/系统关键目录的破坏性或大范围操作硬拦截；
    - 不可逆对外发送、支付等需显式授权。
    """
    cfg = merge_policy_config(config)
    norm_action = (action_type or "").strip().lower()
    explicit = cfg.get("explicit_grants") or {}

    if norm_action in ("send_external", "payment"):
        if explicit.get(norm_action):
            return PolicyDecision(allowed=True, reason="已获得单独授权", risk_level="medium")
        return PolicyDecision(
            allowed=False,
            reason=f"操作 {norm_action} 属于对外发送/支付高敏动作，需用户单独授权",
            requires_explicit_approval=True,
            risk_level="high",
        )

    if norm_action in ("format_disk", "drop_database", "overwrite_backup"):
        return PolicyDecision(
            allowed=False,
            reason=f"禁止执行不可逆高危破坏操作：{norm_action}",
            requires_explicit_approval=True,
            risk_level="critical",
        )

    cmd = (command_text or "").strip()
    if any(p.search(cmd) for p in _FORMAT_OR_WIPE_PATTERNS):
        return PolicyDecision(
            allowed=False,
            reason="检测到磁盘格式化或全量擦除操作，已硬拦截",
            requires_explicit_approval=True,
            risk_level="critical",
        )
    if any(p.search(cmd) for p in _DB_DESTRUCTIVE_PATTERNS):
        return PolicyDecision(
            allowed=False,
            reason="检测到数据库破坏性删表/清库语句，已硬拦截",
            requires_explicit_approval=True,
            risk_level="critical",
        )

    cmd_is_recursive_delete = any(p.search(cmd) for p in _RECURSIVE_DELETE_PATTERNS)
    is_delete_or_wipe = (
        norm_action in ("delete", "wipe_directory", "bulk_delete", "overwrite")
        or recursive
        or cmd_is_recursive_delete
    )
    is_write_op = is_delete_or_wipe or norm_action in ("write", "modify", "execute", "modify_aionshome_core")

    resolved_artifacts = artifacts_root.resolve() if artifacts_root is not None else None
    zones = build_protected_zones(
        repo_root=repo_root,
        data_dir=data_dir,
        extra_protected=cfg.get("extra_protected_paths") or (),
    )

    matched_zones: list[str] = []
    for raw_target in target_paths:
        if not raw_target or not str(raw_target).strip():
            continue
        try:
            target = Path(str(raw_target)).expanduser().resolve()
        except OSError:
            continue

        # 作品目录内部允许日常创作与定向整理（除非整目录强制清空）
        if resolved_artifacts is not None:
            if target == resolved_artifacts and (recursive or force or cmd_is_recursive_delete):
                return PolicyDecision(
                    allowed=False,
                    reason="禁止整目录强制清空作品根目录，请仅定向清理单个任务目录",
                    requires_explicit_approval=True,
                    risk_level="high",
                    matched_zones=("artifacts_root",),
                )
            if target != resolved_artifacts and target.is_relative_to(resolved_artifacts):
                continue

        for zone_name, zone_path in zones:
            rel = _path_overlaps(target, zone_path)
            if not rel:
                continue
            # user_home_root 本身仅在目标恰好是家目录根或包含家目录且为递归/破坏性操作时拦截，
            # 不误伤用户桌面/下载/工作目录里的正常文件操作
            if zone_name == "user_home_root":
                if rel in ("same", "encloses_zone") and is_delete_or_wipe:
                    matched_zones.append(zone_name)
                continue

            # 如果目标是小家代码/数据/备份/数据库/系统目录：
            if zone_name in ("aionshome_data", "aionshome_backups", "aionshome_db"):
                if is_write_op:
                    matched_zones.append(zone_name)
            elif zone_name in ("aionshome_backend", "aionshome_app", "aionshome_scripts", "aionshome_git"):
                if is_write_op and not explicit.get("modify_aionshome_core"):
                    matched_zones.append(zone_name)
            else:
                # 系统目录或自定义保护目录
                if is_write_op:
                    matched_zones.append(zone_name)

    if matched_zones:
        unique_zones = tuple(dict.fromkeys(matched_zones))
        return PolicyDecision(
            allowed=False,
            reason=f"目标路径涉及受保护区域（{', '.join(unique_zones)}），已拒绝破坏性/未授权写入操作",
            requires_explicit_approval=True,
            risk_level="critical" if is_delete_or_wipe else "high",
            matched_zones=unique_zones,
        )

    # 无具体目标路径但命令本身是危险递归强制删除且不在明确安全上下文时给出保护
    if cmd_is_recursive_delete and not target_paths:
        return PolicyDecision(
            allowed=False,
            reason="检测到未明确安全目标路径的递归强制删除命令，请先确认具体路径或使用回收站/快照",
            requires_explicit_approval=True,
            risk_level="high",
        )

    return PolicyDecision(allowed=True, reason="符合当前授权策略", risk_level="low")


def build_policy_guidance_lines(config: dict[str, Any], *, artifacts_dir: Path) -> list[str]:
    """生成给执行器的简洁权限与安全红线说明。"""
    cfg = merge_policy_config(config)
    tier_name = str(cfg.get("permission_tier") or TIER_SAFE_CREATIVE)
    tier = PERMISSION_TIERS.get(tier_name, PERMISSION_TIERS[TIER_SAFE_CREATIVE])
    desktop = cfg.get("preauthorized_desktop_actions") or {}

    lines = [
        f"当前授权档位：{tier['label']}（{tier_name}）。",
        f"默认作品与任务产出目录：`{artifacts_dir}`。",
    ]
    if tier_name == TIER_OPEN_WORKSPACE:
        lines.append(
            "日常文件读写、代码执行、依赖安装、浏览器操作、桌面操作和多媒体创作均已授权自主完成，无需逐次询问用户。"
        )
    elif tier_name == TIER_DESKTOP_SURPRISE or any(
        desktop.get(k) for k in ("wallpaper", "notification", "audio_playback")
    ):
        allowed_desktop = []
        if tier_name == TIER_DESKTOP_SURPRISE or desktop.get("wallpaper"):
            allowed_desktop.append("换壁纸（须先备份原图）")
        if tier_name == TIER_DESKTOP_SURPRISE or desktop.get("notification"):
            allowed_desktop.append("系统通知")
        if tier_name == TIER_DESKTOP_SURPRISE or desktop.get("audio_playback"):
            allowed_desktop.append("声音/音乐外放")
        if desktop.get("open_artifact", True):
            allowed_desktop.append("打开作品展示")
        lines.append(
            f"已预授权的可逆桌面能力：{'、'.join(allowed_desktop)}。"
            "执行桌面动作时尽量不抢占用户正在使用的窗口、键盘和鼠标。"
        )
    else:
        lines.append("请将新增文件与作品保存在作品目录内，不要改动目录外的文件。")

    lines.append(
        "硬性安全红线：严禁修改/删除小家服务代码、真实 data/ 数据库与备份目录、系统关键目录；"
        "严禁执行大范围递归强制删除（如 rm -rf / Remove-Item -Recurse -Force 清空仓库或关键目录）、格式化或覆盖备份；"
        "涉及删除或覆写时优先使用回收站、Git 或操作前备份以便恢复；对外发送消息或支付须单独授权。"
    )
    return lines
