"""「寄往以后」未来信匣 HTTP 路由。

权限与隔离边界：
- 普通列表/摘要接口只返回公开信封 DTO，绝不返回未拆正文与未解锁随机信的真实时间。
- 拆封与重读受严格服务端门禁保护（未到期返回 423 Locked，非收信人返回 403，情境信未确认返回 409）。
- 导出、导入、写信日活动创建与启停、独立写信机会执行均受本机回环 + Origin 校验（require_local_request）。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from future_letters import (
    CATEGORY_LABEL_EXAMPLES,
    ENVELOPE_COLORS,
    PAPER_STYLES,
    UNLOCK_MODES,
    UNLOCK_MODE_LABELS,
    WAX_SEALS,
    WRITING_MODES,
    WRITING_MODE_LABELS,
    LetterError,
    export_archive_bytes,
    get_module_manifest,
    import_archive_bytes,
)
from future_letters.aionshome_adapter import (
    forward_letter_to_chat,
    get_campaign_manager,
    get_host,
    get_store,
    run_opportunity_and_notify,
)
from local_http import require_local_request

router = APIRouter(prefix="/api/future-letters", tags=["future-letters"])
_audio_synth_locks: dict[tuple[str, str], asyncio.Lock] = {}


def _audio_url(letter_id: str, kind: str, viewer_id: str = "user") -> str:
    qs = f"?viewer_id={viewer_id}" if viewer_id else ""
    return f"/api/future-letters/letters/{letter_id}/audio/{kind}{qs}"


def _raise_http(exc: LetterError) -> None:
    raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message})


class SealLetterBody(BaseModel):
    author_id: str = Field(default="user", min_length=1, max_length=64)
    recipient_id: str = Field(default="user", min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=120)
    epigraph: str = Field(default="", max_length=300)
    body: str = Field(..., min_length=1, max_length=100_000)
    unlock_mode: str = Field(default="free")
    unlock_at: Optional[str] = None
    unlock_window_start: Optional[str] = None
    unlock_window_end: Optional[str] = None
    unlock_condition: str = Field(default="", max_length=300)
    category_label: str = Field(default="", max_length=24)
    visual_style: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: Optional[str] = Field(default=None, max_length=120)


class OpenLetterBody(BaseModel):
    viewer_id: str = Field(default="user", min_length=1, max_length=64)
    confirm_condition: bool = Field(default=False)


class ForwardLetterBody(BaseModel):
    confirm_condition: bool = Field(default=False)


class GenerateLetterAudioBody(BaseModel):
    kind: str = Field(default="body", min_length=1, max_length=32)
    viewer_id: str = Field(default="user", min_length=1, max_length=64)


class CreateCampaignBody(BaseModel):
    title: str = Field(default="", max_length=100)
    actor_id: str = Field(default="aion", min_length=1, max_length=64)
    locked_model_key: str = Field(..., min_length=1, max_length=128)
    preset: str = Field(default="", max_length=40)
    opportunity_count: int = Field(default=3, ge=1, le=30)
    allowed_modes: list[str] = Field(default_factory=list)
    explicit_opportunities: list[dict[str, Any]] = Field(default_factory=list)
    reasoning_effort: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    max_exploration_rounds: int = Field(default=8, ge=1, le=200)
    max_total_model_calls: Optional[int] = Field(default=None, ge=1, le=2000)


class ControlCampaignBody(BaseModel):
    retry_failed: bool = Field(default=False)
    reason: str = Field(default="用户手动暂停", max_length=200)


class CreateOpportunityBody(BaseModel):
    actor_id: str = Field(default="aion", min_length=1, max_length=64)
    writing_mode: str = Field(default="quiet_solitude")
    locked_model_key: str = Field(..., min_length=1, max_length=128)
    prompt_hint: str = Field(default="", max_length=400)
    branch_spec: dict[str, Any] = Field(default_factory=dict)


@router.get("/meta")
async def api_meta():
    host = get_host()
    store = get_store()
    return {
        "manifest": get_module_manifest(),
        "actors": host.list_actors(),
        "models": host.list_available_models(),
        "unlock_modes": list(UNLOCK_MODES),
        "unlock_mode_labels": dict(UNLOCK_MODE_LABELS),
        "category_label_examples": {k: list(v) for k, v in CATEGORY_LABEL_EXAMPLES.items()},
        "writing_modes": [
            {"id": m, "label": WRITING_MODE_LABELS.get(m, m)} for m in WRITING_MODES
        ],
        "visual_presets": {
            "envelope_colors": list(ENVELOPE_COLORS),
            "paper_styles": list(PAPER_STYLES),
            "wax_seals": list(WAX_SEALS),
        },
        "summary": store.get_mailbox_summary(viewer_id="user"),
    }


@router.get("/summary")
async def api_summary(viewer_id: str = Query(default="user")):
    store = get_store()
    return store.get_mailbox_summary(viewer_id=viewer_id)


@router.get("/letters")
async def api_list_letters(
    viewer_id: str = Query(default="user"),
    recipient_id: Optional[str] = Query(default=None),
    author_id: Optional[str] = Query(default=None),
    state: str = Query(default="all"),
    limit: int = Query(default=200, ge=1, le=500),
):
    store = get_store()
    envelopes = store.list_envelopes(
        viewer_id=viewer_id,
        recipient_id=recipient_id,
        author_id=author_id,
        state_filter=state,
        limit=limit,
    )
    return {
        "envelopes": envelopes,
        "summary": store.get_mailbox_summary(viewer_id=viewer_id),
    }


@router.post("/letters", status_code=201)
async def api_seal_letter(body: SealLetterBody):
    host = get_host()
    store = get_store()
    try:
        res = store.seal_letter(
            author_id=body.author_id,
            author_name=host.get_actor_display_name(body.author_id),
            recipient_id=body.recipient_id,
            recipient_name=host.get_actor_display_name(body.recipient_id),
            title=body.title,
            epigraph=body.epigraph,
            body=body.body,
            visual_style=body.visual_style,
            unlock_mode=body.unlock_mode,
            unlock_at=body.unlock_at,
            unlock_window_start=body.unlock_window_start,
            unlock_window_end=body.unlock_window_end,
            unlock_condition=body.unlock_condition,
            category_label=body.category_label,
            writing_mode="manual",
            source_trace={"origin": "human_compose"},
            idempotency_key=body.idempotency_key,
            viewer_id=body.author_id,
        )
    except LetterError as exc:
        _raise_http(exc)
    return res


@router.get("/letters/{letter_id}")
async def api_get_envelope(letter_id: str, viewer_id: str = Query(default="user")):
    store = get_store()
    try:
        return {"envelope": store.get_envelope(letter_id, viewer_id=viewer_id)}
    except LetterError as exc:
        _raise_http(exc)


@router.post("/letters/{letter_id}/open")
async def api_open_letter(letter_id: str, body: OpenLetterBody):
    store = get_store()
    try:
        letter = store.open_letter(
            letter_id,
            viewer_id=body.viewer_id,
            confirm_condition=body.confirm_condition,
        )
    except LetterError as exc:
        _raise_http(exc)
    return {"letter": letter}


@router.post("/letters/{letter_id}/forward")
async def api_forward_letter(letter_id: str, body: ForwardLetterBody = ForwardLetterBody()):
    try:
        return await forward_letter_to_chat(
            letter_id,
            confirm_condition=body.confirm_condition,
        )
    except LetterError as exc:
        _raise_http(exc)


@router.get("/letters/{letter_id}/content")
async def api_read_opened_letter(letter_id: str, viewer_id: str = Query(default="user")):
    store = get_store()
    try:
        letter = store.read_opened_letter(letter_id, viewer_id=viewer_id)
    except LetterError as exc:
        _raise_http(exc)
    return {"letter": letter}


@router.post("/letters/{letter_id}/audio")
async def api_generate_letter_audio(letter_id: str, body: GenerateLetterAudioBody):
    """按需为已拆封信件生成普通全文朗读（body）或专属语音留言（voice_note）。"""
    store = get_store()
    host = get_host()
    viewer_id = body.viewer_id
    try:
        src = store.get_opened_letter_voice_source(letter_id, body.kind, viewer_id=viewer_id)
    except LetterError as exc:
        _raise_http(exc)

    kind = src["kind"]
    url = _audio_url(letter_id, kind, viewer_id)
    try:
        existing = store.find_opened_letter_audio(letter_id, kind, viewer_id=viewer_id)
    except LetterError as exc:
        _raise_http(exc)
    if existing is not None:
        return {"ok": True, "cached": True, "kind": kind, "url": url}

    lock = _audio_synth_locks.setdefault((letter_id, kind), asyncio.Lock())
    async with lock:
        try:
            existing = store.find_opened_letter_audio(letter_id, kind, viewer_id=viewer_id)
        except LetterError as exc:
            _raise_http(exc)
        if existing is not None:
            return {"ok": True, "cached": True, "kind": kind, "url": url}

        tmp_dir = store.attachments_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"{letter_id}_{kind}_{uuid.uuid4().hex[:8]}.mp3"
        try:
            synth_meta = await host.synthesize_letter_audio(
                actor_id=src["author_id"] or src["original_author_id"],
                kind=kind,
                text=src["text"],
                output_path=tmp_path,
            )
            if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
                raise LetterError("audio:empty", "语音生成结果为空", status_code=502)
            store.save_letter_audio(letter_id, kind, tmp_path.read_bytes(), viewer_id=viewer_id)
        except LetterError as exc:
            _raise_http(exc)
        finally:
            tmp_path.unlink(missing_ok=True)

    return {
        "ok": True,
        "cached": False,
        "kind": kind,
        "url": url,
        **(synth_meta if isinstance(synth_meta, dict) else {}),
    }


@router.head("/letters/{letter_id}/audio/{kind}")
@router.get("/letters/{letter_id}/audio/{kind}")
async def api_get_letter_audio(
    letter_id: str,
    kind: str,
    viewer_id: str = Query(default="user"),
):
    store = get_store()
    try:
        path, meta = store.get_opened_letter_audio(letter_id, kind, viewer_id=viewer_id)
    except LetterError as exc:
        _raise_http(exc)
    return FileResponse(
        path,
        media_type=meta.get("mime_type") or "audio/mpeg",
        filename=f"{letter_id}_{kind}.mp3",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/letters/{letter_id}/attachments/{attachment_id}")
async def api_get_attachment(
    letter_id: str,
    attachment_id: str,
    viewer_id: str = Query(default="user"),
    download: bool = Query(default=False),
):
    store = get_store()
    try:
        path, meta = store.get_opened_attachment_file(letter_id, attachment_id, viewer_id=viewer_id)
    except LetterError as exc:
        _raise_http(exc)
    media_type = str(meta.get("mime_type") or "application/octet-stream")
    headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
    if media_type.lower().startswith("image/svg"):
        headers["Content-Security-Policy"] = "default-src 'none'; img-src 'none'; style-src 'unsafe-inline'; sandbox"
    fname = meta.get("filename") or path.name
    if download:
        return FileResponse(
            path,
            media_type=media_type,
            filename=fname,
            headers=headers,
        )
    return FileResponse(
        path,
        media_type=media_type,
        headers=headers,
    )


@router.get("/integrity", dependencies=[Depends(require_local_request)])
async def api_check_integrity():
    return get_store().check_all_integrity()


@router.get("/export", dependencies=[Depends(require_local_request)])
async def api_export_archive():
    store = get_store()
    data, manifest = export_archive_bytes(store)
    stamp = str(manifest.get("exported_at") or "").replace(":", "").replace("-", "")[:15]
    filename = f"future-letters-archive-{stamp or 'export'}.zip"
    return Response(
        content=data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Archive-Letter-Count": str(manifest.get("letter_count", 0)),
        },
    )


@router.post("/import", dependencies=[Depends(require_local_request)])
async def api_import_archive(
    file: UploadFile = File(...),
    identity_map: str = Form(default="{}"),
):
    raw = await file.read()
    try:
        parsed_map = json.loads(identity_map) if identity_map.strip() else {}
        if not isinstance(parsed_map, dict):
            raise ValueError("identity_map 必须是 JSON 对象")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"身份映射表格式无效：{exc}")
    store = get_store()
    try:
        result = import_archive_bytes(store, raw, identity_map=parsed_map)
    except LetterError as exc:
        _raise_http(exc)
    return result


# ── 「写信日」特别活动 & 独立写信机会路由（本机回环 + Origin 保护） ──
@router.get("/campaigns", dependencies=[Depends(require_local_request)])
async def api_list_campaigns():
    store = get_store()
    mgr = get_campaign_manager()
    campaigns = store.list_campaigns(limit=50)
    for c in campaigns:
        c["is_running"] = mgr.is_running(c["id"])
    return {
        "campaigns": campaigns,
        "standalone_opportunities": store.list_standalone_opportunities(limit=50),
    }


@router.post("/campaigns", status_code=201, dependencies=[Depends(require_local_request)])
async def api_create_campaign(body: CreateCampaignBody):
    mgr = get_campaign_manager()
    try:
        campaign = mgr.create_campaign(
            title=body.title,
            actor_id=body.actor_id,
            locked_model_key=body.locked_model_key,
            opportunity_count=body.opportunity_count,
            allowed_modes=body.allowed_modes or None,
            explicit_opportunities=body.explicit_opportunities or None,
            preset=body.preset,
            reasoning_effort=body.reasoning_effort,
            temperature=body.temperature,
            max_tokens=body.max_tokens,
            max_exploration_rounds=body.max_exploration_rounds,
            max_total_model_calls=body.max_total_model_calls,
        )
    except LetterError as exc:
        _raise_http(exc)
    return {"campaign": campaign}


@router.get("/campaigns/{campaign_id}", dependencies=[Depends(require_local_request)])
async def api_get_campaign(campaign_id: str):
    store = get_store()
    mgr = get_campaign_manager()
    campaign = store.get_campaign(campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="写信活动不存在")
    campaign["is_running"] = mgr.is_running(campaign_id)
    return {"campaign": campaign}


@router.post("/campaigns/{campaign_id}/start", dependencies=[Depends(require_local_request)])
async def api_start_campaign(campaign_id: str, body: ControlCampaignBody = ControlCampaignBody()):
    mgr = get_campaign_manager()
    try:
        campaign = mgr.start_campaign_background(campaign_id, retry_failed=body.retry_failed)
    except LetterError as exc:
        _raise_http(exc)
    campaign["is_running"] = mgr.is_running(campaign_id)
    return {"campaign": campaign}


@router.post("/campaigns/{campaign_id}/pause", dependencies=[Depends(require_local_request)])
async def api_pause_campaign(campaign_id: str, body: ControlCampaignBody = ControlCampaignBody()):
    mgr = get_campaign_manager()
    try:
        campaign = mgr.pause_campaign(campaign_id, reason=body.reason or "用户手动暂停")
    except LetterError as exc:
        _raise_http(exc)
    campaign["is_running"] = mgr.is_running(campaign_id)
    return {"campaign": campaign}


@router.post("/opportunities", status_code=201, dependencies=[Depends(require_local_request)])
async def api_create_opportunity(body: CreateOpportunityBody):
    host = get_host()
    store = get_store()
    try:
        spec = host.validate_locked_model(body.locked_model_key)
    except Exception as exc:
        raise HTTPException(status_code=422, detail={"code": "model:unavailable", "message": str(exc)})
    opp = store.create_standalone_opportunity(
        actor_id=body.actor_id,
        writing_mode=body.writing_mode,
        locked_model_key=spec["model_key"],
        prompt_hint=body.prompt_hint,
        branch_spec=body.branch_spec,
        origin="manual",
    )
    return {"opportunity": opp}


@router.post("/opportunities/{opportunity_id}/run", dependencies=[Depends(require_local_request)])
async def api_run_opportunity(opportunity_id: str):
    try:
        opp = await run_opportunity_and_notify(opportunity_id, raise_on_error=True)
    except LetterError as exc:
        _raise_http(exc)
    if not opp:
        raise HTTPException(status_code=404, detail={"code": "opportunity:notFound", "message": "写信机会不存在"})
    return {"opportunity": opp}
