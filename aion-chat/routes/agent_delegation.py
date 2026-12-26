"""本机回环专用的 Agent 委托桥接、成果回传、取消控制与策略配置路由。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from agent_delegation import CAPABILITY_KEY, DEFAULT_EXECUTOR_ID, agent_delegation_mgr
from agent_delegation_policy import PERMISSION_TIERS, evaluate_action_safety
from capabilities import is_capability_enabled
from local_http import require_local_request
from residents import IdentityError


router = APIRouter(
    prefix="/api/agent-delegation",
    tags=["agent-delegation"],
    dependencies=[Depends(require_local_request)],
)


class PollBody(BaseModel):
    executor_id: str = Field(default=DEFAULT_EXECUTOR_ID, max_length=80)


class DispatchedBody(BaseModel):
    task_id: str = Field(min_length=1, max_length=120)
    executor_id: str = Field(default=DEFAULT_EXECUTOR_ID, max_length=80)
    ok: bool = True
    external_session_id: str = Field(default="", max_length=200)
    agy_conversation_id: str = Field(default="", max_length=200)
    error: str = Field(default="", max_length=1000)


class CancelledAckBody(BaseModel):
    task_id: str = Field(min_length=1, max_length=120)
    executor_id: str = Field(default=DEFAULT_EXECUTOR_ID, max_length=80)
    ok: bool = True
    detail: str = Field(default="", max_length=500)


class ReportBody(BaseModel):
    status: str = Field(default="done", max_length=32)
    summary: str = Field(min_length=1, max_length=4000)
    image_path: str = Field(default="", max_length=1000)
    artifact_dir: str = Field(default="", max_length=1000)
    url: str = Field(default="", max_length=1000)
    files: list[str] = Field(default_factory=list)
    round_num: int | None = Field(default=None, ge=1)
    quota_reset_at: float | None = Field(default=None, gt=0, lt=253402214400)


class DelegationRound(BaseModel):
    round_num: int = Field(ge=1)


class GenerationClaim(DelegationRound):
    quote: int | None = Field(default=None, ge=0)


@router.post("/tasks/{task_id}/resume-in-window")
async def resume_in_window(task_id: str, body: DelegationRound):
    try:
        round_num = agent_delegation_mgr.resume_in_window(task_id, body.round_num)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    except IdentityError:
        raise HTTPException(status_code=403, detail="delegation not authorized")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "round_num": round_num}


@router.post("/tasks/{task_id}/claim-generation")
async def claim_generation(task_id: str, body: GenerationClaim):
    try:
        agent_delegation_mgr.claim_generation(task_id, body.round_num, body.quote)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    except IdentityError:
        raise HTTPException(status_code=403, detail="delegation not authorized")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


media_router = APIRouter()


@media_router.get("/api/delegation-media/{message_id}/{task_id}/{filename}")
async def delegation_media(request: Request, message_id: str, task_id: str, filename: str):
    from database import get_db

    if not getattr(request.state, "home_verified_origin", None):
        raise HTTPException(403)
    url = f"/api/delegation-media/{message_id}/{task_id}/{filename}"
    task = agent_delegation_mgr.get_task(task_id)
    path = agent_delegation_mgr.media_path(task_id, filename) if task else None
    if path:
        from residents import PRIMARY

        actor = task["actor"]
        async with get_db() as db:
            row = await (await db.execute(
                "SELECT m.attachments FROM messages m JOIN conversations c ON c.id=m.conv_id "
                "WHERE m.id=? AND m.role='assistant' AND ?=? "
                "UNION ALL SELECT m.attachments FROM chatroom_messages m JOIN chatroom_rooms r "
                "ON r.id=m.room_id WHERE m.id=? AND m.sender=?",
                (message_id, actor, PRIMARY, message_id, actor),
            )).fetchone()
        if row and url in json.loads(row[0] or "[]"):
            return FileResponse(path, headers={"Cache-Control": "private, no-store"})
    raise HTTPException(404)


class CancelRequestBody(BaseModel):
    reason: str = Field(default="用户主动取消", max_length=300)


class ConfigUpdateBody(BaseModel):
    permission_tier: str | None = None
    preauthorized_desktop_actions: dict[str, bool] | None = None
    explicit_grants: dict[str, bool] | None = None
    actor_policies: dict[str, dict[str, Any]] | None = None
    executor_policies: dict[str, dict[str, Any]] | None = None
    limits: dict[str, int] | None = None
    extra_protected_paths: list[str] | None = None


class PolicyCheckBody(BaseModel):
    action_type: str = Field(min_length=1, max_length=64)
    target_paths: list[str] = Field(default_factory=list)
    recursive: bool = False
    force: bool = False
    command_text: str = Field(default="", max_length=2000)


@router.post("/bridge/poll")
async def bridge_poll(body: PollBody | None = None):
    exec_id = (body.executor_id if body else DEFAULT_EXECUTOR_ID).strip() or DEFAULT_EXECUTOR_ID
    agent_delegation_mgr.record_heartbeat(exec_id)
    job = agent_delegation_mgr.poll_next_dispatch(executor_id=exec_id)
    agent_delegation_mgr.resume_reviews(exec_id)
    cfg = agent_delegation_mgr.get_config()
    return {
        "ok": True,
        "enabled": is_capability_enabled(CAPABILITY_KEY),
        "executor_id": exec_id,
        "permission_tier": cfg.get("permission_tier"),
        "artifacts_root": str(agent_delegation_mgr.artifacts_dir),
        "job": job,
    }


@router.post("/bridge/dispatched")
async def bridge_dispatched(body: DispatchedBody):
    agent_delegation_mgr.record_heartbeat(body.executor_id)
    session_id = body.external_session_id or body.agy_conversation_id
    try:
        task = agent_delegation_mgr.mark_dispatched(
            body.task_id,
            ok=body.ok,
            external_session_id=session_id,
            error=body.error,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    return {"ok": True, "task": task}


@router.post("/bridge/cancelled")
async def bridge_cancelled(body: CancelledAckBody):
    agent_delegation_mgr.record_heartbeat(body.executor_id)
    try:
        task = agent_delegation_mgr.mark_cancelled(
            body.task_id,
            ok=body.ok,
            detail=body.detail,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    return {"ok": True, "task": task}


@router.post("/tasks/{task_id}/report")
async def report_task(task_id: str, body: ReportBody):
    try:
        return agent_delegation_mgr.receive_report(
            task_id,
            status=body.status,
            summary=body.summary,
            image_path=body.image_path,
            artifact_dir=body.artifact_dir,
            url=body.url,
            files=body.files,
            round_num=body.round_num,
            quota_reset_at=body.quota_reset_at,
            trigger_review=True,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except IdentityError:
        raise HTTPException(status_code=403, detail="delegation not authorized")


@router.post("/tasks/{task_id}/resume-after-login")
async def resume_after_login(task_id: str):
    try:
        agent_delegation_mgr.resume_after_login(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")
    except IdentityError:
        raise HTTPException(status_code=403, detail="delegation not authorized")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, body: CancelRequestBody | None = None):
    reason = body.reason if body else "用户主动取消"
    try:
        return agent_delegation_mgr.cancel_task(task_id, reason=reason)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found")


@router.get("/status")
async def delegation_status(actor: str = ""):
    cfg = agent_delegation_mgr.get_config()
    return {
        "ok": True,
        "enabled": is_capability_enabled(CAPABILITY_KEY),
        "any_executor_online": agent_delegation_mgr.any_executor_online(),
        "permission_tier": cfg.get("permission_tier"),
        "artifacts_root": str(agent_delegation_mgr.artifacts_dir),
        "executors": agent_delegation_mgr.describe_executors(actor=actor),
        "recent_tasks": agent_delegation_mgr.list_tasks(limit=20, actor=actor),
    }


@router.get("/config")
async def get_delegation_config():
    return {
        "ok": True,
        "config": agent_delegation_mgr.get_config(),
        "tiers": PERMISSION_TIERS,
        "artifacts_root": str(agent_delegation_mgr.artifacts_dir),
    }


@router.put("/config")
async def update_delegation_config(body: ConfigUpdateBody):
    patch = body.model_dump(exclude_none=True)
    updated = agent_delegation_mgr.update_config(patch)
    return {"ok": True, "config": updated}


@router.post("/policy/check")
async def check_policy(body: PolicyCheckBody):
    decision = evaluate_action_safety(
        action_type=body.action_type,
        target_paths=body.target_paths,
        recursive=body.recursive,
        force=body.force,
        command_text=body.command_text,
        config=agent_delegation_mgr.get_config(),
        artifacts_root=agent_delegation_mgr.artifacts_dir,
    )
    return {"ok": True, **decision.to_dict()}
