"""群聊房间级轻量配置与柔性与引导：发言模式、篇幅控制、背景说明、匿名状态与整理锚点。

独立存于 DATA_DIR/group_room_options.json（随 backup_service 备份），不改动 chat.db 表结构，
旧房间缺省时保持既有默认行为不变（free / unlimited / 无背景 / 非匿名）。
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

import config

OPTIONS_FILE = "group_room_options.json"
_LOCK = threading.Lock()

SPEAK_MODES = ("free", "all_turn", "independent")
LENGTH_PRESETS = ("chat", "discuss", "unlimited")
SCENE_CONTEXT_MAX_CHARS = 2000
MAX_ANONYMOUS_HISTORY = 30

_PASS_RE = re.compile(r"^\s*(?:[\[【]\s*(?:PASS|略过|跳过|不发言)\s*[\]】]\s*)+$", re.IGNORECASE)
_PASS_TAG_RE = re.compile(r"[\[【]\s*(?:PASS|略过|跳过|不发言)\s*[\]】]", re.IGNORECASE)


def _options_path() -> Path:
    return Path(config.DATA_DIR) / OPTIONS_FILE


def default_room_options() -> dict[str, Any]:
    return {
        "speak_mode": "free",
        "length_preset": "unlimited",
        "scene_context": "",
        "anonymous": None,
        "anonymous_history": [],
        "last_reflect_seq": 0,
        # 每位居民各自的「上次整理以来」进度：只在本人按这一口径整理成功后推进，互不牵连。
        "reflect_anchors": {},
    }


def _normalize_speak_mode(raw: Any, default: str = "free") -> str:
    val = str(raw or "").strip().lower()
    return val if val in SPEAK_MODES else default


def _normalize_length_preset(raw: Any, default: str = "unlimited") -> str:
    val = str(raw or "").strip().lower()
    return val if val in LENGTH_PRESETS else default


def _normalize_scene_context(raw: Any) -> str:
    text = str(raw or "").replace("\r\n", "\n").strip()
    if len(text) > SCENE_CONTEXT_MAX_CHARS:
        text = text[:SCENE_CONTEXT_MAX_CHARS].rstrip()
    return text


def _normalize_anonymous(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw.get("active"):
        return None
    session_id = str(raw.get("session_id") or "").strip()
    aliases = raw.get("aliases")
    if not session_id or not isinstance(aliases, dict):
        return None
    clean_aliases = {
        str(k): str(v).strip()
        for k, v in aliases.items()
        if str(k).strip() and str(v or "").strip()
    }
    if not clean_aliases:
        return None
    try:
        started_seq = max(0, int(raw.get("started_seq") or 0))
    except (TypeError, ValueError):
        started_seq = 0
    return {
        "active": True,
        "session_id": session_id,
        "started_seq": started_seq,
        "started_at": float(raw.get("started_at") or 0.0),
        "aliases": clean_aliases,
    }


def _normalize_anonymous_history(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw[-MAX_ANONYMOUS_HISTORY:]:
        if not isinstance(item, dict):
            continue
        session_id = str(item.get("session_id") or "").strip()
        aliases = item.get("aliases")
        if not session_id or not isinstance(aliases, dict):
            continue
        clean_aliases = {
            str(k): str(v).strip()
            for k, v in aliases.items()
            if str(k).strip() and str(v or "").strip()
        }
        try:
            started_seq = max(0, int(item.get("started_seq") or 0))
            ended_seq = max(started_seq, int(item.get("ended_seq") or started_seq))
        except (TypeError, ValueError):
            continue
        result.append({
            "session_id": session_id,
            "started_seq": started_seq,
            "ended_seq": ended_seq,
            "revealed_at": float(item.get("revealed_at") or 0.0),
            "aliases": clean_aliases,
        })
    return result


def _normalize_entry(raw: Any) -> dict[str, Any]:
    base = default_room_options()
    if not isinstance(raw, dict):
        return base
    base["speak_mode"] = _normalize_speak_mode(raw.get("speak_mode"))
    base["length_preset"] = _normalize_length_preset(raw.get("length_preset"))
    base["scene_context"] = _normalize_scene_context(raw.get("scene_context"))
    base["anonymous"] = _normalize_anonymous(raw.get("anonymous"))
    base["anonymous_history"] = _normalize_anonymous_history(raw.get("anonymous_history"))
    try:
        base["last_reflect_seq"] = max(0, int(raw.get("last_reflect_seq") or 0))
    except (TypeError, ValueError):
        base["last_reflect_seq"] = 0
    anchors = raw.get("reflect_anchors")
    if isinstance(anchors, dict):
        clean: dict[str, int] = {}
        for key, value in anchors.items():
            try:
                if str(key).strip():
                    clean[str(key).strip()] = max(0, int(value or 0))
            except (TypeError, ValueError):
                continue
        base["reflect_anchors"] = clean
    return base


def _read_store() -> dict[str, dict[str, Any]]:
    path = _options_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        rooms = payload.get("rooms") if isinstance(payload, dict) else None
        if isinstance(rooms, dict):
            return {str(k): _normalize_entry(v) for k, v in rooms.items() if str(k).strip()}
    except Exception:
        pass
    _preserve_unreadable(path)
    return {}


def _preserve_unreadable(path: Path) -> None:
    """读不懂的配置文件先原样留一份副本，再按默认继续：下一次写入不会把其他房间的设置连同证据一起覆盖掉。"""
    try:
        stat = path.stat()
        keep = path.with_name(f"{path.name}.unreadable-{stat.st_mtime_ns}")
        if not keep.exists():
            import shutil
            shutil.copy2(path, keep)
            print(f"[GROUP_OPTIONS] 群聊设置文件无法读取，已保留副本：{keep.name}")
    except OSError:
        pass


def _write_store(rooms: dict[str, dict[str, Any]]) -> None:
    path = _options_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload = json.dumps({"rooms": rooms}, ensure_ascii=False, indent=2)
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def get_room_options(room_id: str) -> dict[str, Any]:
    rid = str(room_id or "").strip()
    if not rid:
        return default_room_options()
    with _LOCK:
        store = _read_store()
        return copy.deepcopy(store.get(rid) or default_room_options())


def update_room_options(
    room_id: str,
    *,
    speak_mode: str | None = None,
    length_preset: str | None = None,
    scene_context: str | None = None,
    last_reflect_seq: int | None = None,
) -> dict[str, Any]:
    rid = str(room_id or "").strip()
    if not rid:
        return default_room_options()
    with _LOCK:
        store = _read_store()
        entry = store.get(rid) or default_room_options()
        if speak_mode is not None:
            val = str(speak_mode).strip().lower()
            if val not in SPEAK_MODES:
                raise ValueError(f"不支持的发言模式：{speak_mode}")
            entry["speak_mode"] = val
        if length_preset is not None:
            val = str(length_preset).strip().lower()
            if val not in LENGTH_PRESETS:
                raise ValueError(f"不支持的篇幅档位：{length_preset}")
            entry["length_preset"] = val
        if scene_context is not None:
            entry["scene_context"] = _normalize_scene_context(scene_context)
        if last_reflect_seq is not None:
            entry["last_reflect_seq"] = max(0, int(last_reflect_seq))
        store[rid] = _normalize_entry(entry)
        _write_store(store)
        return copy.deepcopy(store[rid])


def mutate_room_options(room_id: str, updater) -> dict[str, Any]:
    """在文件锁内原子读取、修改并落盘单个房间的配置。"""
    rid = str(room_id or "").strip()
    if not rid:
        return default_room_options()
    with _LOCK:
        store = _read_store()
        entry = copy.deepcopy(store.get(rid) or default_room_options())
        updated = updater(entry)
        store[rid] = _normalize_entry(updated if updated is not None else entry)
        _write_store(store)
        return copy.deepcopy(store[rid])


def actor_reflect_anchor(options: dict[str, Any] | None, actor: str) -> int:
    """这位居民「上次整理以来」的起点；没有本人进度的旧房间沿用房间级旧锚点。"""
    opt = options if isinstance(options, dict) else {}
    anchors = opt.get("reflect_anchors") or {}
    if actor in anchors:
        return max(0, int(anchors[actor] or 0))
    return max(0, int(opt.get("last_reflect_seq") or 0))


def advance_reflect_anchors(room_id: str, actors, end_seq: int, current_speakers) -> dict[str, Any]:
    """在文件锁内只前移这些居民的整理进度（不回退），房间级旧锚点同步为当前在场居民中最靠后的起点。"""
    targets = [str(a) for a in actors or () if str(a).strip()]
    speakers = [str(a) for a in current_speakers or () if str(a).strip()]
    seq = max(0, int(end_seq or 0))

    def _mutate(entry: dict[str, Any]) -> dict[str, Any]:
        anchors = dict(entry.get("reflect_anchors") or {})
        legacy = max(0, int(entry.get("last_reflect_seq") or 0))
        for actor in targets:
            anchors[actor] = max(anchors.get(actor, legacy), seq)
        entry["reflect_anchors"] = anchors
        if speakers:
            entry["last_reflect_seq"] = min(anchors.get(a, legacy) for a in speakers)
        return entry

    return mutate_room_options(room_id, _mutate)


def delete_room_options(room_id: str) -> None:
    rid = str(room_id or "").strip()
    if not rid:
        return
    with _LOCK:
        store = _read_store()
        if rid in store:
            store.pop(rid, None)
            _write_store(store)


def public_room_options(options: dict[str, Any] | None) -> dict[str, Any]:
    """返回给前端使用的房间配置投影（匿名开启时不额外暴露除当前掩码外的多余字段）。"""
    opt = _normalize_entry(options)
    return {
        "speak_mode": opt["speak_mode"],
        "length_preset": opt["length_preset"],
        "scene_context": opt["scene_context"],
        "anonymous": copy.deepcopy(opt["anonymous"]),
        "anonymous_history": copy.deepcopy(opt["anonymous_history"]),
        "last_reflect_seq": opt["last_reflect_seq"],
        "reflect_anchors": copy.deepcopy(opt["reflect_anchors"]),
    }


def length_guidance(preset: str | None) -> str:
    """柔性篇幅与日常口吻引导；unlimited 时返回空串，确保默认旧房间提示词零变化。"""
    clean = _normalize_length_preset(preset)
    if clean == "chat":
        return (
            "[群聊节奏提示：闲聊模式]\n"
            "当前是轻松闲聊节奏，建议单次发言控制在 30–100 字左右（也可以更短，只说几个字或一句话）。\n"
            "保持你自己的说话方式、性格与习惯，可以自然接梗、吐槽、开玩笑或只回应你感兴趣的一点；"
            "不要重复别人已经说过的观点，也不必强行总结、升华或写成完整论述。"
        )
    if clean == "discuss":
        return (
            "[群聊节奏提示：讨论模式]\n"
            "当前是观点交流节奏，建议单次发言控制在 100–300 字左右，简短有力也可以。\n"
            "保持你自己的性格、严谨度、幽默感与思考习惯，直接表达你的视角、质疑或补充；"
            "不要重复前面的人已经说过的观点，也不必替全场做总结或强行升华。"
        )
    return ""


def scene_context_block(scene_context: str | None) -> str:
    """可选的群聊共同背景说明，作为共同情境注入，不覆盖居民自身人格。"""
    text = _normalize_scene_context(scene_context)
    if not text:
        return ""
    return (
        "[当前群聊背景说明]\n"
        f"{text}\n"
        "以上是大家当前共同的话题或情境说明，请在你自己的人格和表达习惯下自然参与，不要被它抹平你本来的个性。"
    )


def independent_mode_guidance() -> str:
    return (
        "[独立作答说明]\n"
        "本轮为独立作答模式：所有参与者都基于同一份作答前的对话独立回答，作答期间彼此看不到对方的发言，完成后统一公开。\n"
        "请直接写出你自己真实的想法和判断，保持你自己的风格，无需假设别人会说什么。"
    )


def pass_guidance() -> str:
    return (
        "如果这一轮你觉得前面已经说得很到位、或者实在没必要硬插话，可以直接只回复 [PASS] 选择略过本次发言。"
    )


def is_pass_reply(text: str | None) -> bool:
    raw = str(text or "").strip()
    return bool(raw and _PASS_RE.match(raw))


def strip_pass_tags(text: str | None) -> str:
    return _PASS_TAG_RE.sub("", str(text or "")).strip()
