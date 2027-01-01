"""通用人格测试窗口 HTTP / SSE 路由（岚与 Lumi 共用同一套实验核心接口）。"""
from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import persona_lab_adapters  # noqa: F401 - 确保内置人格适配器完成注册
from persona_lab_autochat import (
    get_auto_chat_status,
    human_takeover,
    pause_auto_chat,
    resume_auto_chat,
    start_auto_chat,
    stop_auto_chat,
)
from persona_lab_core import (
    cancel_lab_generation,
    clone_lab_window,
    create_lab_window,
    delete_lab_window,
    get_lab_window,
    get_model_lab_capabilities,
    get_persona_adapter,
    get_window_usage_summary,
    is_lab_generating,
    list_lab_logs,
    list_lab_messages,
    list_lab_models,
    list_lab_windows,
    list_persona_adapters,
    regenerate_lab_last_turn_stream,
    rename_lab_window,
    reply_pending_lab_turn_stream,
    run_lab_turn_stream,
    update_lab_window_config,
)

router = APIRouter(prefix="/api/persona-lab", tags=["persona-lab"])


class CreateWindowBody(BaseModel):
    persona_id: str = Field(..., min_length=1, max_length=64)
    title: str = Field(default="", max_length=100)
    config_overrides: dict[str, Any] = Field(default_factory=dict)


class UpdateConfigBody(BaseModel):
    config_overrides: dict[str, Any] = Field(default_factory=dict)


class RenameWindowBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)


class CloneWindowBody(BaseModel):
    title: str = Field(default="", max_length=100)
    config_overrides: dict[str, Any] = Field(default_factory=dict)


class SendLabMessageBody(BaseModel):
    content: str = Field(..., min_length=1, max_length=40000)


class StartAutoChatBody(BaseModel):
    agent_model_key: str = Field(default="", max_length=128)
    agent_prompt: str = Field(default="", max_length=12000)
    guidance: str = Field(default="", max_length=12000)
    opening_message: str = Field(default="", max_length=12000)
    max_rounds: int = Field(default=5, ge=1, le=50)
    append_rounds: bool = Field(default=False)
    reasoning_effort: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


class ResumeAutoChatBody(BaseModel):
    additional_rounds: Optional[int] = Field(default=None, ge=1, le=50)


class TimeTravelReflowBody(BaseModel):
    model_key: Optional[str] = Field(default=None, max_length=128)


class TimeTravelLetterBody(BaseModel):
    prompt_hint: str = Field(default="", max_length=240)
    context_limit: Optional[int] = Field(default=None, ge=4, le=120)
    auto_run: bool = Field(default=True)
    background: bool = Field(default=True)


@router.get("/personas")
async def api_list_personas():
    return {
        "personas": list_persona_adapters(),
        "models": list_lab_models(),
    }


@router.get("/models")
async def api_list_models():
    return {"models": list_lab_models()}


@router.get("/models/{model_key}/capabilities")
async def api_model_capabilities(model_key: str):
    return get_model_lab_capabilities(model_key)


@router.get("/windows")
async def api_list_windows(persona_id: Optional[str] = Query(default=None)):
    if persona_id:
        try:
            get_persona_adapter(persona_id)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    windows = await list_lab_windows(persona_id=persona_id)
    for w in windows:
        w["is_generating"] = is_lab_generating(w["id"])
    return {"windows": windows}


@router.post("/windows")
async def api_create_window(body: CreateWindowBody):
    try:
        window = await create_lab_window(
            body.persona_id,
            title=body.title,
            config_overrides=body.config_overrides,
        )
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"window": window}


@router.get("/windows/{window_id}")
async def api_get_window(window_id: str):
    window = await get_lab_window(window_id)
    if not window:
        raise HTTPException(status_code=404, detail="测试窗口不存在")
    adapter = get_persona_adapter(window["persona_id"])
    window["is_generating"] = is_lab_generating(window_id)
    usage_summary = await get_window_usage_summary(window_id)
    return {
        "window": window,
        "display_name": adapter.get_display_name(),
        "formal_config": adapter.get_formal_config(),
        "usage_summary": usage_summary,
    }


@router.put("/windows/{window_id}/config")
async def api_update_config(window_id: str, body: UpdateConfigBody):
    try:
        window = await update_lab_window_config(window_id, body.config_overrides)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"window": window}


@router.put("/windows/{window_id}/title")
async def api_rename_window(window_id: str, body: RenameWindowBody):
    try:
        window = await rename_lab_window(window_id, body.title)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"window": window}


@router.post("/windows/{window_id}/clone")
async def api_clone_window(window_id: str, body: CloneWindowBody):
    try:
        window = await clone_lab_window(
            window_id,
            title=body.title,
            config_overrides=body.config_overrides,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"window": window}


@router.delete("/windows/{window_id}")
async def api_delete_window(window_id: str):
    try:
        await stop_auto_chat(window_id, reason="窗口已删除")
    except KeyError:
        pass
    deleted = await delete_lab_window(window_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="测试窗口不存在")
    return {"ok": True}


