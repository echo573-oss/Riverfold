"""书页接口：两部作品各自挂在自己的前缀下，接口形状相同。"""
from __future__ import annotations

from typing import Literal

import aiosqlite
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from narrative import digest, sources, store
from narrative.store import ChapterWrite, RestoreWrite
from narrative.works import NarrativeWork


class ContinueRecentRequest(BaseModel):
    days: int = Field(default=3, ge=1, le=14)


class GroupCreate(BaseModel):
    kind: Literal["volume", "theme"]
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=4000)


class GroupUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=4000)


class PlacementWrite(BaseModel):
    volume_id: str | None = Field(default=None, max_length=80)
    theme_ids: list[str] = Field(default_factory=list, max_length=60)


class FrontispieceWrite(BaseModel):
    content: str = Field(default="", max_length=12000)
    expected_version: int | None = Field(default=None, ge=1)


class FrontispieceRestore(BaseModel):
    version: int = Field(ge=1)
    expected_version: int = Field(ge=1)


async def set_placement(work: NarrativeWork, chapter_id: str, body: PlacementWrite) -> dict:
    """知手动整理：一篇只进一卷（可挪卷），主题按勾选结果增删。"""
    async with store.connect() as db:
        await store.ensure_schema(db, work)
        await db.execute("BEGIN IMMEDIATE")
        try:
            await store.find_chapter(db, work, chapter_id)
            groups = {g["id"]: g for g in await store.list_groups(db, work)}
            current = await store.chapter_placement(db, work, chapter_id)
            wanted_volume = body.volume_id or None
            if wanted_volume and groups.get(wanted_volume, {}).get("kind") != store.VOLUME:
                raise HTTPException(422, "没有找到这一卷")
            if current["volume"] and current["volume"]["id"] != wanted_volume:
                await store.remove_member(db, work, current["volume"]["id"], chapter_id,
                                          actor=store.USER_ACTOR, origin="manual")
            if wanted_volume and (not current["volume"] or current["volume"]["id"] != wanted_volume):
                await store.add_member(db, work, wanted_volume, chapter_id, actor=store.USER_ACTOR,
                                       origin="manual", move_volume=True)
            wanted_themes = list(dict.fromkeys(body.theme_ids))
            if any(groups.get(tid, {}).get("kind") != store.THEME for tid in wanted_themes):
                raise HTTPException(422, "没有找到这个主题")
            have = {t["id"] for t in current["themes"]}
            for tid in have - set(wanted_themes):
                await store.remove_member(db, work, tid, chapter_id, actor=store.USER_ACTOR, origin="manual")
            for tid in wanted_themes:
                if tid not in have:
                    await store.add_member(db, work, tid, chapter_id, actor=store.USER_ACTOR, origin="manual")
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        placement = await store.chapter_placement(db, work, chapter_id)
    await store.notify(work, "index_updated", chapter_id)
    return placement


