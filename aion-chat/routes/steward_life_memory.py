"""指定管家私聊的生活记忆管理与手动整理；不开放普通记忆库作用域。"""
import asyncio
import json
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

import life_diary
import memory_store
import steward
import steward_life_memory as life
from database import get_db

router = APIRouter()
ROOT = "/api/chatroom/rooms/{room_id}/life-memories"


@router.get("/life-memory", include_in_schema=False)
async def page():
    return FileResponse(Path(__file__).resolve().parents[1] / "static" / "steward-life-memory.html",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


async def _actor(db, room):
    actor = await life.room_actor(db, room)
    if not actor:
        raise HTTPException(404, "这不是当前管家的私聊")
    return actor


def _card(row):
    item = dict(row)
    item.pop("source_msg_id")
    item["valid"] = item.pop("archive_state") == "active"
    return item


async def _find(db, room, actor, memory_id):
    rows = await memory_store.fetch_steward_life_cards(db, actor, room, ids=[memory_id])
    if not rows:
        raise HTTPException(404, "这张生活记忆卡不存在")
    return rows[0]


@router.get(ROOT)
async def list_cards(room_id: str, category: str = "", q: Annotated[str, Query(max_length=200)] = "",
                     order: Literal["newest", "oldest"] = "newest",
                     page: Annotated[int, Query(ge=1, le=1000000)] = 1):
    if category and category not in life.CATEGORIES:
        raise HTTPException(400, "未知的生活记忆分类")
    size = 20
    async with get_db() as db:
        await db.execute("BEGIN")
        actor = await _actor(db, room_id)
        rows, total = await memory_store.list_steward_life_cards(
            db, actor, room_id, category=category, query=q.strip(), oldest=order == "oldest",
            offset=(page - 1) * size, size=size,
        )
    return {"items": [_card(row) for row in rows], "total": total, "page_size": size,
            "categories": life.CATEGORIES}


@router.get(ROOT + "/{memory_id}")
async def detail(room_id: str, memory_id: str):
    async with get_db() as db:
        await db.execute("BEGIN")
        actor = await _actor(db, room_id)
        row = await _find(db, room_id, actor, memory_id)
        ids = json.loads(row["source_msg_id"])
        sources = await life.original_messages(db, actor, room_id, ids)
    return {"item": _card(row), "sources": sources, "missing_sources": len(ids) - len(sources)}


class CardEdit(BaseModel):
    title: str = Field(max_length=life.MAX_TITLE)
    content: str = Field(max_length=life.MAX_CONTENT)
    scenarios: str = Field("", max_length=life.MAX_SCENARIOS)
    revision: int = Field(ge=1)

    @field_validator("title", "content", "scenarios")
    @classmethod
    def normalize(cls, value, info):
        value = value.strip()
        if info.field_name != "scenarios" and not value:
            raise ValueError("标题和正文不能为空")
        return value


def _check_revision(row, revision):
    if row["revision"] != revision:
        raise HTTPException(409, "记忆卡已在别处修改，请重新打开后再试")


@router.put(ROOT + "/{memory_id}")
async def edit_card(room_id: str, memory_id: str, body: CardEdit):
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        actor = await _actor(db, room_id)
        row = await _find(db, room_id, actor, memory_id)
        _check_revision(row, body.revision)
        await memory_store.edit_steward_life_card(db, row, actor, room_id, title=body.title,
                                                  content=body.content, scenarios=body.scenarios)
        await db.commit()
    return {"ok": True}


@router.delete(ROOT + "/{memory_id}")
async def remove_card(room_id: str, memory_id: str, revision: int = Query(ge=1)):
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        actor = await _actor(db, room_id)
        row = await _find(db, room_id, actor, memory_id)
        _check_revision(row, revision)
        await memory_store.delete_steward_life_card(db, actor, room_id, memory_id)
        await db.commit()
    return {"ok": True}


@router.post("/api/chatroom/rooms/{room_id}/steward/organize")
async def organize_steward_now(room_id: str):
    """管家私聊统一手动整理：独立触发生活记忆整理与事务日记整理，分别返回结果。"""
    await life_diary.ensure_schema()
    async with get_db() as db:
        await db.execute("BEGIN")
        await _actor(db, room_id)
    if not life_diary.enabled():
        raise HTTPException(409, "请先开启生活日记")

    life_res, diary_res = await asyncio.gather(
        life.organize_now(room_id),
        steward.organize_now(room_id),
        return_exceptions=True,
    )
    if isinstance(life_res, Exception):
        life_res = {
            "status": "failed",
            "processed_messages": 0,
            "created_cards": 0,
            "failed_messages": 0,
            "message": "生活记忆整理失败，请稍后重试",
        }
    if isinstance(diary_res, Exception):
        diary_res = {
            "status": "failed",
            "processed_messages": 0,
            "diary_written": 0,
            "failed_messages": 0,
            "receipt_sent": False,
            "message": "事务日记整理失败，请稍后重试",
        }
    ok = life_res.get("status") != "failed" or diary_res.get("status") != "failed"
    return {
        "ok": ok,
        "life_memory": life_res,
        "transaction_diary": diary_res,
    }
