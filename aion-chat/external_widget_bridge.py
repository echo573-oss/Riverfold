"""外部手机桌面小纸条与锁屏壁纸服务桥接（路径 3：松耦合 REST 转发，支持双机与独立开关）。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import mimetypes
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

import config

logger = logging.getLogger("external_widget_bridge")

BRIDGE_COMMAND_PATTERN = re.compile(r"[【\[]桌面小纸条[:：]([^】\]]*)[】\]]")
LOCK_WALLPAPER_COMMAND_PATTERN = re.compile(r"[【\[](换锁屏自拍|换锁屏)[:：]([^】\]]*)[】\]]")
WIDGET_CHANNEL_RE = re.compile(r"^widget(:[a-zA-Z0-9_-]+)?$")
ALL_CHANNEL_RE = re.compile(r"^(widget(:[a-zA-Z0-9_-]+)?|lock_wallpaper)$")
ALLOWED_BG_MODES = {"translucent", "transparent", "solid"}
ALLOWED_FIT_MODES = {"cover", "fit"}
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
MAX_LOCK_UPLOAD_BYTES = 10 * 1024 * 1024

_RECENT_LOGS: deque[dict[str, Any]] = deque(maxlen=30)
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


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
                "channel_id": "auto",
                "ai_auto_enabled": True,
                "ai_lock_enabled": False,
            },
            {
                "id": "husband",
                "label": "敏的手机",
                "device_id": "",
                "channel_id": "auto",
                "ai_auto_enabled": False,
                "ai_lock_enabled": False,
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
    channel_id = str(item.get("channel_id") or "auto").strip()
    if channel_id != "auto" and not WIDGET_CHANNEL_RE.match(channel_id):
        channel_id = "auto"
    return {
        "id": tid,
        "label": label,
        "device_id": device_id,
        "channel_id": channel_id,
        "ai_auto_enabled": bool(item.get("ai_auto_enabled", False)),
        "ai_lock_enabled": bool(item.get("ai_lock_enabled", False)),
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


def _ready_ai_lock_targets(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        t for t in cfg.get("targets") or []
        if t.get("ai_lock_enabled") and str(t.get("device_id") or "").strip()
    ]


def _is_image_gen_enabled() -> bool:
    return bool(config.SETTINGS.get("image_gen_enabled", False))


def bridge_followup_capabilities() -> tuple[bool, bool]:
    """返回 (是否允许 AI 主动留桌面小纸条, 是否允许 AI 主动生图换锁屏)，供闲时统一收尾使用。"""
    try:
        from capabilities import is_capability_enabled
        if not is_capability_enabled("external_widget_bridge"):
            return False, False
    except Exception:
        return False, False
    cfg = load_bridge_config()
    if not cfg.get("enabled") or not cfg.get("server_url") or not cfg.get("token"):
        return False, False
    has_note = bool(_ready_ai_targets(cfg))
    has_lock = _is_image_gen_enabled() and bool(_ready_ai_lock_targets(cfg))
    return has_note, has_lock


def is_bridge_available() -> bool:
    cfg = load_bridge_config()
    if not cfg.get("enabled") or not cfg.get("server_url") or not cfg.get("token"):
        return False
    if _ready_ai_targets(cfg):
        return True
    return _is_image_gen_enabled() and bool(_ready_ai_lock_targets(cfg))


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
    sections: list[str] = []

    text_targets = _ready_ai_targets(cfg)
    if text_targets:
        labels = "、".join(t["label"] for t in text_targets)
        multi_note = "（如需只发给其中一台，可写【桌面小纸条:设备名|内容】）" if len(text_targets) > 1 else ""
        sections.append("\n".join([
            "[手机桌面小纸条]",
            f"当前可接收小纸条的设备：{labels}。",
            "想在TA的手机屏幕上留一张短笺时，可在回复末尾输出：",
            f"【桌面小纸条:内容】{multi_note}",
            "中文建议不超过 60 字，英文不超过 120 字符。小纸条会更新到手机桌面组件中，不作为系统通知弹出；TA点亮屏幕就能看见。想写什么自己拿主意，不用每轮都贴，有想塞给TA的话再出手。",
        ]))

    lock_targets = _ready_ai_lock_targets(cfg) if _is_image_gen_enabled() else []
    if lock_targets:
        lock_labels = "、".join(t["label"] for t in lock_targets)
        multi_lock = "（如需只换其中一台，可写【换锁屏:设备名|画面描述】）" if len(lock_targets) > 1 else ""
        sections.append("\n".join([
            "[手机锁屏壁纸]",
            f"当前可更换锁屏的设备：{lock_labels}。",
            "想专门为TA换一张锁屏画面时，可在回复末尾输出：",
            f"【换锁屏:画面描述】{multi_lock}",
            "系统会按 9:20 竖屏比例异步生成图片并更换锁屏，不改动主桌面。构图记得在画面上方留出约四分之一的干净留白，免得把锁屏时钟挡住；有兴致或应景时再换，别刷屏。",
        ]))

    return "\n\n".join(sections)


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


def extract_lock_wallpaper_command(text: str) -> tuple[str, tuple[str | None, str, bool] | None]:
    """剥离全部【换锁屏:...】/【换锁屏自拍:...】标记，返回 (清理后正文, (可选目标名, 画面描述, is_selfie) 或 None)。"""
    source = str(text or "")
    matches = LOCK_WALLPAPER_COMMAND_PATTERN.findall(source)
    if not matches:
        return source, None
    cleaned = LOCK_WALLPAPER_COMMAND_PATTERN.sub("", source).strip()
    kind, raw_last = matches[-1]
    is_selfie = kind == "换锁屏自拍"
    raw_last = raw_last.strip()
    if not raw_last:
        return cleaned, None
    if "|" in raw_last:
        maybe_target, prompt = raw_last.split("|", 1)
        prompt = prompt.strip()
        maybe_target = maybe_target.strip()
        if prompt:
            return cleaned, (maybe_target or None, prompt[:500], is_selfie)
        return cleaned, None
    return cleaned, (None, raw_last[:500], is_selfie)


def _match_targets(allowed: list[dict[str, Any]], requested: str | None) -> list[dict[str, Any]]:
    if not allowed:
        return []
    if not requested or requested.lower() in ("all", "both", "全部", "两台", "双方"):
        return allowed
    req_low = requested.lower()
    return [
        t for t in allowed
        if t["id"].lower() == req_low or t["label"].lower() == req_low
    ]


async def _deliver_to_device(
    client: httpx.AsyncClient,
    server_url: str,
    token: str,
    target_device_id: str,
    channel_id: str,
    text_body: str,
    bg_mode: str,
    *,
    asset_id: str | None = None,
    fit_mode: str = "cover",
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    card_payload: dict[str, Any] = {
        "text_body": text_body,
        "bg_mode": bg_mode,
        "fit_mode": fit_mode,
    }
    if asset_id:
        card_payload["asset_id"] = asset_id
    card_resp = await client.post(
        f"{server_url}/v1/cards",
        headers=headers,
        json=card_payload,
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


def resolve_actor_widget_channel(actor_id: str) -> str:
    """按居民稳定标识映射到独立桌面组件频道（岚->widget:aion，Lumi->widget:connor）。"""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(actor_id or "").strip())
    return f"widget:{safe}" if safe else "widget"


async def push_note(
    text_body: str,
    *,
    target_ids: list[str] | None = None,
    channel_override: str | None = None,
    bg_mode: str | None = None,
    source: str = "manual",
    ai_auto_only: bool = False,
    actor_id: str = "",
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
            raw_target_ch = str(target.get("channel_id") or "auto").strip()
            if ch_ov:
                ch = ch_ov
            elif raw_target_ch == "auto":
                ch = resolve_actor_widget_channel(actor_id) if actor_id else "widget"
            else:
                ch = raw_target_ch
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


def _resolve_album_image_bytes(saved_ref: str) -> tuple[bytes, str, str]:
    """从相册安全读取刚生成的图片字节，防范路径遍历与非支持格式。"""
    from album import get_album_store

    ref = str(saved_ref or "").strip()
    if not ref:
        raise ValueError("生图结果为空")
    filename = ref.removeprefix("album/").strip()
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError("无效的相册图片路径")
    store = get_album_store()
    images_dir = store.images_dir.resolve()
    candidate = (images_dir / filename).resolve()
    if not candidate.is_relative_to(images_dir) or not candidate.is_file():
        raise ValueError("生成的图片文件不存在")
    raw = candidate.read_bytes()
    if not raw or len(raw) > MAX_LOCK_UPLOAD_BYTES:
        raise ValueError("生成图片大小超出 10MB 限制或为空")
    mime = mimetypes.guess_type(candidate.name)[0] or "image/jpeg"
    if mime not in ALLOWED_IMAGE_MIMES:
        raise ValueError(f"锁屏壁纸不支持该图片格式：{mime}")
    return raw, candidate.name, mime


async def push_lock_wallpaper_bytes(
    image_bytes: bytes,
    *,
    filename: str = "lock_wallpaper.jpg",
    mime: str = "image/jpeg",
    target_ids: list[str] | None = None,
    fit_mode: str = "cover",
    source: str = "manual_lock",
    ai_lock_only: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """将图片上传到外部小组件服务并投递到指定手机的 lock_wallpaper 渠道。"""
    if not image_bytes or len(image_bytes) > MAX_LOCK_UPLOAD_BYTES:
        raise ValueError("图片为空或超过 10MB 限制")
    if mime not in ALLOWED_IMAGE_MIMES:
        raise ValueError(f"不支持的图片类型：{mime}")
    fit = fit_mode.strip().lower() if fit_mode else "cover"
    if fit not in ALLOWED_FIT_MODES:
        fit = "cover"

    cfg = load_bridge_config()
    server_url = validate_server_url(cfg.get("server_url") or "")
    token = str(cfg.get("token") or "").strip()
    if not server_url or not token:
        raise ValueError("请先配置外部桌面小组件服务地址和设备 Token")

    all_targets = cfg.get("targets") or []
    if target_ids:
        want = set(target_ids)
        selected = [t for t in all_targets if t["id"] in want]
    else:
        selected = _ready_ai_lock_targets(cfg) if ai_lock_only else [
            t for t in all_targets if str(t.get("device_id") or "").strip()
        ]
    if ai_lock_only:
        selected = [t for t in selected if t.get("ai_lock_enabled")]
    selected = [t for t in selected if str(t.get("device_id") or "").strip()]
    if not selected:
        raise ValueError("未找到已绑定 device_id 且允许换锁屏的目标手机")

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    results: list[dict[str, Any]] = []
    try:
        headers = {"Authorization": f"Bearer {token}"}
        up_resp = await client.post(
            f"{server_url}/v1/assets",
            headers=headers,
            files={"file": (filename, image_bytes, mime)},
        )
        if up_resp.status_code >= 400:
            raise RuntimeError(f"upload_asset HTTP {up_resp.status_code}")
        asset_id = up_resp.json()["asset_id"]

        for target in selected:
            try:
                dlv = await _deliver_to_device(
                    client,
                    server_url,
                    token,
                    target["device_id"],
                    "lock_wallpaper",
                    "",
                    "solid",
                    asset_id=asset_id,
                    fit_mode=fit,
                )
                item = {
                    "target_id": target["id"],
                    "label": target["label"],
                    "device_id": target["device_id"],
                    "channel_id": "lock_wallpaper",
                    "asset_id": asset_id,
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
                    "channel_id": "lock_wallpaper",
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            results.append(item)
            _RECENT_LOGS.appendleft({
                "ts": int(time.time()),
                "source": source,
                "label": target["label"],
                "channel_id": "lock_wallpaper",
                "ok": item["ok"],
                "delivery_id": item.get("delivery_id", ""),
                "error": item.get("error", ""),
            })
    finally:
        if owns_client:
            await client.aclose()

    return {
        "ok": any(r["ok"] for r in results),
        "asset_id": asset_id,
        "results": results,
    }


async def generate_and_push_lock_wallpaper(
    prompt: str,
    *,
    actor: str = "aion",
    target_ids: list[str] | None = None,
    is_selfie: bool = False,
    fit_mode: str = "cover",
    source: str = "ai_lock",
    ai_lock_only: bool = True,
    image_generator: Callable[..., Awaitable[str | None]] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """调用小家生图能力生成竖屏壁纸并投递到目标手机锁屏（FLAG_LOCK）。"""
    clean_prompt = str(prompt or "").strip()[:500]
    if not clean_prompt:
        raise ValueError("锁屏壁纸画面描述不能为空")
    if ai_lock_only and not _is_image_gen_enabled():
        raise ValueError("小家生图功能未开启，无法自动生成锁屏壁纸")

    framed_prompt = (
        f"{clean_prompt}\n"
        "构图要求：竖屏 9:20 手机锁屏壁纸，主体清晰居中偏下，画面顶部保留清爽留白避免被锁屏时间遮挡，无文字水印。"
    )
    if image_generator is None:
        from image_gen import generate_image
        saved_ref = await generate_image(
            framed_prompt,
            is_selfie=is_selfie,
            source_identity=actor,
            kind="selfie" if is_selfie else "draw",
        )
    else:
        saved_ref = await image_generator(
            framed_prompt,
            is_selfie=is_selfie,
            source_identity=actor,
        )
    if not saved_ref:
        raise RuntimeError("生图模型未返回可用图片")

    raw_bytes, filename, mime = _resolve_album_image_bytes(saved_ref)
    result = await push_lock_wallpaper_bytes(
        raw_bytes,
        filename=filename,
        mime=mime,
        target_ids=target_ids,
        fit_mode=fit_mode,
        source=source,
        ai_lock_only=ai_lock_only,
        http_client=http_client,
    )
    result["album_ref"] = saved_ref
    return result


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


def _spawn_background_lock_task(coro: Awaitable[Any]) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


async def drain_background_tasks(*, timeout: float = 10.0) -> None:
    """供测试等待后台异步生图/换锁屏任务完成，防止任务泄漏。"""
    if not _BACKGROUND_TASKS:
        return
    await asyncio.wait_for(asyncio.gather(*list(_BACKGROUND_TASKS), return_exceptions=True), timeout=timeout)


async def process_external_widget_commands(
    text: str,
    actor_id: str,
    *,
    http_client: httpx.AsyncClient | None = None,
    image_generator: Callable[..., Awaitable[str | None]] | None = None,
) -> str:
    """拦截居民回复中的【桌面小纸条:...】与【换锁屏:...】并按独立开关安全转发；无论是否开启都会剥离标记避免泄露。"""
    cleaned, note_parsed = extract_external_widget_command(text)
    cleaned, lock_parsed = extract_lock_wallpaper_command(cleaned)
    if not note_parsed and not lock_parsed:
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

    if note_parsed:
        requested_target, note_body = note_parsed
        matched_targets = _match_targets(_ready_ai_targets(cfg), requested_target)
        if matched_targets:
            try:
                await push_note(
                    note_body,
                    target_ids=[t["id"] for t in matched_targets],
                    source=f"ai:{actor_id}",
                    ai_auto_only=True,
                    actor_id=actor_id,
                    http_client=http_client,
                )
            except Exception as exc:
                logger.warning("external_widget_bridge AI 文本推送失败（已忽略不阻断聊天）: %s", type(exc).__name__)

    if lock_parsed and _is_image_gen_enabled():
        requested_lock_target, lock_prompt, is_selfie = lock_parsed
        matched_lock = _match_targets(_ready_ai_lock_targets(cfg), requested_lock_target)
        if matched_lock:
            target_id_list = [t["id"] for t in matched_lock]

            async def _run_lock_job() -> None:
                try:
                    await generate_and_push_lock_wallpaper(
                        lock_prompt,
                        actor=actor_id,
                        target_ids=target_id_list,
                        is_selfie=is_selfie,
                        source=f"ai_lock:{actor_id}",
                        ai_lock_only=True,
                        image_generator=image_generator,
                        http_client=http_client,
                    )
                except Exception as exc:
                    logger.warning("external_widget_bridge AI 生图换锁屏失败（已忽略不阻断聊天）: %s", type(exc).__name__)
                    _RECENT_LOGS.appendleft({
                        "ts": int(time.time()),
                        "source": f"ai_lock:{actor_id}",
                        "label": ",".join(t["label"] for t in matched_lock),
                        "channel_id": "lock_wallpaper",
                        "ok": False,
                        "delivery_id": "",
                        "error": f"{type(exc).__name__}: {exc}",
                    })

            _spawn_background_lock_task(_run_lock_job())

    return cleaned
