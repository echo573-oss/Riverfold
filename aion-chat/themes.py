"""
皮肤与主题包管理：
- 将当前主页背景、聊天背景、应用图标、角色头像保存为独立主题快照
- 支持新建、克隆、改名、单槽位替换、批量文件名自动匹配上传、ZIP 导入/导出、切换激活与删除
"""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

import config

DEFAULT_THEME_ID = "default-starlight"
DEFAULT_THEME_NAME = "星璃玻璃（当前保存）"
DEFAULT_THEME_DESC = "自动保存自当前系统的桌面背景、聊天背景、应用图标与角色头像"

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
MAX_ASSET_BYTES = 20 * 1024 * 1024
MAX_ZIP_BYTES = 120 * 1024 * 1024
MAX_ZIP_FILES = 200

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

BACKGROUND_SLOTS: list[dict[str, Any]] = [
    {
        "key": "home_light",
        "label": "桌面背景（白天）",
        "default_url": "/public/BackGround.png",
        "source_rel": "BackGround.png",
        "aliases": ["background", "homelight", "home_light", "桌面白天", "主页白天", "桌面背景白天"],
    },
    {
        "key": "home_dark",
        "label": "桌面背景（黑夜）",
        "default_url": "/public/BackGroundN.png",
        "source_rel": "BackGroundN.png",
        "aliases": ["backgroundn", "homedark", "home_dark", "桌面黑夜", "主页黑夜", "桌面背景黑夜"],
    },
    {
        "key": "chat_light",
        "label": "私聊 / 通用背景（白天）",
        "default_url": "/public/chat-bg-light.jpg",
        "source_rel": "chat-bg-light.jpg",
        "aliases": ["chatbglight", "chatlight", "chat_light", "私聊白天", "聊天白天", "私聊背景白天"],
    },
    {
        "key": "chat_dark",
        "label": "私聊 / 通用背景（黑夜）",
        "default_url": "/public/chat-bg-dark.jpg",
        "source_rel": "chat-bg-dark.jpg",
        "aliases": ["chatbgdark", "chatdark", "chat_dark", "私聊黑夜", "聊天黑夜", "私聊背景黑夜"],
    },
    {
        "key": "chatroom_light",
        "label": "聊天室背景（白天）",
        "default_url": "/public/chatroom-bg-light.jpg",
        "source_rel": "chatroom-bg-light.jpg",
        "aliases": ["chatroombglight", "chatroomlight", "chatroom_light", "聊天室白天", "群聊白天"],
    },
    {
        "key": "chatroom_dark",
        "label": "聊天室背景（黑夜）",
        "default_url": "/public/chatroom-bg-dark.jpg",
        "source_rel": "chatroom-bg-dark.jpg",
        "aliases": ["chatroombgdark", "chatroomdark", "chatroom_dark", "聊天室黑夜", "群聊黑夜"],
    },
]

AVATAR_SLOTS: list[dict[str, Any]] = [
    {
        "key": "user",
        "label": "我的头像",
        "default_url": "/public/UserIcon.png",
        "source_rel": "UserIcon.png",
        "aliases": ["usericon", "user", "我的头像", "用户头像"],
    },
    {
        "key": "aion_private",
        "label": "Aion 头像（私聊）",
        "default_url": "/public/AIIcon.png",
        "source_rel": "AIIcon.png",
        "aliases": ["aiicon", "aionprivate", "aion_private", "私聊头像", "aion头像"],
    },
    {
        "key": "aion_group",
        "label": "Aion 头像（聊天室）",
        "default_url": "/public/gropicon1.png",
        "source_rel": "gropicon1.png",
        "aliases": ["gropicon1", "groupicon", "aiongroup", "aion_group", "群聊头像", "聊天室aion头像"],
    },
    {
        "key": "connor",
        "label": "第二AI 头像",
        "default_url": "/public/codexicon.png",
        "source_rel": "codexicon.png",
        "aliases": ["codexicon", "connor", "第二ai头像", "第二ai"],
    },
]

