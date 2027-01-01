"""首页主世界书多版本保存与切换存储（独立于小剧场关键词世界书）。

设计原则：
- 版本快照保存在与 worldbook.json 同目录的 worldbook_versions.json 中，不改动 chat.db。
- 切换版本时将快照原子写回 worldbook.json，全站所有 load_worldbook() 调用方（含新建测试窗口）
  立即读到新版本，无需重启服务。
- 快照仅覆盖世界书文字设定与创作规则开关，切换时保留当前 persona_evolution_enabled /
  persona_micro_anchor_enabled 等全局进化开关状态，避免意外启停人格进化。
"""

from __future__ import annotations

import copy
import json
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import config

MAX_VERSIONS = 50
MAX_VERSION_NAME_CHARS = 60
DEFAULT_INITIAL_VERSION_NAME = "默认版本"

# 版本快照包含的字段（刻意不包含 persona_evolution_enabled / persona_micro_anchor_enabled）
SNAPSHOT_FIELDS = (
    "ai_name",
    "user_name",
    "ai_persona",
    "user_persona",
    "system_prompt",
    "system_prompt_enabled",
    "persona_schema_version",
    "ai_persona_sections",
    "user_persona_sections",
    "creative_rules",
    "persona_section_locks",
)


def _versions_path() -> Path:
    """始终跟随 config.WORLDBOOK_PATH 所在目录，保证测试隔离与 DATA_DIR 重定向自动生效。"""
    return Path(config.WORLDBOOK_PATH).with_name("worldbook_versions.json")


def _clean_str_dict(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): "" if v is None else str(v) for k, v in value.items()}


