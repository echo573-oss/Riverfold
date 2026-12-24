"""居民管理接口：设置页“居民”卡片用。业务规则在 resident_admin.py，这里只做协议转换与广播。"""
import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException, Path
from pydantic import BaseModel, Field, StrictBool

import resident_admin
from ws import manager

router = APIRouter(prefix="/api/residents")

_RESIDENT_ID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


class ResidentCreate(BaseModel):
    name: str = Field(max_length=200)
    persona: str = Field("", max_length=resident_admin.PERSONA_MAX + 2000)
    route: str = Field("", max_length=300)
    active: StrictBool = False


class ResidentPatch(BaseModel):
    revision: str = Field(min_length=1, max_length=64)
    name: Optional[str] = Field(None, max_length=200)
    persona: Optional[str] = Field(None, max_length=resident_admin.PERSONA_MAX + 2000)
    route: Optional[str] = Field(None, max_length=300)
    active: Optional[StrictBool] = None


class RouteTest(BaseModel):
    route: str = Field(max_length=300)


def _fail(exc: resident_admin.AdminError):
    raise HTTPException(status_code=exc.status, detail=str(exc))


async def _changed(resident_id: str) -> None:
    # 只通知“名单变了”，页面自己重读；不在广播里带人格与线路。
    await manager.broadcast({"type": "residents_changed", "data": {"id": resident_id}})


@router.get("")
async def list_residents():
    try:
        return await resident_admin.overview()
    except resident_admin.AdminError as exc:
        _fail(exc)


@router.post("")
async def create_resident(body: ResidentCreate):
    try:
        entry = await asyncio.to_thread(lambda: resident_admin.create(
            name=body.name, persona=body.persona, route=body.route, active=body.active))
    except resident_admin.AdminError as exc:
        _fail(exc)
    await _changed(entry["id"])
    return {"ok": True, "id": entry["id"], "revision": resident_admin.revision(entry)}


@router.patch("/{resident_id}")
async def update_resident(body: ResidentPatch, resident_id: str = Path(pattern=_RESIDENT_ID)):
    changes = {key: getattr(body, key) for key in ("name", "persona", "route", "active")
               if key in body.model_fields_set and getattr(body, key) is not None}
    try:
        previous, entry = await asyncio.to_thread(lambda: resident_admin.apply_update(
            resident_id, expected=body.revision, changes=changes))
    except resident_admin.AdminError as exc:
        _fail(exc)
    updated_rooms = await resident_admin.sync_direct_room_titles(
        resident_id, previous.get("name", ""), entry.get("name", ""))
    for room in updated_rooms:
        await manager.broadcast({"type": "chatroom_room_updated", "data": room})
    await _changed(resident_id)
    return {"ok": True, "id": resident_id, "revision": resident_admin.revision(entry)}


@router.post("/route-test")
async def test_resident_route(body: RouteTest):
    return await resident_admin.test_route(body.route)