ICON_SLOTS: list[dict[str, Any]] = [
    {"key": "qq-social", "label": "QQ 群聊", "default_url": "/public/home-icons-v4/qq-social.svg", "source_rel": "home-icons-v4/qq-social.svg", "aliases": ["qqsocial", "qq群聊", "qq"]},
    {"key": "chat", "label": "聊天", "default_url": "/public/home-icons-v4/chat.svg", "source_rel": "home-icons-v4/chat.svg", "aliases": ["chat", "聊天", "私聊"]},
    {"key": "chatroom", "label": "聊天室", "default_url": "/public/home-icons-v4/chatroom.svg", "source_rel": "home-icons-v4/chatroom.svg", "aliases": ["chatroom", "聊天室"]},
    {"key": "memory", "label": "记忆库", "default_url": "/public/home-icons-v4/memory.svg", "source_rel": "home-icons-v4/memory.svg", "aliases": ["memory", "记忆库"]},
    {"key": "moments", "label": "朋友圈", "default_url": "/public/home-icons-v4/moments.svg", "source_rel": "home-icons-v4/moments.svg", "aliases": ["moments", "朋友圈"]},
    {"key": "diary", "label": "私人空间", "default_url": "/public/funIcon_0006_日记本.png", "source_rel": "funIcon_0006_日记本.png", "aliases": ["diary", "日记本", "日记", "私人空间", "房间"]},
    {"key": "music-box", "label": "小音乐盒", "default_url": "/public/home-icons-v4/music-box.svg", "source_rel": "home-icons-v4/music-box.svg", "aliases": ["musicbox", "小音乐盒", "音乐盒"]},
    {"key": "music-station", "label": "点歌台", "default_url": "/public/home-icons-v4/music-station.svg", "source_rel": "home-icons-v4/music-station.svg", "aliases": ["musicstation", "点歌台"]},
    {"key": "album", "label": "相册", "default_url": "/public/home-icons-v4/album.svg", "source_rel": "home-icons-v4/album.svg", "aliases": ["album", "相册"]},
    {"key": "taobao", "label": "逛淘宝", "default_url": "/public/home-icons-v4/taobao.svg", "source_rel": "home-icons-v4/taobao.svg", "aliases": ["taobao", "逛淘宝", "淘宝"]},
    {"key": "lounge-friends", "label": "好友串门", "default_url": "/public/home-icons-v4/lounge-friends.svg", "source_rel": "home-icons-v4/lounge-friends.svg", "aliases": ["loungefriends", "好友串门"]},
    {"key": "lounge-board", "label": "会客室", "default_url": "/public/home-icons-v4/lounge-board.svg", "source_rel": "home-icons-v4/lounge-board.svg", "aliases": ["loungeboard", "会客室", "留言板"]},
    {"key": "xhs-lite", "label": "小红书", "default_url": "/public/home-icons-v4/xhs-lite.svg", "source_rel": "home-icons-v4/xhs-lite.svg", "aliases": ["xhslite", "小红书"]},
    {"key": "wishes", "label": "许愿池", "default_url": "/public/home-icons-v4/wishes.svg", "source_rel": "home-icons-v4/wishes.svg", "aliases": ["wishes", "许愿池"]},
    {"key": "worldbook", "label": "世界书", "default_url": "/public/home-icons-v4/worldbook.svg", "source_rel": "home-icons-v4/worldbook.svg", "aliases": ["worldbook", "世界书"]},
    {"key": "theater", "label": "小剧场", "default_url": "/public/home-icons-v4/theater.svg", "source_rel": "home-icons-v4/theater.svg", "aliases": ["theater", "小剧场"]},
    {"key": "english-corner", "label": "学习角", "default_url": "/public/home-icons-v4/english-corner.svg", "source_rel": "home-icons-v4/english-corner.svg", "aliases": ["englishcorner", "学习角"]},
    {"key": "dateTheater", "label": "去约会", "default_url": "/public/home-icons-v4/dateTheater.svg", "source_rel": "home-icons-v4/dateTheater.svg", "aliases": ["datetheater", "去约会"]},
    {"key": "whisper", "label": "密语时刻", "default_url": "/public/home-icons-v4/whisper.svg", "source_rel": "home-icons-v4/whisper.svg", "aliases": ["whisper", "密语时刻"]},
    {"key": "alarm", "label": "日程监督", "default_url": "/public/home-icons-v4/alarm.svg", "source_rel": "home-icons-v4/alarm.svg", "aliases": ["alarm", "日程监督", "闹钟"]},
    {"key": "settings", "label": "设置", "default_url": "/public/home-icons-v4/settings.svg", "source_rel": "home-icons-v4/settings.svg", "aliases": ["settings", "设置"]},
    {"key": "capabilities", "label": "工具与能力", "default_url": "/public/home-icons-v4/capabilities.svg", "source_rel": "home-icons-v4/capabilities.svg", "aliases": ["capabilities", "工具与能力", "工具能力"]},
    {"key": "app-supervision", "label": "监管", "default_url": "/public/home-icons-v4/app-supervision.svg", "source_rel": "home-icons-v4/app-supervision.svg", "aliases": ["appsupervision", "监管"]},
    {"key": "camera", "label": "监控摄像头", "default_url": "/public/home-icons-v4/camera.svg", "source_rel": "home-icons-v4/camera.svg", "aliases": ["camera", "监控摄像头", "监控"]},
    {"key": "logs", "label": "监控日志", "default_url": "/public/home-icons-v4/logs.svg", "source_rel": "home-icons-v4/logs.svg", "aliases": ["logs", "监控日志"]},
    {"key": "location", "label": "定位追踪", "default_url": "/public/home-icons-v4/location.svg", "source_rel": "home-icons-v4/location.svg", "aliases": ["location", "定位追踪", "地图"]},
    {"key": "activity", "label": "活动日志", "default_url": "/public/home-icons-v4/activity.svg", "source_rel": "home-icons-v4/activity.svg", "aliases": ["activity", "活动日志", "备忘录"]},
    {"key": "family-dynamics", "label": "家庭动态", "default_url": "/public/home-icons-v4/family-dynamics.svg", "source_rel": "home-icons-v4/family-dynamics.svg", "aliases": ["familydynamics", "家庭动态"]},
    {"key": "health", "label": "健康", "default_url": "/public/home-icons-v4/health.svg", "source_rel": "home-icons-v4/health.svg", "aliases": ["health", "健康", "健康心"]},
    {"key": "kitchen", "label": "小厨房", "default_url": "/public/kitchen-icon.svg", "source_rel": "kitchen-icon.svg", "aliases": ["kitchen", "kitchenicon", "小厨房", "食谱"]},
    {"key": "reading", "label": "共读室", "default_url": "/public/home-icons-v4/reading.svg", "source_rel": "home-icons-v4/reading.svg", "aliases": ["reading", "共读室", "陪伴阅读"]},
    {"key": "gift", "label": "爱的印记", "default_url": "/public/home-icons-v4/gift.svg", "source_rel": "home-icons-v4/gift.svg", "aliases": ["gift", "爱的印记"]},
    {"key": "fund", "label": "奥罗斯财团", "default_url": "/public/home-icons-v4/fund.svg", "source_rel": "home-icons-v4/fund.svg", "aliases": ["fund", "奥罗斯财团"]},
    {"key": "playground", "label": "娱乐室", "default_url": "/public/home-icons-v4/playground.svg", "source_rel": "home-icons-v4/playground.svg", "aliases": ["playground", "娱乐室"]},
    {"key": "repair", "label": "维修室", "default_url": "/public/home-icons-v4/repair.svg", "source_rel": "home-icons-v4/repair.svg", "aliases": ["repair", "维修室"]},
    {"key": "river", "label": "河", "default_url": "/public/home-icons-v4/river.svg", "source_rel": "home-icons-v4/river.svg", "aliases": ["river", "河", "《河》"]},
    {"key": "memory-nebula", "label": "记忆星云", "default_url": "/public/home-icons-v4/memory-nebula.svg", "source_rel": "home-icons-v4/memory-nebula.svg", "aliases": ["memorynebula", "memory-nebula", "记忆星云", "星云"]},
]