def _clean_locks_dict(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in value.items():
        key = str(k)
        if isinstance(v, dict):
            out[key] = {str(sk): "" if sv is None else str(sv) for sk, sv in v.items()}
        elif v is not None:
            out[key] = str(v)
    return out


def extract_snapshot(wb: Optional[dict[str, Any]]) -> dict[str, Any]:
    """将世界书字典规范化为干净的版本快照，剥离人格进化开关等全局状态字段。"""
    defaults = config._default_worldbook()
    src = wb if isinstance(wb, dict) else {}
    ai_name = str(src.get("ai_name") if src.get("ai_name") is not None else defaults["ai_name"]).strip() or "AI"
    user_name = str(src.get("user_name") if src.get("user_name") is not None else defaults["user_name"]).strip() or "你"
    try:
        schema_ver = int(src.get("persona_schema_version", defaults["persona_schema_version"]))
    except (TypeError, ValueError):
        schema_ver = 1
    sys_enabled = src.get("system_prompt_enabled")
    if sys_enabled is None:
        sys_enabled = bool(defaults["system_prompt_enabled"])
    else:
        sys_enabled = bool(sys_enabled)
    creative_rules = str(src.get("creative_rules") or "")
    system_prompt = str(src.get("system_prompt") or "")
    if not creative_rules and system_prompt:
        creative_rules = system_prompt
    elif not system_prompt and creative_rules:
        system_prompt = creative_rules
    return {
        "ai_name": ai_name,
        "user_name": user_name,
        "ai_persona": str(src.get("ai_persona") or ""),
        "user_persona": str(src.get("user_persona") or ""),
        "system_prompt": system_prompt,
        "system_prompt_enabled": sys_enabled,
        "persona_schema_version": schema_ver,
        "ai_persona_sections": _clean_str_dict(src.get("ai_persona_sections")),
        "user_persona_sections": _clean_str_dict(src.get("user_persona_sections")),
        "creative_rules": creative_rules,
        "persona_section_locks": _clean_locks_dict(src.get("persona_section_locks")),
    }


def snapshots_equal(a: Optional[dict[str, Any]], b: Optional[dict[str, Any]]) -> bool:
    return extract_snapshot(a) == extract_snapshot(b)


def _normalize_name(name: Any) -> str:
    text = str(name or "").strip()
    if not text:
        raise ValueError("版本名称不能为空")
    if len(text) > MAX_VERSION_NAME_CHARS:
        text = text[:MAX_VERSION_NAME_CHARS].strip()
    return text


def _new_version_id() -> str:
    return "wbv_" + uuid.uuid4().hex[:10]


def _normalize_version_entry(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    vid = str(raw.get("id") or "").strip()
    if not vid:
        vid = _new_version_id()
    name = str(raw.get("name") or "").strip()[:MAX_VERSION_NAME_CHARS] or "未命名版本"
    now = time.time()
    try:
        created_at = float(raw.get("created_at") or now)
    except (TypeError, ValueError):
        created_at = now
    try:
        updated_at = float(raw.get("updated_at") or created_at)
    except (TypeError, ValueError):
        updated_at = created_at
    snapshot = extract_snapshot(raw.get("snapshot") if isinstance(raw.get("snapshot"), dict) else raw)
    return {
        "id": vid,
        "name": name,
        "created_at": created_at,
        "updated_at": updated_at,
        "snapshot": snapshot,
    }


def _load_store_raw() -> Optional[dict[str, Any]]:
    path = _versions_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
    except Exception:
        return None
    versions_in = data.get("versions")
    versions: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(versions_in, list):
        for item in versions_in[:MAX_VERSIONS]:
            entry = _normalize_version_entry(item)
            if entry and entry["id"] not in seen:
                seen.add(entry["id"])
                versions.append(entry)
    active_id = str(data.get("active_version_id") or "").strip() or None
    if active_id and active_id not in seen:
        active_id = versions[0]["id"] if versions else None
    return {
        "schema_version": 1,
        "active_version_id": active_id,
        "versions": versions,
    }


def _save_store(store: dict[str, Any]) -> None:
    payload = {
        "schema_version": 1,
        "active_version_id": store.get("active_version_id"),
        "versions": store.get("versions") or [],
    }
    config.atomic_write_json(_versions_path(), payload)


def _ensure_store() -> dict[str, Any]:
    """加载版本库；若尚无任何版本，自动以当前 worldbook.json 创建初始「默认版本」。"""
    store = _load_store_raw()
    if store is not None and store["versions"]:
        return store
    now = time.time()
    current_wb = config.load_worldbook()
    initial = {
        "id": _new_version_id(),
        "name": DEFAULT_INITIAL_VERSION_NAME,
        "created_at": now,
        "updated_at": now,
        "snapshot": extract_snapshot(current_wb),
    }
    store = {
        "schema_version": 1,
        "active_version_id": initial["id"],
        "versions": [initial],
    }
    _save_store(store)
    return store


def _version_summary(entry: dict[str, Any], active_id: Optional[str]) -> dict[str, Any]:
    snap = entry["snapshot"]
    return {
        "id": entry["id"],
        "name": entry["name"],
        "ai_name": snap.get("ai_name") or "AI",
        "user_name": snap.get("user_name") or "你",
        "system_prompt_enabled": bool(snap.get("system_prompt_enabled", True)),
        "created_at": entry["created_at"],
        "updated_at": entry["updated_at"],
        "is_active": entry["id"] == active_id,
    }


def _apply_snapshot_to_worldbook(snapshot: dict[str, Any]) -> dict[str, Any]:
    """将版本快照写回 worldbook.json，同时保留人格进化开关等非快照字段。"""
    current = config.load_worldbook()
    updated = dict(current)
    updated.update(copy.deepcopy(extract_snapshot(snapshot)))
    config.save_worldbook(updated)
    return updated


def build_state(store: dict[str, Any], current_wb: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    wb = current_wb if current_wb is not None else config.load_worldbook()
    active_id = store.get("active_version_id")
    active_entry = next((v for v in store["versions"] if v["id"] == active_id), None)
    active_diverged = bool(active_entry is None or not snapshots_equal(wb, active_entry["snapshot"]))
    return {
        "active_version_id": active_id,
        "active_diverged": active_diverged,
        "versions": [_version_summary(v, active_id) for v in store["versions"]],
    }


def list_versions_state() -> dict[str, Any]:
    store = _ensure_store()
    return build_state(store)


def sync_active_version_if_exists(wb: dict[str, Any]) -> Optional[dict[str, Any]]:
    """当通过 PUT /api/worldbook 保存当前世界书时，若版本库已初始化则同步更新当前激活版本快照。"""
    store = _load_store_raw()
    if store is None or not store["versions"]:
        return None
    active_id = store.get("active_version_id")
    if not active_id:
        return build_state(store, current_wb=wb)
    snap = extract_snapshot(wb)
    for entry in store["versions"]:
        if entry["id"] == active_id:
            entry["snapshot"] = snap
            entry["updated_at"] = time.time()
            _save_store(store)
            break
    return build_state(store, current_wb=wb)


def create_version(
    name: str,
    snapshot_source: Optional[dict[str, Any]] = None,
    *,
    activate: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """将指定内容（默认当前 worldbook.json）另存为新版本；可选立即切换生效。"""
    clean_name = _normalize_name(name)
    store = _ensure_store()
    if len(store["versions"]) >= MAX_VERSIONS:
        raise ValueError(f"世界书版本数量已达上限（最多 {MAX_VERSIONS} 个）")
    if any(v["name"] == clean_name for v in store["versions"]):
        raise ValueError(f"已存在名为「{clean_name}」的版本，请换个名称")

    base = snapshot_source if isinstance(snapshot_source, dict) else config.load_worldbook()
    snap = extract_snapshot(base)
    now = time.time()
    entry = {
        "id": _new_version_id(),
        "name": clean_name,
        "created_at": now,
        "updated_at": now,
        "snapshot": snap,
    }
    store["versions"].append(entry)
    if activate:
        store["active_version_id"] = entry["id"]
        wb = _apply_snapshot_to_worldbook(snap)
    else:
        wb = config.load_worldbook()
    _save_store(store)
    state = build_state(store, current_wb=wb)
    return _version_summary(entry, store["active_version_id"]), state, wb


def _unique_backup_name(existing_names: set[str], now_ts: float) -> str:
    stamp = time.strftime("%m-%d %H:%M", time.localtime(now_ts))
    base = f"切换前备份 {stamp}"
    if base not in existing_names:
        return base
    for idx in range(2, 100):
        candidate = f"{base} ({idx})"
        if candidate not in existing_names:
            return candidate
    return f"切换前备份 {uuid.uuid4().hex[:4]}"


def activate_version(
    version_id: str,
    *,
    auto_backup: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], Optional[dict[str, Any]]]:
    """切换当前生效的世界书到指定版本；若当前生效内容未落在任一版本里则先自动留一份备份。"""
    store = _ensure_store()
    target = next((v for v in store["versions"] if v["id"] == version_id), None)
    if target is None:
        raise KeyError("目标世界书版本不存在")

    current_wb = config.load_worldbook()
    current_snap = extract_snapshot(current_wb)
    backup_summary: Optional[dict[str, Any]] = None

    if auto_backup:
        already_saved = any(snapshots_equal(v["snapshot"], current_snap) for v in store["versions"])
        if not already_saved and len(store["versions"]) < MAX_VERSIONS:
            now = time.time()
            existing_names = {v["name"] for v in store["versions"]}
            backup_entry = {
                "id": _new_version_id(),
                "name": _unique_backup_name(existing_names, now),
                "created_at": now,
                "updated_at": now,
                "snapshot": current_snap,
            }
            store["versions"].append(backup_entry)
            backup_summary = _version_summary(backup_entry, version_id)

    wb = _apply_snapshot_to_worldbook(target["snapshot"])
    store["active_version_id"] = target["id"]
    _save_store(store)
    state = build_state(store, current_wb=wb)
    return wb, state, backup_summary


def rename_version(version_id: str, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    clean_name = _normalize_name(name)
    store = _ensure_store()
    target = next((v for v in store["versions"] if v["id"] == version_id), None)
    if target is None:
        raise KeyError("目标世界书版本不存在")
    if any(v["id"] != version_id and v["name"] == clean_name for v in store["versions"]):
        raise ValueError(f"已存在名为「{clean_name}」的版本，请换个名称")
    target["name"] = clean_name
    target["updated_at"] = time.time()
    _save_store(store)
    state = build_state(store)
    return _version_summary(target, store["active_version_id"]), state


def delete_version(version_id: str) -> dict[str, Any]:
    store = _ensure_store()
    target = next((v for v in store["versions"] if v["id"] == version_id), None)
    if target is None:
        raise KeyError("目标世界书版本不存在")
    if store.get("active_version_id") == version_id:
        raise ValueError("不能删除正在使用中的版本，请先切换到其他版本")
    if len(store["versions"]) <= 1:
        raise ValueError("至少需要保留一个世界书版本")
    store["versions"] = [v for v in store["versions"] if v["id"] != version_id]
    _save_store(store)
    return build_state(store)