def build_router(work: NarrativeWork, *, sync_digest) -> APIRouter:
    """sync_digest：先跑一次该作者的记忆整理（强制叙事评估），返回整理结果。"""
    router = APIRouter(prefix=work.api_prefix, tags=[work.id])

    @router.get("/navigation")
    async def get_navigation():
        async with store.connect() as db:
            nav = await store.navigation(db, work)
            await db.commit()
        return nav

    @router.get("/chapters")
    async def list_chapters(q: str = Query(default="", max_length=200), include_archived: bool = False,
                            limit: int = Query(default=100, ge=1, le=300), offset: int = Query(default=0, ge=0)):
        return await store.list_chapters(work, q=q, include_archived=include_archived, limit=limit, offset=offset)

    @router.get("/memory-search")
    async def search_memories(q: str = Query(default="", max_length=150)):
        if len(q.strip()) < 2:
            return {"items": []}
        async with store.connect() as db:
            return {"items": await sources.search_memories(db, work, q.strip())}

    @router.post("/chapters", status_code=201)
    async def create_chapter(body: ChapterWrite):
        return await store.create_chapter(work, body)

    @router.get("/chapters/{chapter_id}")
    async def get_chapter(chapter_id: str):
        return await store.get_chapter(work, chapter_id)

    @router.put("/chapters/{chapter_id}")
    async def update_chapter(chapter_id: str, body: ChapterWrite):
        return await store.update_chapter(work, chapter_id, body)

    @router.get("/chapters/{chapter_id}/revisions")
    async def list_revisions(chapter_id: str):
        return await store.list_revisions(work, chapter_id)

    @router.post("/chapters/{chapter_id}/restore")
    async def restore_chapter(chapter_id: str, body: RestoreWrite):
        return await store.restore_chapter(work, chapter_id, body)

    @router.put("/chapters/{chapter_id}/placement")
    async def put_placement(chapter_id: str, body: PlacementWrite):
        return await set_placement(work, chapter_id, body)

    @router.post("/groups", status_code=201)
    async def create_group(body: GroupCreate):
        async with store.connect() as db:
            await store.ensure_schema(db, work)
            group, created = await store.create_group(db, work, kind=body.kind, title=body.title,
                                                      description=body.description, actor=store.USER_ACTOR,
                                                      origin="manual")
            await db.commit()
        await store.notify(work, "index_updated")
        return {**group, "created": created}

    @router.put("/groups/{group_id}")
    async def update_group(group_id: str, body: GroupUpdate):
        async with store.connect() as db:
            await store.ensure_schema(db, work)
            try:
                group = await store.update_group(db, work, group_id, actor=store.USER_ACTOR, origin="manual",
                                                 title=body.title, description=body.description)
                await db.commit()
            except aiosqlite.IntegrityError as exc:
                raise HTTPException(409, "已经有同名的卷或主题") from exc
        if not group:
            raise HTTPException(404, "没有找到这一组")
        await store.notify(work, "index_updated")
        return group

    @router.get("/digest/status")
    async def get_status():
        return await digest.status(work)

    @router.post("/digest/sync")
    async def sync_digest_route():
        result = await sync_digest()
        generation = result.get("river_generation") or result.get("narrative_generation") or {}
        if not generation.get("run") and not generation.get("written") and not generation.get("reflection_added"):
            pending = await digest.continue_pending(work)
            if pending.get("run") or pending.get("chunks"):
                result = {**result, "narrative_generation": pending, "message": pending.get("message") or result.get("message")}
        return {**result, "river_status": await digest.status(work)}

    @router.post("/digest/continue-recent")
    async def continue_recent(body: ContinueRecentRequest | None = None):
        result = await digest.continue_recent(work, days=body.days if body else 3)
        return {**result, "river_status": await digest.status(work)}

    if work.frontispiece:
        @router.get("/frontispiece")
        async def get_frontispiece():
            async with store.connect() as db:
                await store.ensure_schema(db, work)
                front = await store.get_frontispiece(db, work)
                await db.commit()
            return front or {"id": store.FRONTISPIECE_ID, "title": store.FRONTISPIECE_TITLE, "content": "",
                             "version": 0, "updated_by": "", "updated_at": 0}

        @router.put("/frontispiece")
        async def put_frontispiece(body: FrontispieceWrite):
            async with store.connect() as db:
                await store.ensure_schema(db, work)
                await db.execute("BEGIN IMMEDIATE")
                try:
                    front = await store.save_frontispiece(db, work, content=body.content, actor=store.USER_ACTOR,
                                                          origin="manual", expected_version=body.expected_version)
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            await store.notify(work, "frontispiece_updated")
            return front

        @router.get("/frontispiece/revisions")
        async def frontispiece_history():
            async with store.connect() as db:
                await store.ensure_schema(db, work)
                front = await store.get_frontispiece(db, work)
                items = await store.frontispiece_revisions(db, work)
                await db.commit()
            return {"current_version": (front or {}).get("version", 0),
                    "items": [{k: v for k, v in item.items() if k != "content"} for item in items]}

        @router.post("/frontispiece/restore")
        async def restore_frontispiece(body: FrontispieceRestore):
            async with store.connect() as db:
                await store.ensure_schema(db, work)
                items = {item["version"]: item for item in await store.frontispiece_revisions(db, work)}
                if body.version not in items:
                    raise HTTPException(404, "没有找到这个历史版本")
                await db.execute("BEGIN IMMEDIATE")
                try:
                    front = await store.save_frontispiece(db, work, content=items[body.version]["content"],
                                                          actor=store.USER_ACTOR, origin="manual",
                                                          expected_version=body.expected_version,
                                                          reason=f"恢复第 {body.version} 版")
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            await store.notify(work, "frontispiece_updated")
            return front

    return router
