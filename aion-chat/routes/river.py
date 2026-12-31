"""《河》：岚的共同叙事书稿接口。

书稿、目录、续写与闲时翻看的实现都在 narrative/ 里与《记忆星云》共用；这里只把《河》挂到
/api/river，并保留旧调用方使用的函数名。章节不参与自动记忆召回，也不修改已有原子记忆。
"""
from fastapi import Query

from narrative import sources, store
from narrative.routes import ContinueRecentRequest, build_router
from narrative.store import ChapterWrite, RestoreWrite
from narrative.works import RIVER

SELECT_CHAPTER = store.select_chapter(RIVER)
EDITABLE = store.editable(RIVER)
_decode = store.decode_chapter
_unique_strings = store.unique_strings

__all__ = ["router", "ChapterWrite", "RestoreWrite", "ContinueRecentRequest", "ensure_river_tables"]


async def _sync_digest():
    from memory import manual_digest

    return await manual_digest(force_river=True)


router = build_router(RIVER, sync_digest=_sync_digest)


async def ensure_river_tables(db):
    """在指定数据库连接上确保《河》的书稿、目录与续写记录表存在。"""
    await store.ensure_schema(db, RIVER)


async def _ensure_schema():
    async with store.connect() as db:
        await store.ensure_schema(db, RIVER)
        await db.commit()


async def _linked_memories(db, ids):
    return await sources.linked_memories(db, RIVER, ids)


async def _resolve_source_links(db, refs):
    return await sources.resolve_source_links(db, refs)


async def add_autonomy_margin_note(actor: str, chapter_id: str, version: int, body: str) -> bool:
    return await store.add_margin_note(RIVER, actor, chapter_id, version, body)


async def get_navigation():
    async with store.connect() as db:
        nav = await store.navigation(db, RIVER)
        await db.commit()
    return nav


async def list_chapters(q: str = "", include_archived: bool = False, limit: int = 100, offset: int = 0):
    return await store.list_chapters(RIVER, q=q, include_archived=include_archived, limit=limit, offset=offset)


async def search_memories(q: str = Query(default="", max_length=150)):
    if len(q.strip()) < 2:
        return {"items": []}
    async with store.connect() as db:
        return {"items": await sources.search_memories(db, RIVER, q.strip())}


async def create_chapter(body: ChapterWrite):
    return await store.create_chapter(RIVER, body)


async def get_chapter(chapter_id: str):
    return await store.get_chapter(RIVER, chapter_id)


async def update_chapter(chapter_id: str, body: ChapterWrite):
    return await store.update_chapter(RIVER, chapter_id, body)


async def list_revisions(chapter_id: str):
    return await store.list_revisions(RIVER, chapter_id)


async def restore_chapter(chapter_id: str, body: RestoreWrite):
    return await store.restore_chapter(RIVER, chapter_id, body)
