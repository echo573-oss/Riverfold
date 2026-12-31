"""星空视图的数据：直接从书稿换算成 memory-sky 星图组件认得的结构，不另存一份。

每篇对应一颗星（沿用旧星的 ID，保持原来的星空布局），扉页是灵魂核心，主题是星座，篇章连线是星线。
"""
from __future__ import annotations

import re
from typing import Any

from narrative import store
from narrative.works import NarrativeWork

CORE_ID = "core"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def star_id(chapter: dict[str, Any]) -> str:
    return str(chapter.get("source_key") or chapter["id"])


def _date_of(chapter: dict[str, Any]) -> str:
    found = _DATE.search(str(chapter.get("period_label") or ""))
    if found:
        return found.group(0)
    from datetime import datetime

    ts = float(chapter.get("created_at") or 0)
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts > 0 else ""


def _star_text(chapter: dict[str, Any]) -> str:
    body = str(chapter.get("content") or "").strip()
    later = str(chapter.get("reflection") or "").strip()
    return f"{body}\n\n后来 · {later}" if later else body


async def _read(db, work: NarrativeWork):
    await store.ensure_schema(db, work)
    chapters = [store.decode_chapter(row) for row in await store.fetch_dicts(
        db,
        f"SELECT {store.select_chapter(work)} FROM {work.table('chapters')} "
        "WHERE status <> 'archived' ORDER BY sort_order, created_at, id",
    )]
    front = await store.get_frontispiece(db, work)
    groups = [g for g in await store.list_groups(db, work) if g["kind"] == store.THEME]
    link_rows = await (await db.execute(
        f"SELECT chapter_a, chapter_b, strength FROM {work.table('links')} ORDER BY created_at"
    )).fetchall() if work.star_view else []
    return chapters, front, groups, link_rows


async def sky_data(work: NarrativeWork, db=None) -> dict[str, Any]:
    """db 给定时在调用方的连接（含未提交的事务）里读，用于切换前的核对。"""
    if db is None:
        async with store.connect() as own:
            chapters, front, groups, link_rows = await _read(own, work)
    else:
        chapters, front, groups, link_rows = await _read(db, work)
    by_chapter = {ch["id"]: star_id(ch) for ch in chapters}
    nodes: list[dict[str, Any]] = [{
        "id": CORE_ID, "kind": "core", "title": (front or {}).get("title") or store.FRONTISPIECE_TITLE,
        "content": (front or {}).get("content") or "",
    }]
    for ch in chapters:
        star = ch.get("star") or store.clean_star({})
        nodes.append({
            "id": by_chapter[ch["id"]], "kind": "event", "chapter_id": ch["id"], "title": ch["title"],
            "date": _date_of(ch), "content": _star_text(ch), "importance": star["importance"],
            "valence": star["valence"], "arousal": star["arousal"],
        })
    links, softlinks = [], []
    for a, b, strength in link_rows:
        if a in by_chapter and b in by_chapter:
            (links if strength == "strong" else softlinks).append([by_chapter[a], by_chapter[b]])
    families = []
    for group in groups:
        members = [by_chapter[cid] for cid in group["chapter_ids"] if cid in by_chapter]
        if members:
            families.append({"id": group["id"], "title": group["title"], "members": members,
                             "description": group["description"]})
    return {"nodes": nodes, "links": links, "softlinks": softlinks, "families": families}