CATEGORY_SPECS: dict[str, tuple[str, list[dict[str, Any]]]] = {
    "backgrounds": ("bg", BACKGROUND_SLOTS),
    "avatars": ("avatar", AVATAR_SLOTS),
    "icons": ("icon", ICON_SLOTS),
}

SLOT_LOOKUP: dict[tuple[str, str], dict[str, Any]] = {
    (category, slot["key"]): slot
    for category, (_prefix, slots) in CATEGORY_SPECS.items()
    for slot in slots
}


def _resident_avatar_slot(slot_key: str) -> dict[str, Any] | None:
    """新居民的头像槽：键是居民的稳定 ID（含已停用的），没有默认图，未换图时页面用名字首字。"""
    import residents
    if slot_key in residents.LEGACY_IDS:
        return None
    try:
        record = residents.DIRECTORY.history(slot_key)
    except residents.IdentityError:
        return None
    return {"key": slot_key, "label": f"{record.name} 的头像", "default_url": "", "source_rel": ""}


def _slot_for(category: str, slot_key: str) -> dict[str, Any] | None:
    return SLOT_LOOKUP.get((category, slot_key)) or (
        _resident_avatar_slot(slot_key) if category == "avatars" else None)


def get_themes_dir() -> Path:
    root = config.DATA_DIR / "themes"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _state_path() -> Path:
    return get_themes_dir() / "state.json"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


def _validate_theme_id(theme_id: str) -> str:
    cleaned = str(theme_id or "").strip()
    if not _SAFE_ID_RE.fullmatch(cleaned):
        raise ValueError("主题 ID 格式无效")
    return cleaned


def _theme_dir(theme_id: str) -> Path:
    safe_id = _validate_theme_id(theme_id)
    root = get_themes_dir().resolve()
    target = (root / safe_id).resolve()
    target.relative_to(root)
    return target


def _manifest_path(theme_id: str) -> Path:
    return _theme_dir(theme_id) / "manifest.json"


