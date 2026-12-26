"""外部手机桌面小纸条服务桥接（路径 3：松耦合 REST 转发，支持双机与独立开关）。"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

import config

logger = logging.getLogger("external_widget_bridge")

BRIDGE_COMMAND_PATTERN = re.compile(r"[【\[]桌面小纸条[:：]([^】\]]*)[】\]]")
WIDGET_CHANNEL_RE = re.compile(r"^widget(:[a-zA-Z0-9_-]+)?$")
ALL_CHANNEL_RE = re.compile(r"^(widget(:[a-zA-Z0-9_-]+)?|lock_wallpaper)$")
ALLOWED_BG_MODES = {"translucent", "transparent", "solid"}

_RECENT_LOGS: deque[dict[str, Any]] = deque(maxlen=30)


def _config_path() -> Path:
    return Path(config.DATA_DIR) / "external_widget_bridge.json"


def _default_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "server_url": "",
        "token": "",
        "bg_mode": "translucent",
        "targets": [
            {
                "id": "zhi",
                "label": "知的手机",
                "device_id": "",
                "channel_id": "widget:aion",
                "ai_auto_enabled": True,
            },
            {
                "id": "husband",
                "label": "敏的手机",
                "device_id": "",
                "channel_id": "widget:aion",
                "ai_auto_enabled": False,
            },
        ],
    }


def validate_server_url(raw_url: str) -> str:
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("服务地址必须以 http:// 或 https:// 开头")
    if parsed.scheme == "https":
        return url
    host = parsed.hostname.lower()
    if host == "localhost":
        return url
    try:
        ip = ipaddress.ip_address(host)
        is_cgnat = ip in ipaddress.ip_network("100.64.0.0/10") if ip.version == 4 else False
        if ip.is_private or ip.is_loopback or is_cgnat:
            return url
    except ValueError:
        pass
    raise ValueError("公网服务地址必须使用 HTTPS，仅局域网/回环/Tailscale 地址允许 HTTP")


def _normalize_target(item: Any, fallback_id: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        item = {}
    tid = re.sub(r"[^a-zA-Z0-9_-]", "", str(item.get("id") or fallback_id).strip()) or fallback_id
    label = str(item.get("label") or tid).strip()[:32] or tid
    device_id = str(item.get("device_id") or "").strip()[:64]
    channel_id = str(item.get("channel_id") or "widget:aion").strip()
    if not WIDGET_CHANNEL_RE.match(channel_id):
        channel_id = "widget:aion"
    return {
        "id": tid,
        "label": label,
        "device_id": device_id,
        "channel_id": channel_id,
        "ai_auto_enabled": bool(item.get("ai_auto_enabled", False)),
    }


def load_bridge_config() -> dict[str, Any]:
    cfg = _default_config()
    path = _config_path()
    if not path.is_file():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    cfg["enabled"] = bool(raw.get("enabled", False))
    cfg["server_url"] = str(raw.get("server_url") or "").strip().rstrip("/")
    cfg["token"] = str(raw.get("token") or "").strip()
    bg = str(raw.get("bg_mode") or "translucent").strip().lower()
    cfg["bg_mode"] = bg if bg in ALLOWED_BG_MODES else "translucent"
    raw_targets = raw.get("targets")
    if isinstance(raw_targets, list) and raw_targets:
        seen: set[str] = set()
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_targets[:6]):
            t = _normalize_target(item, f"phone_{idx + 1}")
            if t["id"] in seen:
                t["id"] = f"{t['id']}_{idx + 1}"
            seen.add(t["id"])
            normalized.append(t)
        cfg["targets"] = normalized
    return cfg


def save_bridge_config(patch: dict[str, Any]) -> dict[str, Any]:
    cur = load_bridge_config()
    if "enabled" in patch:
        cur["enabled"] = bool(patch["enabled"])
    if "server_url" in patch:
        cur["server_url"] = validate_server_url(patch["server_url"])
    if patch.get("clear_token"):
        cur["token"] = ""
    elif "token" in patch and str(patch.get("token") or "").strip():
        cur["token"] = str(patch["token"]).strip()
    if "bg_mode" in patch:
        bg = str(patch["bg_mode"] or "").strip().lower()
        if bg not in ALLOWED_BG_MODES:
            raise ValueError("无效的背景样式")
        cur["bg_mode"] = bg
    if "targets" in patch:
        raw_targets = patch["targets"]
        if not isinstance(raw_targets, list) or not raw_targets:
            raise ValueError("至少保留一台目标设备配置")
        seen: set[str] = set()
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_targets[:6]):
            t = _normalize_target(item, f"phone_{idx + 1}")
            if t["id"] in seen:
                raise ValueError(f"目标设备标识重复：{t['id']}")
            seen.add(t["id"])
            normalized.append(t)
        cur["targets"] = normalized

    config.atomic_write_json(_config_path(), cur)
    return cur


def public_bridge_config() -> dict[str, Any]:
    """返回脱敏配置，绝不把原始 Bearer Token 暴露给前端。"""
    cfg = load_bridge_config()
    token = cfg.get("token") or ""
    return {
        "enabled": bool(cfg["enabled"]),
        "server_url": cfg["server_url"],
        "has_token": bool(token),
        "token_hint": f"...{token[-4:]}" if len(token) >= 6 else ("已配置" if token else ""),
        "bg_mode": cfg["bg_mode"],
        "targets": cfg["targets"],
        "recent_logs": list(_RECENT_LOGS),
    }


def _ready_ai_targets(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        t for t in cfg.get("targets") or []
        if t.get("ai_auto_enabled") and str(t.get("device_id") or "").strip()
    ]


def is_bridge_available() -> bool:
    cfg = load_bridge_config()
    if not cfg.get("enabled") or not cfg.get("server_url") or not cfg.get("token"):
        return False
    return bool(_ready_ai_targets(cfg))


def _is_active_resident(actor_id: str) -> bool:
    try:
        import residents
        residents.require_actor(actor_id)
        return True
    except Exception:
        return False


def build_external_widget_prompt(actor_id: str) -> str:
    if not _is_active_resident(actor_id):
        return ""
    cfg = load_bridge_config()
    if not cfg.get("enabled") or not cfg.get("server_url") or not cfg.get("token"):
        return ""
    targets = _ready_ai_targets(cfg)
    if not targets:
        return ""
    labels = "、".join(t["label"] for t in targets)
    return "\n".join([
        "[外部手机桌面小纸条]",
        f"当前允许自动推送的手机：{labels}。",
        "想把一句温暖或有趣的短话送到对方外屏桌面小纸条时，可在回复末尾输出【桌面小纸条:内容】"
        "（中文尽量控制在 60 字以内、英文 120 字符以内，自然不滥用；多台手机均开启自动推送时可用【桌面小纸条:目标名|内容】指定对象）。",
        "系统会自动拦截并发送，不会在聊天正文显示该标记。",
    ])


def extract_external_widget_command(text: str) -> tuple[str, tuple[str | None, str] | None]:
    """剥离全部【桌面小纸条:...】标记，返回 (清理后正文, (可选目标名, 文本内容) 或 None)。"""
    source = str(text or "")
    matches = BRIDGE_COMMAND_PATTERN.findall(source)
    if not matches:
        return source, None
    cleaned = BRIDGE_COMMAND_PATTERN.sub("", source).strip()
    raw_last = matches[-1].strip()
    if not raw_last:
        return cleaned, None
    if "|" in raw_last:
        maybe_target, body = raw_last.split("|", 1)
        body = body.strip()
        maybe_target = maybe_target.strip()
        if body:
            return cleaned, (maybe_target or None, body[:500])
        return cleaned, None
    return cleaned, (None, raw_last[:500])


def _resolve_ai_targets(cfg: dict[str, Any], requested: str | None) -> list[dict[str, Any]]:
    allowed = _ready_ai_targets(cfg)
    if not allowed:
        return []
    if not requested or requested.lower() in ("all", "both", "全部", "两台", "双方"):
        return allowed
    req_low = requested.lower()
    matched = [
        t for t in allowed
        if t["id"].lower() == req_low or t["label"].lower() == req_low
    ]
    return matched


async def _deliver_to_device(
    client: httpx.AsyncClient,
    server_url: str,
    token: str,
    target_device_id: str,
    channel_id: str,
    text_body: str,
    bg_mode: str,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    card_resp = await client.post(
        f"{server_url}/v1/cards",
        headers=headers,
        json={"text_body": text_body, "bg_mode": bg_mode},
    )
    if card_resp.status_code >= 400:
        raise RuntimeError(f"create_card HTTP {card_resp.status_code}")
    card_id = card_resp.json()["card_id"]

    dlv_resp = await client.post(
        f"{server_url}/v1/deliveries",
        headers=headers,
        json={
            "target_device_id": target_device_id,
            "channel_id": channel_id,
            "card_id": card_id,
        },
    )
    if dlv_resp.status_code >= 400:
        raise RuntimeError(f"create_delivery HTTP {dlv_resp.status_code}")
    return dlv_resp.json()


async def push_note(
    text_body: str,
    *,
    target_ids: list[str] | None = None,
    channel_override: str | None = None,
    bg_mode: str | None = None,
    source: str = "manual",
    ai_auto_only: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """将编辑后的短句推送到一个或多个已配置手机（支持单机或双机同时推送）。"""
    note = str(text_body or "").strip()[:500]
    if not note:
        raise ValueError("推送内容不能为空")
    cfg = load_bridge_config()
    server_url = validate_server_url(cfg.get("server_url") or "")
    token = str(cfg.get("token") or "").strip()
    if not server_url or not token:
        raise ValueError("请先配置外部桌面小组件服务地址和设备 Token")

    bg = (bg_mode or cfg.get("bg_mode") or "translucent").strip().lower()
    if bg not in ALLOWED_BG_MODES:
        bg = "translucent"

    if channel_override is not None and channel_override.strip():
        ch_ov = channel_override.strip()
        pattern = WIDGET_CHANNEL_RE if ai_auto_only else ALL_CHANNEL_RE
        if not pattern.match(ch_ov):
            raise ValueError("目标频道格式无效或未授权")
    else:
        ch_ov = None

    all_targets = cfg.get("targets") or []
    if target_ids:
        want = set(target_ids)
        selected = [t for t in all_targets if t["id"] in want]
    else:
        selected = _ready_ai_targets(cfg) if ai_auto_only else [
            t for t in all_targets if str(t.get("device_id") or "").strip()
        ]
    if ai_auto_only:
        selected = [t for t in selected if t.get("ai_auto_enabled")]
    selected = [t for t in selected if str(t.get("device_id") or "").strip()]
    if not selected:
        raise ValueError("未找到已绑定 device_id 且允许推送的目标手机")

    results: list[dict[str, Any]] = []
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=8.0)
    try:
        for target in selected:
            ch = ch_ov or target.get("channel_id") or "widget:aion"
            if ai_auto_only and not WIDGET_CHANNEL_RE.match(ch):
                results.append({
                    "target_id": target["id"],
                    "label": target["label"],
                    "ok": False,
                    "error": "AI 自动推送禁止修改非桌面组件频道",
                })
                continue
            try:
                dlv = await _deliver_to_device(
                    client,
                    server_url,
                    token,
                    target["device_id"],
                    ch,
                    note,
                    bg,
                )
                item = {
                    "target_id": target["id"],
                    "label": target["label"],
                    "device_id": target["device_id"],
                    "channel_id": ch,
                    "ok": True,
                    "delivery_id": dlv.get("delivery_id", ""),
                    "revision": dlv.get("revision", 0),
                    "status": dlv.get("status", "server_accepted"),
                }
            except Exception as exc:
                item = {
                    "target_id": target["id"],
                    "label": target["label"],
                    "device_id": target["device_id"],
                    "channel_id": ch,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            results.append(item)
            _RECENT_LOGS.appendleft({
                "ts": int(time.time()),
                "source": source,
                "label": target["label"],
                "channel_id": ch,
                "ok": item["ok"],
                "delivery_id": item.get("delivery_id", ""),
                "error": item.get("error", ""),
            })
    finally:
        if owns_client:
            await client.aclose()

    return {
        "ok": any(r["ok"] for r in results),
        "results": results,
    }


async def fetch_remote_devices(*, http_client: httpx.AsyncClient | None = None) -> list[dict[str, Any]]:
    cfg = load_bridge_config()
    server_url = validate_server_url(cfg.get("server_url") or "")
    token = str(cfg.get("token") or "").strip()
    if not server_url or not token:
        raise ValueError("请先填写并保存服务地址与 Token")
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=8.0)
    try:
        resp = await client.get(
            f"{server_url}/v1/devices",
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"读取远程设备失败：HTTP {resp.status_code}")
        data = resp.json()
        return list(data.get("devices") or [])
    finally:
        if owns_client:
            await client.aclose()


async def process_external_widget_commands(
    text: str,
    actor_id: str,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """拦截居民回复中的【桌面小纸条:...】并按开关安全转发；无论是否开启都会剥离标记避免泄露。"""
    cleaned, parsed = extract_external_widget_command(text)
    if not parsed:
        return cleaned
    if not _is_active_resident(actor_id):
        return cleaned
    try:
        from capabilities import is_capability_enabled
        if not is_capability_enabled("external_widget_bridge"):
            return cleaned
    except Exception:
        return cleaned

    cfg = load_bridge_config()
    if not cfg.get("enabled") or not cfg.get("server_url") or not cfg.get("token"):
        return cleaned

    requested_target, note_body = parsed
    matched_targets = _resolve_ai_targets(cfg, requested_target)
    if not matched_targets:
        return cleaned

    try:
        await push_note(
            note_body,
            target_ids=[t["id"] for t in matched_targets],
            source=f"ai:{actor_id}",
            ai_auto_only=True,
            http_client=http_client,
        )
    except Exception as exc:
        logger.warning("external_widget_bridge AI 推送失败（已忽略不阻断聊天）: %s", type(exc).__name__)
    return cleaned