@router.get("/windows/{window_id}/messages")
async def api_list_messages(
    window_id: str,
    offset: Optional[int] = Query(default=None, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
):
    window = await get_lab_window(window_id)
    if not window:
        raise HTTPException(status_code=404, detail="测试窗口不存在")
    messages = await list_lab_messages(window_id, offset=offset, limit=limit)
    return {
        "window_id": window_id,
        "messages": messages,
        "total": window.get("message_count", len(messages)),
    }


@router.get("/windows/{window_id}/logs")
async def api_list_logs(window_id: str, limit: int = Query(default=100, ge=1, le=300)):
    window = await get_lab_window(window_id)
    if not window:
        raise HTTPException(status_code=404, detail="测试窗口不存在")
    logs = await list_lab_logs(window_id, limit=limit)
    usage_summary = await get_window_usage_summary(window_id)
    return {
        "window_id": window_id,
        "logs": logs,
        "usage_summary": usage_summary,
    }


def _sse_pack(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@router.post("/windows/{window_id}/messages/stream")
async def api_send_message_stream(window_id: str, body: SendLabMessageBody):
    window = await get_lab_window(window_id)
    if not window:
        raise HTTPException(status_code=404, detail="测试窗口不存在")
    # 人工接管：真人发消息前先立即暂停自动代聊，绝不与 Agent 并发抢发
    await human_takeover(window_id)

    async def _gen():
        try:
            async for ev in run_lab_turn_stream(window_id, body.content, source="human"):
                yield _sse_pack(ev)
        except ValueError as exc:
            yield _sse_pack({"type": "error", "error": str(exc)})
        except Exception as exc:
            yield _sse_pack({"type": "error", "error": str(exc)})

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/windows/{window_id}/regenerate/stream")
async def api_regenerate_stream(window_id: str):
    window = await get_lab_window(window_id)
    if not window:
        raise HTTPException(status_code=404, detail="测试窗口不存在")

    async def _gen():
        try:
            async for ev in regenerate_lab_last_turn_stream(window_id):
                yield _sse_pack(ev)
        except ValueError as exc:
            yield _sse_pack({"type": "error", "error": str(exc)})
        except Exception as exc:
            yield _sse_pack({"type": "error", "error": str(exc)})

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/windows/{window_id}/reply-pending/stream")
async def api_reply_pending_stream(window_id: str):
    window = await get_lab_window(window_id)
    if not window:
        raise HTTPException(status_code=404, detail="测试窗口不存在")

    async def _gen():
        try:
            async for ev in reply_pending_lab_turn_stream(window_id):
                yield _sse_pack(ev)
        except ValueError as exc:
            yield _sse_pack({"type": "error", "error": str(exc)})
        except Exception as exc:
            yield _sse_pack({"type": "error", "error": str(exc)})

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/windows/{window_id}/abort")
async def api_abort_generation(window_id: str):
    window = await get_lab_window(window_id)
    if not window:
        raise HTTPException(status_code=404, detail="测试窗口不存在")
    cancelled = cancel_lab_generation(window_id)
    return {"ok": True, "cancelled": cancelled}


@router.get("/windows/{window_id}/auto-chat/status")
async def api_auto_chat_status(window_id: str):
    try:
        return await get_auto_chat_status(window_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/windows/{window_id}/auto-chat/start")
async def api_auto_chat_start(window_id: str, body: StartAutoChatBody):
    try:
        return await start_auto_chat(
            window_id,
            body.model_dump(exclude={"append_rounds"}),
            append_rounds=body.append_rounds,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/windows/{window_id}/auto-chat/pause")
async def api_auto_chat_pause(window_id: str):
    try:
        return await pause_auto_chat(window_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/windows/{window_id}/auto-chat/resume")
async def api_auto_chat_resume(window_id: str, body: ResumeAutoChatBody = ResumeAutoChatBody()):
    try:
        return await resume_auto_chat(window_id, additional_rounds=body.additional_rounds)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/windows/{window_id}/time-travel/reflow")
async def api_time_travel_reflow(window_id: str, body: TimeTravelReflowBody = TimeTravelReflowBody()):
    from time_travel_reflow import reflow_time_travel_window

    try:
        return await reflow_time_travel_window(window_id, model_key=body.model_key)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/windows/{window_id}/time-travel/revoke-reflow")
async def api_time_travel_revoke_reflow(window_id: str):
    from time_travel_reflow import revoke_time_travel_reflow

    try:
        return await revoke_time_travel_reflow(window_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/windows/{window_id}/time-travel/letter")
async def api_time_travel_letter(window_id: str, body: TimeTravelLetterBody = TimeTravelLetterBody()):
    from future_letters.aionshome_adapter import trigger_time_travel_reunion_letter

    try:
        opp = await trigger_time_travel_reunion_letter(
            window_id,
            prompt_hint=body.prompt_hint,
            context_limit=body.context_limit,
            auto_run=body.auto_run,
            background=body.background,
        )
        return {
            "ok": True,
            "opportunity": opp,
            "message": "已邀请写一封「重逢来信」，完成后将存入「寄往以后」信箱。",
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/windows/{window_id}/auto-chat/stop")
async def api_auto_chat_stop(window_id: str):
    try:
        return await stop_auto_chat(window_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