def _assets_dir(theme_id: str) -> Path:
    return _theme_dir(theme_id) / "assets"


def _load_manifest(theme_id: str) -> dict[str, Any]:
    path = _manifest_path(theme_id)
    if not path.is_file():
        raise FileNotFoundError(f"主题不存在: {theme_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("主题配置损坏")
    data.setdefault("id", theme_id)
    data.setdefault("name", theme_id)
    data.setdefault("description", "")
    data.setdefault("builtin", False)
    data.setdefault("revision", 1)
    data.setdefault("created_at", time.time())
    data.setdefault("updated_at", data["created_at"])
    for category in CATEGORY_SPECS:
        if not isinstance(data.get(category), dict):
            data[category] = {}
    return data


def _save_manifest(theme_id: str, manifest: dict[str, Any]) -> None:
    _atomic_write_json(_manifest_path(theme_id), manifest)


def _load_state() -> dict[str, Any]:
    path = _state_path()
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_state(state: dict[str, Any]) -> None:
    _atomic_write_json(_state_path(), state)


def _validate_image_payload(filename: str, content: bytes) -> str:
    ext = Path(str(filename or "")).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise ValueError(f"不支持的图片格式（{ext or '未知'}），仅支持 PNG / JPG / WebP / GIF / SVG")
    if not content:
        raise ValueError("图片内容为空")
    if len(content) > MAX_ASSET_BYTES:
        raise ValueError("单张图片不能超过 20 MB")
    if ext == ".svg":
        text = content.decode("utf-8", errors="ignore").lower()
        if "<script" in text or "javascript:" in text:
            raise ValueError("SVG 文件不能包含脚本")
    return ext


def _slot_asset_filename(category: str, slot_key: str, ext: str) -> str:
    prefix, _ = CATEGORY_SPECS[category]
    safe_slot = re.sub(r"[^a-zA-Z0-9_-]", "_", slot_key)
    return f"{prefix}_{safe_slot}{ext}"


def _snapshot_public_into_manifest(theme_id: str, manifest: dict[str, Any]) -> None:
    assets_dir = _assets_dir(theme_id)
    assets_dir.mkdir(parents=True, exist_ok=True)
    public_root = config.PUBLIC_DIR.resolve()
    for category, (_prefix, slots) in CATEGORY_SPECS.items():
        slot_map = manifest.setdefault(category, {})
        for slot in slots:
            rel = slot["source_rel"]
            src = (public_root / rel).resolve()
            if not src.is_file():
                continue
            ext = src.suffix.lower()
            if ext not in ALLOWED_IMAGE_EXTS:
                continue
            dest_name = _slot_asset_filename(category, slot["key"], ext)
            _atomic_write_bytes(assets_dir / dest_name, src.read_bytes())
            slot_map[slot["key"]] = dest_name


def ensure_default_theme() -> str:
    root = get_themes_dir()
    default_manifest = root / DEFAULT_THEME_ID / "manifest.json"
    if not default_manifest.is_file():
        now = time.time()
        manifest: dict[str, Any] = {
            "id": DEFAULT_THEME_ID,
            "name": DEFAULT_THEME_NAME,
            "description": DEFAULT_THEME_DESC,
            "builtin": True,
            "revision": 1,
            "created_at": now,
            "updated_at": now,
            "backgrounds": {},
            "avatars": {},
            "icons": {},
        }
        _snapshot_public_into_manifest(DEFAULT_THEME_ID, manifest)
        _save_manifest(DEFAULT_THEME_ID, manifest)

    state = _load_state()
    active_id = str(state.get("active_theme_id") or "").strip()
    if not active_id or not (root / active_id / "manifest.json").is_file():
        active_id = DEFAULT_THEME_ID
        if not (root / active_id / "manifest.json").is_file():
            candidates = sorted(
                p.parent.name for p in root.glob("*/manifest.json") if _SAFE_ID_RE.fullmatch(p.parent.name)
            )
            active_id = candidates[0] if candidates else DEFAULT_THEME_ID
        state["active_theme_id"] = active_id
        _save_state(state)
    return active_id


def _asset_url(theme_id: str, filename: str, revision: int) -> str:
    return f"/api/themes/{theme_id}/assets/{filename}?v={revision}"


def _resolve_slot_url(theme_id: str, manifest: dict[str, Any], category: str, slot_key: str) -> tuple[str, bool, str]:
    slot = _slot_for(category, slot_key)
    if slot is None:
        raise KeyError((category, slot_key))
    filename = str((manifest.get(category) or {}).get(slot_key) or "").strip()
    if filename:
        asset_path = _assets_dir(theme_id) / filename
        if asset_path.is_file():
            return _asset_url(theme_id, filename, int(manifest.get("revision") or 1)), True, filename
    return slot["default_url"], False, ""


def get_active_theme_id() -> str:
    return ensure_default_theme()


def get_active_theme_payload() -> dict[str, Any]:
    active_id = ensure_default_theme()
    manifest = _load_manifest(active_id)
    payload: dict[str, Any] = {
        "id": manifest["id"],
        "name": manifest["name"],
        "description": manifest.get("description", ""),
        "builtin": bool(manifest.get("builtin")),
        "revision": int(manifest.get("revision") or 1),
    }
    for category, (_prefix, slots) in CATEGORY_SPECS.items():
        resolved: dict[str, str] = {}
        for slot in slots:
            url, _custom, _fn = _resolve_slot_url(active_id, manifest, category, slot["key"])
            resolved[slot["key"]] = url
        payload[category] = resolved
    # 新居民的头像按稳定 ID 给出，只列换过图的；没换图的由页面用名字首字兜底。
    for slot_key in manifest.get("avatars") or {}:
        if (("avatars", slot_key) not in SLOT_LOOKUP and _resident_avatar_slot(slot_key) is not None):
            url, custom, _fn = _resolve_slot_url(active_id, manifest, "avatars", slot_key)
            if custom:
                payload["avatars"][slot_key] = url
    return payload


def resident_avatar_url(resident_id: str) -> str:
    """当前主题里这位新居民换过的头像地址；没换过返回空串。"""
    if _resident_avatar_slot(resident_id) is None:
        return ""
    active_id = ensure_default_theme()
    url, custom, _fn = _resolve_slot_url(active_id, _load_manifest(active_id), "avatars", resident_id)
    return url if custom else ""


def get_slot_catalog() -> dict[str, list[dict[str, str]]]:
    return {
        category: [
            {
                "key": slot["key"],
                "label": slot["label"],
                "default_url": slot["default_url"],
            }
            for slot in slots
        ]
        for category, (_prefix, slots) in CATEGORY_SPECS.items()
    }


def _theme_summary(theme_id: str, active_id: str) -> dict[str, Any]:
    manifest = _load_manifest(theme_id)
    bg_count = 0
    for slot in BACKGROUND_SLOTS:
        _url, custom, _fn = _resolve_slot_url(theme_id, manifest, "backgrounds", slot["key"])
        if custom:
            bg_count += 1
    avatar_count = 0
    for slot in AVATAR_SLOTS:
        _url, custom, _fn = _resolve_slot_url(theme_id, manifest, "avatars", slot["key"])
        if custom:
            avatar_count += 1
    icon_count = 0
    for slot in ICON_SLOTS:
        _url, custom, _fn = _resolve_slot_url(theme_id, manifest, "icons", slot["key"])
        if custom:
            icon_count += 1

    home_light_url, _, _ = _resolve_slot_url(theme_id, manifest, "backgrounds", "home_light")
    home_dark_url, _, _ = _resolve_slot_url(theme_id, manifest, "backgrounds", "home_dark")
    chat_light_url, _, _ = _resolve_slot_url(theme_id, manifest, "backgrounds", "chat_light")
    sample_icons = [
        _resolve_slot_url(theme_id, manifest, "icons", key)[0]
        for key in ("chat", "chatroom", "memory", "moments", "diary", "settings")
    ]
    return {
        "id": manifest["id"],
        "name": manifest["name"],
        "description": manifest.get("description", ""),
        "builtin": bool(manifest.get("builtin")),
        "is_active": manifest["id"] == active_id,
        "revision": int(manifest.get("revision") or 1),
        "created_at": manifest.get("created_at"),
        "updated_at": manifest.get("updated_at"),
        "counts": {
            "backgrounds": bg_count,
            "backgrounds_total": len(BACKGROUND_SLOTS),
            "avatars": avatar_count,
            "avatars_total": len(AVATAR_SLOTS),
            "icons": icon_count,
            "icons_total": len(ICON_SLOTS),
        },
        "preview": {
            "home_light": home_light_url,
            "home_dark": home_dark_url,
            "chat_light": chat_light_url,
            "icons": sample_icons,
        },
    }


def list_themes() -> dict[str, Any]:
    active_id = ensure_default_theme()
    root = get_themes_dir()
    items = []
    for manifest_file in root.glob("*/manifest.json"):
        tid = manifest_file.parent.name
        if not _SAFE_ID_RE.fullmatch(tid):
            continue
        try:
            items.append(_theme_summary(tid, active_id))
        except Exception:
            continue
    items.sort(key=lambda item: (0 if item["is_active"] else (1 if item["id"] == DEFAULT_THEME_ID else 2), -(item.get("updated_at") or 0)))
    return {
        "active_theme_id": active_id,
        "themes": items,
        "catalog": get_slot_catalog(),
    }


def get_theme_detail(theme_id: str) -> dict[str, Any]:
    active_id = ensure_default_theme()
    manifest = _load_manifest(theme_id)
    summary = _theme_summary(theme_id, active_id)
    slots_detail: dict[str, list[dict[str, Any]]] = {}
    for category, (_prefix, slots) in CATEGORY_SPECS.items():
        rows = []
        for slot in slots:
            url, customized, filename = _resolve_slot_url(theme_id, manifest, category, slot["key"])
            rows.append({
                "key": slot["key"],
                "label": slot["label"],
                "customized": customized,
                "url": url,
                "fallback_url": slot["default_url"],
                "filename": filename,
            })
        slots_detail[category] = rows
    summary["slots"] = slots_detail
    return summary


def _generate_theme_id(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(name or "").strip()).strip("-_").lower()[:28]
    stamp = int(time.time())
    suffix = hashlib.sha1(f"{name}:{time.time_ns()}".encode("utf-8")).hexdigest()[:6]
    base = f"{slug}-{suffix}" if slug else f"theme-{stamp}-{suffix}"
    if not _SAFE_ID_RE.fullmatch(base):
        base = f"theme-{stamp}-{suffix}"
    root = get_themes_dir()
    while (root / base).exists():
        suffix = hashlib.sha1(f"{base}:{time.time_ns()}".encode("utf-8")).hexdigest()[:6]
        base = f"theme-{stamp}-{suffix}"
    return base


def create_theme(
    name: str,
    description: str = "",
    mode: str = "blank",
    source_theme_id: Optional[str] = None,
) -> dict[str, Any]:
    ensure_default_theme()
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("请填写主题名称")
    if len(clean_name) > 60:
        clean_name = clean_name[:60]
    clean_desc = str(description or "").strip()[:240]

    new_id = _generate_theme_id(clean_name)
    now = time.time()
    manifest: dict[str, Any] = {
        "id": new_id,
        "name": clean_name,
        "description": clean_desc,
        "builtin": False,
        "revision": 1,
        "created_at": now,
        "updated_at": now,
        "backgrounds": {},
        "avatars": {},
        "icons": {},
    }
    _assets_dir(new_id).mkdir(parents=True, exist_ok=True)

    normalized_mode = (mode or "blank").strip().lower()
    if normalized_mode == "snapshot_public":
        _snapshot_public_into_manifest(new_id, manifest)
    elif normalized_mode == "clone":
        src_id = _validate_theme_id(source_theme_id or get_active_theme_id())
        src_manifest = _load_manifest(src_id)
        src_assets = _assets_dir(src_id)
        dst_assets = _assets_dir(new_id)
        for category in CATEGORY_SPECS:
            for slot_key, filename in (src_manifest.get(category) or {}).items():
                if _slot_for(category, slot_key) is None:
                    continue
                src_file = src_assets / str(filename)
                if src_file.is_file():
                    _atomic_write_bytes(dst_assets / str(filename), src_file.read_bytes())
                    manifest[category][slot_key] = str(filename)
    elif normalized_mode != "blank":
        raise ValueError("无效的创建模式")

    _save_manifest(new_id, manifest)
    return get_theme_detail(new_id)


def update_theme_meta(theme_id: str, name: Optional[str] = None, description: Optional[str] = None) -> dict[str, Any]:
    ensure_default_theme()
    manifest = _load_manifest(theme_id)
    if name is not None:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("主题名称不能为空")
        manifest["name"] = clean_name[:60]
    if description is not None:
        manifest["description"] = str(description).strip()[:240]
    manifest["updated_at"] = time.time()
    manifest["revision"] = int(manifest.get("revision") or 1) + 1
    _save_manifest(theme_id, manifest)
    return get_theme_detail(theme_id)


def activate_theme(theme_id: str) -> dict[str, Any]:
    ensure_default_theme()
    safe_id = _validate_theme_id(theme_id)
    _load_manifest(safe_id)
    state = _load_state()
    state["active_theme_id"] = safe_id
    state["updated_at"] = time.time()
    _save_state(state)
    return get_active_theme_payload()


def delete_theme(theme_id: str) -> None:
    active_id = ensure_default_theme()
    safe_id = _validate_theme_id(theme_id)
    if safe_id == active_id:
        raise ValueError("不能删除当前正在使用的主题，请先切换到其他主题")
    manifest = _load_manifest(safe_id)
    if manifest.get("builtin") or safe_id == DEFAULT_THEME_ID:
        raise ValueError("默认保留主题不可删除")
    shutil.rmtree(_theme_dir(safe_id))


def set_theme_slot_asset(
    theme_id: str,
    category: str,
    slot_key: str,
    filename: str,
    content: bytes,
) -> dict[str, Any]:
    ensure_default_theme()
    if _slot_for(category, slot_key) is None:
        raise ValueError(f"未知的资源槽位: {category}/{slot_key}")
    ext = _validate_image_payload(filename, content)
    manifest = _load_manifest(theme_id)
    assets_dir = _assets_dir(theme_id)
    assets_dir.mkdir(parents=True, exist_ok=True)

    old_filename = str((manifest.get(category) or {}).get(slot_key) or "").strip()
    new_filename = _slot_asset_filename(category, slot_key, ext)
    _atomic_write_bytes(assets_dir / new_filename, content)
    if old_filename and old_filename != new_filename:
        old_path = assets_dir / old_filename
        if old_path.is_file():
            old_path.unlink(missing_ok=True)

    manifest.setdefault(category, {})[slot_key] = new_filename
    manifest["updated_at"] = time.time()
    manifest["revision"] = int(manifest.get("revision") or 1) + 1
    _save_manifest(theme_id, manifest)
    return get_theme_detail(theme_id)


def clear_theme_slot_asset(theme_id: str, category: str, slot_key: str) -> dict[str, Any]:
    ensure_default_theme()
    if _slot_for(category, slot_key) is None:
        raise ValueError(f"未知的资源槽位: {category}/{slot_key}")
    manifest = _load_manifest(theme_id)
    slot_map = manifest.setdefault(category, {})
    old_filename = str(slot_map.pop(slot_key, "") or "").strip()
    if old_filename:
        (_assets_dir(theme_id) / old_filename).unlink(missing_ok=True)
    manifest["updated_at"] = time.time()
    manifest["revision"] = int(manifest.get("revision") or 1) + 1
    _save_manifest(theme_id, manifest)
    return get_theme_detail(theme_id)


def _normalize_match_token(raw: str) -> str:
    stem = Path(str(raw or "")).stem.strip()
    # Strip common prefixes such as funIcon_0005_, icon_, bg_, avatar_
    stem = re.sub(r"^funicon_\d+_", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"^(?:icon|bg|avatar)[_-]+", "", stem, flags=re.IGNORECASE)
    return re.sub(r"[\s_\-]+", "", stem).lower()


def _build_alias_index() -> dict[str, tuple[str, str]]:
    index: dict[str, tuple[str, str]] = {}
    for category, (_prefix, slots) in CATEGORY_SPECS.items():
        for slot in slots:
            candidates = [slot["key"], slot["label"], Path(slot["source_rel"]).stem, *slot.get("aliases", [])]
            for cand in candidates:
                token = _normalize_match_token(cand)
                if token and token not in index:
                    index[token] = (category, slot["key"])
    return index


_ALIAS_INDEX = _build_alias_index()


def match_filename_to_slot(filename: str) -> Optional[tuple[str, str]]:
    token = _normalize_match_token(filename)
    if not token:
        return None
    if token in _ALIAS_INDEX:
        return _ALIAS_INDEX[token]
    # Try without leading category word like backgrounds/icons/avatars if passed with parent path
    stem_only = _normalize_match_token(Path(str(filename or "")).name)
    return _ALIAS_INDEX.get(stem_only)


def batch_upload_assets(theme_id: str, files: list[tuple[str, bytes]]) -> dict[str, Any]:
    ensure_default_theme()
    _load_manifest(theme_id)
    matched: list[dict[str, str]] = []
    unmatched: list[dict[str, str]] = []

    for orig_name, content in files:
        ext = Path(str(orig_name or "")).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            unmatched.append({"filename": orig_name, "reason": "非支持的图片格式"})
            continue
        target = match_filename_to_slot(orig_name)
        if not target:
            unmatched.append({"filename": orig_name, "reason": "未识别出对应槽位"})
            continue
        category, slot_key = target
        try:
            set_theme_slot_asset(theme_id, category, slot_key, orig_name, content)
            matched.append({
                "filename": orig_name,
                "category": category,
                "key": slot_key,
                "label": SLOT_LOOKUP[(category, slot_key)]["label"],
            })
        except ValueError as exc:
            unmatched.append({"filename": orig_name, "reason": str(exc)})

    return {
        "theme": get_theme_detail(theme_id),
        "matched": matched,
        "unmatched": unmatched,
    }


def export_theme_zip(theme_id: str) -> tuple[str, bytes]:
    ensure_default_theme()
    manifest = _load_manifest(theme_id)
    assets_dir = _assets_dir(theme_id)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        export_manifest = {
            "schema": 1,
            "id": manifest["id"],
            "name": manifest["name"],
            "description": manifest.get("description", ""),
            "backgrounds": manifest.get("backgrounds", {}),
            "avatars": manifest.get("avatars", {}),
            "icons": manifest.get("icons", {}),
        }
        zf.writestr("manifest.json", json.dumps(export_manifest, ensure_ascii=False, indent=2))
        referenced: set[str] = set()
        for category in CATEGORY_SPECS:
            for fn in (manifest.get(category) or {}).values():
                if fn:
                    referenced.add(str(fn))
        for fn in sorted(referenced):
            fpath = assets_dir / fn
            if fpath.is_file():
                zf.write(fpath, arcname=f"assets/{fn}")
    return f"{manifest['id']}.zip", buf.getvalue()


def import_theme_zip(zip_bytes: bytes, name: Optional[str] = None) -> dict[str, Any]:
    ensure_default_theme()
    if not zip_bytes:
        raise ValueError("压缩包为空")
    if len(zip_bytes) > MAX_ZIP_BYTES:
        raise ValueError("压缩包体积过大（上限 120 MB）")

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("不是有效的 ZIP 压缩包") from exc

    with zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if len(infos) > MAX_ZIP_FILES:
            raise ValueError(f"压缩包内文件过多（最多 {MAX_ZIP_FILES} 个）")

        total_uncompressed = sum(max(0, info.file_size) for info in infos)
        if total_uncompressed > MAX_ZIP_BYTES * 2:
            raise ValueError("压缩包解压后体积过大")

        entries: dict[str, bytes] = {}
        manifest_entry: Optional[tuple[str, dict[str, Any]]] = None
        for info in infos:
            norm = info.filename.replace("\\", "/").lstrip("/")
            if not norm or ".." in norm.split("/"):
                continue
            if norm.startswith("__MACOSX/"):
                continue
            raw = zf.read(info)
            entries[norm] = raw
            if Path(norm).name.lower() == "manifest.json":
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        prefix = str(Path(norm).parent.as_posix())
                        if prefix == ".":
                            prefix = ""
                        manifest_entry = (prefix, parsed)
                except Exception:
                    pass

    matched_count = 0
    unmatched_files: list[str] = []

    if manifest_entry is not None:
        prefix, parsed = manifest_entry
        theme_name = (name or "").strip() or str(parsed.get("name") or "").strip() or "导入主题"
        theme_desc = str(parsed.get("description") or "").strip()
        created = create_theme(theme_name, theme_desc, mode="blank")
        theme_id = created["id"]
        try:
            for category in CATEGORY_SPECS:
                mapping = parsed.get(category)
                if not isinstance(mapping, dict):
                    continue
                for slot_key, rel_file in mapping.items():
                    if _slot_for(category, slot_key) is None or not rel_file:
                        continue
                    rel_clean = str(rel_file).replace("\\", "/").lstrip("/")
                    candidates = [
                        f"{prefix}/assets/{rel_clean}".lstrip("/"),
                        f"{prefix}/{rel_clean}".lstrip("/"),
                        f"assets/{rel_clean}",
                        rel_clean,
                    ]
                    data = next((entries[c] for c in candidates if c in entries), None)
                    if data is None:
                        unmatched_files.append(rel_clean)
                        continue
                    set_theme_slot_asset(theme_id, category, slot_key, rel_clean, data)
                    matched_count += 1
        except Exception:
            shutil.rmtree(_theme_dir(theme_id), ignore_errors=True)
            raise
    else:
        theme_name = (name or "").strip() or f"导入皮肤 {time.strftime('%m-%d %H:%M')}"
        created = create_theme(theme_name, "从图片压缩包自动匹配导入", mode="blank")
        theme_id = created["id"]
        try:
            file_pairs = [(Path(p).name, content) for p, content in entries.items() if Path(p).suffix.lower() in ALLOWED_IMAGE_EXTS]
            if not file_pairs:
                raise ValueError("压缩包里没有找到可用的图片或 manifest.json")
            res = batch_upload_assets(theme_id, file_pairs)
            matched_count = len(res["matched"])
            unmatched_files = [item["filename"] for item in res["unmatched"]]
        except Exception:
            shutil.rmtree(_theme_dir(theme_id), ignore_errors=True)
            raise

    return {
        "theme": get_theme_detail(theme_id),
        "matched_count": matched_count,
        "unmatched_files": unmatched_files,
    }


def resolve_theme_asset_file(theme_id: str, filename: str) -> tuple[Path, str]:
    ensure_default_theme()
    safe_id = _validate_theme_id(theme_id)
    clean_name = Path(str(filename or "")).name
    if not clean_name or clean_name != str(filename):
        raise ValueError("非法文件名")
    assets_dir = _assets_dir(safe_id).resolve()
    target = (assets_dir / clean_name).resolve()
    target.relative_to(assets_dir)
    if not target.is_file():
        raise FileNotFoundError("资源不存在")
    ext = target.suffix.lower()
    if ext == ".svg":
        media_type = "image/svg+xml"
    else:
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return target, media_type
