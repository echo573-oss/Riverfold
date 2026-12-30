"""不知归酒窖 HTTP 路由与独立模块挂载入口（参考 study/routes.py 隔离挂载模式）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .service import (
    create_drink,
    decline_offer,
    end_session,
    get_active_session_for_space,
    get_drink_image_path,
    get_session,
    join_seat,
    leave_seat,
    list_drinks,
    list_linkable_spaces,
    list_sessions,
    offer_drink,
    overview_payload,
    save_drink_image,
    sober_resident_action,
    start_session,
    toast_actors,
    update_drink,
    consume_drink,
)
from .state import (
    CellarStateError,
    get_actor_intoxication,
    get_actor_profile,
    is_cellar_enabled,
    restore_previous_profile,
    update_actor_profile,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
router = APIRouter(tags=["cellar"])


class _NoStoreAssets(StaticFiles):
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "no-cache"
        return resp


def _raise_http(exc: CellarStateError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.message)


class DrinkCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    name_en: str = Field(default="", max_length=80)
    category: str = Field(default="non_alcoholic", max_length=32)
    is_alcoholic: Optional[bool] = None
    abv: float = 0.0
    serving_ml: int = 200
    std_units: Optional[float] = None
    flavor_notes: str = Field(default="", max_length=500)
    collection_name: str = Field(default="", max_length=80)
    private_notes: str = Field(default="", max_length=1000)
    meta: dict[str, Any] = Field(default_factory=dict)


class DrinkUpdateBody(BaseModel):
    name: Optional[str] = Field(default=None, max_length=60)
    name_en: Optional[str] = Field(default=None, max_length=80)
    category: Optional[str] = Field(default=None, max_length=32)
    is_alcoholic: Optional[bool] = None
    abv: Optional[float] = None
    serving_ml: Optional[int] = None
    std_units: Optional[float] = None
    flavor_notes: Optional[str] = Field(default=None, max_length=500)
    collection_name: Optional[str] = Field(default=None, max_length=80)
    private_notes: Optional[str] = Field(default=None, max_length=1000)
    meta: Optional[dict[str, Any]] = None
    archived: Optional[bool] = None


class ProfileUpdateBody(BaseModel):
    tolerance: Optional[float] = None
    decay_per_hour: Optional[float] = None
    max_level: Optional[float] = None
    tiers: Optional[list[dict[str, Any]]] = None
    tier_updates: Optional[dict[str, str]] = None


class SessionStartBody(BaseModel):
    mode: str = Field(default="solo", max_length=32)
    space_type: str = Field(default="solo", max_length=32)
    space_id: str = Field(default="", max_length=200)
    title: str = Field(default="", max_length=80)
    participants: Optional[list[str]] = None
    create_new_room: bool = False
    opener: Optional[str] = None
    opener_context: str = Field(default="", max_length=300)


class OfferBody(BaseModel):
    target_actor: str = Field(min_length=1, max_length=64)
    drink_id: str = ""
    drink_name: str = ""
    note: str = Field(default="", max_length=240)


class DrinkActionBody(BaseModel):
    actor_id: str = Field(default="user", max_length=64)
    drink_id: str = ""
    drink_name: str = ""
    custom_drink_name: str = Field(default="", max_length=60)
    event_type: str = Field(default="drink", max_length=24)
    note: str = Field(default="", max_length=240)


class DeclineBody(BaseModel):
    actor_id: str = Field(default="user", max_length=64)
    reason: str = Field(default="", max_length=240)


class ToastBody(BaseModel):
    actor_id: str = Field(default="user", max_length=64)
    target_actor: str = Field(default="", max_length=64)
    note: str = Field(default="", max_length=240)


class SeatBody(BaseModel):
    actor_id: str = Field(min_length=1, max_length=64)
    sync_chatroom_member: bool = True
    remove_from_chatroom: bool = False
    reason: str = Field(default="", max_length=240)


class EndSessionBody(BaseModel):
    summary_note: str = Field(default="", max_length=500)


class SoberBody(BaseModel):
    session_id: str = ""
    drink_id: str = ""
    amount: Optional[float] = None
    note: str = Field(default="", max_length=240)


@router.get("/cellar")
async def cellar_page():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@router.get("/api/cellar/overview")
async def api_cellar_overview():
    return await overview_payload()


@router.get("/api/cellar/spaces")
async def api_cellar_spaces():
    return {"ok": True, "enabled": is_cellar_enabled(), **(await list_linkable_spaces())}


@router.get("/api/cellar/drinks")
async def api_list_drinks(
    include_archived: bool = Query(default=False),
    category: str = Query(default="", max_length=32),
):
    return {
        "ok": True,
        "enabled": is_cellar_enabled(),
        "drinks": await list_drinks(include_archived=include_archived, category=category),
    }


@router.post("/api/cellar/drinks")
async def api_create_drink(body: DrinkCreateBody):
    try:
        payload = body.model_dump(exclude_none=True)
        drink = await create_drink(payload, creator_id="user")
        return {"ok": True, "drink": drink}
    except CellarStateError as exc:
        _raise_http(exc)


@router.patch("/api/cellar/drinks/{drink_id}")
async def api_update_drink(drink_id: str, body: DrinkUpdateBody):
    try:
        payload = body.model_dump(exclude_none=True)
        drink = await update_drink(drink_id, payload)
        return {"ok": True, "drink": drink}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/drinks/{drink_id}/image")
async def api_upload_drink_image(drink_id: str, file: UploadFile = File(...)):
    try:
        data = await file.read()
        drink = await save_drink_image(drink_id, data)
        return {"ok": True, "drink": drink}
    except CellarStateError as exc:
        _raise_http(exc)


@router.get("/api/cellar/images/{filename}")
async def api_get_drink_image(filename: str):
    try:
        path = get_drink_image_path(filename)
        return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})
    except CellarStateError as exc:
        _raise_http(exc)


@router.get("/api/cellar/residents/{actor_id}")
async def api_get_resident_cellar_state(actor_id: str):
    try:
        return {
            "ok": True,
            "enabled": is_cellar_enabled(),
            "profile": await get_actor_profile(actor_id),
            "intoxication": await get_actor_intoxication(actor_id, include_recent_drinks=True),
        }
    except CellarStateError as exc:
        _raise_http(exc)


@router.put("/api/cellar/residents/{actor_id}/profile")
async def api_update_resident_profile(actor_id: str, body: ProfileUpdateBody):
    if not is_cellar_enabled():
        raise HTTPException(status_code=403, detail="不知归酒窖当前已停用")
    try:
        profile = await update_actor_profile(
            actor_id,
            updated_by="user",
            tolerance=body.tolerance,
            decay_per_hour=body.decay_per_hour,
            max_level=body.max_level,
            tiers=body.tiers,
            tier_updates=body.tier_updates,
        )
        return {"ok": True, "profile": profile}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/residents/{actor_id}/profile/restore")
async def api_restore_resident_profile(actor_id: str):
    if not is_cellar_enabled():
        raise HTTPException(status_code=403, detail="不知归酒窖当前已停用")
    try:
        profile = await restore_previous_profile(actor_id, updated_by="user")
        return {"ok": True, "profile": profile}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/residents/{actor_id}/sober")
async def api_sober_resident(actor_id: str, body: SoberBody):
    try:
        result = await sober_resident_action(
            actor_id,
            session_id=body.session_id,
            drink_id=body.drink_id,
            amount=body.amount,
            note=body.note,
        )
        return {"ok": True, **result}
    except CellarStateError as exc:
        _raise_http(exc)


@router.get("/api/cellar/sessions")
async def api_list_sessions(
    status: str = Query(default="", max_length=16),
    limit: int = Query(default=30, ge=1, le=100),
):
    return {
        "ok": True,
        "enabled": is_cellar_enabled(),
        "sessions": await list_sessions(status=status, limit=limit),
    }


@router.get("/api/cellar/sessions/active")
async def api_active_session_for_space(
    space_type: str = Query(default="", max_length=32),
    space_id: str = Query(default="", max_length=200),
):
    if not is_cellar_enabled():
        return {"ok": True, "enabled": False, "session": None}
    session = await get_active_session_for_space(space_type, space_id)
    return {"ok": True, "enabled": True, "session": session}


@router.get("/api/cellar/sessions/{session_id}")
async def api_get_session(session_id: str):
    session = await get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="酒局不存在")
    return {"ok": True, "enabled": is_cellar_enabled(), "session": session}


@router.post("/api/cellar/sessions")
async def api_start_session(body: SessionStartBody):
    try:
        session = await start_session(
            mode=body.mode,
            space_type=body.space_type,
            space_id=body.space_id,
            title=body.title,
            participants=body.participants,
            create_new_room=body.create_new_room,
            started_by="user",
            opener=body.opener,
            opener_context=body.opener_context,
        )
        return {"ok": True, "session": session}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/sessions/{session_id}/offer")
async def api_offer_drink(session_id: str, body: OfferBody):
    try:
        res = await offer_drink(
            session_id,
            from_actor="user",
            target_actor=body.target_actor,
            drink_id=body.drink_id,
            drink_name=body.drink_name,
            note=body.note,
        )
        return {"ok": True, **res}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/sessions/{session_id}/drink")
async def api_drink(session_id: str, body: DrinkActionBody):
    # Web 端身份为 user：禁止前端直接替 AI 居民“强行灌酒”，居民只通过自主动作决定是否饮用。
    if body.actor_id != "user":
        raise HTTPException(
            status_code=403,
            detail="请用点酒把饮品放到居民面前，由居民自主决定是否喝下",
        )
    try:
        res = await consume_drink(
            session_id,
            actor_id="user",
            drink_id=body.drink_id,
            drink_name=body.drink_name,
            custom_user_drink_name=body.custom_drink_name,
            event_type=body.event_type if body.event_type in ("drink", "swap", "refill") else "drink",
            note=body.note,
        )
        return {"ok": True, **res}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/sessions/{session_id}/decline")
async def api_decline_offer(session_id: str, body: DeclineBody):
    if body.actor_id != "user":
        raise HTTPException(status_code=403, detail="居民是否拒绝饮品由其自主决定")
    try:
        res = await decline_offer(session_id, actor_id="user", reason=body.reason)
        return {"ok": True, **res}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/sessions/{session_id}/toast")
async def api_toast(session_id: str, body: ToastBody):
    if body.actor_id != "user":
        raise HTTPException(status_code=403, detail="仅能以自己的身份发起碰杯")
    try:
        res = await toast_actors(
            session_id,
            actor_id="user",
            target_actor=body.target_actor,
            note=body.note,
        )
        return {"ok": True, **res}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/sessions/{session_id}/join")
async def api_join_seat(session_id: str, body: SeatBody):
    try:
        res = await join_seat(
            session_id,
            actor_id=body.actor_id,
            sync_chatroom_member=body.sync_chatroom_member,
        )
        return {"ok": True, **res}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/sessions/{session_id}/leave")
async def api_leave_seat(session_id: str, body: SeatBody):
    try:
        res = await leave_seat(
            session_id,
            actor_id=body.actor_id,
            remove_from_chatroom=body.remove_from_chatroom,
            reason=body.reason,
        )
        return {"ok": True, **res}
    except CellarStateError as exc:
        _raise_http(exc)


@router.post("/api/cellar/sessions/{session_id}/end")
async def api_end_session(session_id: str, body: EndSessionBody = EndSessionBody()):
    try:
        res = await end_session(
            session_id,
            ended_by="user",
            summary_note=body.summary_note,
        )
        return {"ok": True, **res}
    except CellarStateError as exc:
        _raise_http(exc)


def install(app) -> None:
    app.include_router(router)
    if STATIC_DIR.is_dir():
        app.mount("/cellar-assets", _NoStoreAssets(directory=str(STATIC_DIR)), name="cellar-assets")
