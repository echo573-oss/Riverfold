"""外部手机桌面小纸条与锁屏壁纸桥接路由（配置、远程设备列表、双机短句与 AI 生图换锁屏）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from external_widget_bridge import (
    fetch_remote_devices,
    generate_and_push_lock_wallpaper,
    public_bridge_config,
    push_note,
    save_bridge_config,
)

router = APIRouter(prefix="/api/external-widget", tags=["external-widget"])


class TargetDeviceConfig(BaseModel):
    id: str = Field(min_length=1, max_length=32)
    label: str = Field(min_length=1, max_length=32)
    device_id: str = Field(default="", max_length=64)
    channel_id: str = Field(default="widget:aion", max_length=64)
    ai_auto_enabled: bool = False
    ai_lock_enabled: bool = False


class BridgeConfigUpdate(BaseModel):
    enabled: bool | None = None
    server_url: str | None = Field(default=None, max_length=256)
    token: str | None = Field(default=None, max_length=256)
    clear_token: bool = False
    bg_mode: str | None = Field(default=None, max_length=32)
    targets: list[TargetDeviceConfig] | None = None


class ManualPushRequest(BaseModel):
    text_body: str = Field(min_length=1, max_length=500)
    target_ids: list[str] = Field(min_length=1, max_length=6)
    channel_id: str | None = Field(default=None, max_length=64)
    bg_mode: str | None = Field(default=None, max_length=32)


class AiLockWallpaperRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=500)
    target_ids: list[str] = Field(min_length=1, max_length=6)
    actor: str = Field(default="aion", max_length=64)
    is_selfie: bool = False
    fit_mode: str = Field(default="cover", max_length=16)


@router.get("/config")
async def get_external_widget_config() -> dict[str, Any]:
    return public_bridge_config()


@router.put("/config")
async def update_external_widget_config(body: BridgeConfigUpdate) -> dict[str, Any]:
    patch = body.model_dump(exclude_none=True)
    if "targets" in patch:
        patch["targets"] = [t.model_dump() for t in body.targets or []]
    try:
        save_bridge_config(patch)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "config": public_bridge_config()}


@router.get("/remote-devices")
async def list_remote_widget_devices() -> dict[str, Any]:
    try:
        devices = await fetch_remote_devices()
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"无法连接外部桌面小组件服务：{type(exc).__name__}") from exc
    return {"ok": True, "devices": devices}


@router.post("/push")
async def push_external_widget_note(body: ManualPushRequest) -> dict[str, Any]:
    try:
        result = await push_note(
            body.text_body,
            target_ids=body.target_ids,
            channel_override=body.channel_id,
            bg_mode=body.bg_mode,
            source="manual_ui",
            ai_auto_only=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


@router.post("/push-lock-ai")
async def push_ai_generated_lock_wallpaper(body: AiLockWallpaperRequest) -> dict[str, Any]:
    try:
        result = await generate_and_push_lock_wallpaper(
            body.prompt,
            actor=body.actor,
            target_ids=body.target_ids,
            is_selfie=body.is_selfie,
            fit_mode=body.fit_mode,
            source="manual_ai_lock",
            ai_lock_only=False,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result
