"""闲时翻看：作者随手翻开自己书里的一篇，可以只是重温，也可以留下札记或顺手整理目录。

翻看首先是休闲；整理只是读的时候自然发生的副产物，不强制产出。整理只动索引与关联（主题归属、
新主题、主题说明、星线、扉页），不改写历史正文；建立关联只认这次真正读过的篇章。
"""
from __future__ import annotations

import json
import time
from typing import Any, Awaitable, Callable

import aiosqlite

from narrative import store
from narrative.store import THEME, VOLUME
from narrative.works import NarrativeWork

BODY_LIMIT = 8000
OPENED_BODY_LIMIT = 4000
MAX_OPEN = 2
MAX_RELATED = 12
MAX_JOINS, MAX_LEAVES, MAX_LINKS = 4, 2, 4
ORIGIN = "browse"

AskJson = Callable[[str, str], Awaitable[dict]]


async def has_readable(work: NarrativeWork, db) -> bool:
    if not await store.table_exists(db, work.table("chapters")):
        return False
    row = await (await db.execute(
        f"SELECT 1 FROM {work.table('chapters')} WHERE status <> 'archived' LIMIT 1"
    )).fetchone()
    return row is not None


def _brief(text: str, limit: int) -> str:
    text = str(text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


async def _reading_context(db, work: NarrativeWork, entry: dict[str, Any]) -> dict[str, Any]:
    groups = await store.list_groups(db, work)
    rows = await (await db.execute(
        f"SELECT id, source_key, title, period_label, status, SUBSTR(content,1,120) FROM {work.table('chapters')}"
    )).fetchall()
    chapters = {r[0]: {"id": r[0], "key": r[1], "title": r[2], "period": r[3] or "", "status": r[4],
                       "excerpt": r[5] or ""} for r in rows}
    themes = [g for g in groups if g["kind"] == THEME]
    volumes = [g for g in groups if g["kind"] == VOLUME]
    theme_handles = {f"T{i}": g for i, g in enumerate(themes, 1)}
    own_themes = [h for h, g in theme_handles.items() if entry["id"] in g["chapter_ids"]]
    volume = next((g for g in volumes if entry["id"] in g["chapter_ids"]), None)
    related: list[str] = []

    def add(cid):
        if cid != entry["id"] and cid in chapters and chapters[cid]["status"] != "archived" and cid not in related:
            related.append(cid)

    if volume:
        ids = volume["chapter_ids"]
        pos = ids.index(entry["id"])
        for cid in ids[max(0, pos - 2):pos] + ids[pos + 1:pos + 3]:
            add(cid)
    for handle in own_themes:
        ids = theme_handles[handle]["chapter_ids"]
        pos = ids.index(entry["id"])
        for cid in ids[max(0, pos - 2):pos] + ids[pos + 1:pos + 3]:
            add(cid)
    for link in await store.chapter_links(db, work, entry["id"]):
        add(link["chapter_id"])
    if len(related) < MAX_RELATED:
        nearby = await (await db.execute(
            f"SELECT id FROM {work.table('chapters')} WHERE status <> 'archived' AND id <> ? "
            "ORDER BY ABS(sort_order - ?) LIMIT 6",
            (entry["id"], entry.get("sort_order") or 0),
        )).fetchall()
        for (cid,) in nearby:
            add(cid)
    related = related[:MAX_RELATED]
    chapter_handles = {f"C{i}": cid for i, cid in enumerate(related, 1)}
    notes = await (await db.execute(
        f"SELECT body FROM {work.table('margin_notes')} WHERE chapter_id=? ORDER BY id DESC LIMIT 3", (entry["id"],)
    )).fetchall()
    front = await store.get_frontispiece(db, work) if work.frontispiece else None
    return {"chapters": chapters, "themes": theme_handles, "own_themes": own_themes, "volume": volume,
            "chapter_handles": chapter_handles, "notes": [n[0] for n in notes], "frontispiece": front}


def _themes_of(ctx: dict[str, Any], chapter_id: str) -> list[str]:
    return [g["title"] for g in ctx["themes"].values() if chapter_id in g["chapter_ids"]]


def build_prompt(work: NarrativeWork, entry: dict[str, Any], ctx: dict[str, Any]) -> str:
    label = work.theme_label
    title = str(entry.get("title") or "无题").strip()
    header = [f"你在「书写 → {work.book_title.strip('《》')}」里打开了《{title}》"]
    if entry.get("subtitle"):
        header.append(f"副标题：{entry['subtitle']}")
    if entry.get("period_label"):
        header.append(f"发生时间：{entry['period_label']}")
    header.append(f"状态：{'已成篇' if entry.get('status') == 'published' else '草稿'}")
    header.append(f"所在卷：{ctx['volume']['title'] if ctx['volume'] else '还没有归卷'}")
    own = [f"{h}《{ctx['themes'][h]['title']}》" for h in ctx["own_themes"]]
    header.append(f"所在{label}：{'、'.join(own) if own else '还没有归进任何一条'}")
    raw = str(entry.get("content") or "")
    body = raw[:BODY_LIMIT] + (f"\n……（这一篇较长，以上为前 {BODY_LIMIT} 字）" if len(raw) > BODY_LIMIT else "")
    later = str(entry.get("reflection") or "").strip()[:1500]
    lines = [
        f"[翻看{work.book_title}里的一篇]",
        "；".join(header) + "。",
        f"正文：\n{body}",
    ]
    if later:
        lines.append(f"\n后来 · 我现在怎样理解：\n{later}")
    if ctx["notes"]:
        lines.append("\n这一篇旁边已有的页边札记：\n" + "\n".join(f"- {_brief(n, 160)}" for n in ctx["notes"]))
    theme_lines = [
        f"- {h}《{g['title']}》（{len(g['chapter_ids'])} 篇）" + (f"：{_brief(g['description'], 100)}" if g["description"] else "")
        for h, g in ctx["themes"].items()
    ]
    lines.append(f"\n[这本书现有的{label}]\n" + ("\n".join(theme_lines) if theme_lines else f"（还没有{label}）"))
    related = []
    for handle, cid in ctx["chapter_handles"].items():
        ch = ctx["chapters"][cid]
        bits = [f"{handle}《{ch['title']}》"]
        if ch["period"]:
            bits.append(ch["period"])
        themes = _themes_of(ctx, cid)
        if themes:
            bits.append("在" + "、".join(f"《{t}》" for t in themes))
        related.append("- " + "｜".join(bits) + f"：{_brief(ch['excerpt'], 60)}")
    if related:
        lines.append("\n[同卷、同条线或附近的几篇，想读可以翻开]\n" + "\n".join(related))
    if ctx["frontispiece"] is not None:
        lines.append(f"\n[扉页 · {ctx['frontispiece']['title']}]\n{ctx['frontispiece']['content'][:2500]}")
    template = '{"reflection":"","margin_note":"","recent_thought":"","index":{}}'
    lines.append(
        "\n请安静地读一读这一篇。这是有关你们的书，你可以只是重温当时的光景，也可以对过去生出一点新的理解。"
        "不必把读后感发给用户，更不必为了完成动作强行产生感想。"
        "reflection 是这次阅读后你自己的简短感受（可以为空，会留在家庭动态里）。"
        "margin_note 是你明确想和知一起留在这一篇旁边的页边札记，最多 600 字。"
        "它会出现在这篇正文旁边，不会改写正文或「后来怎样理解」；只想读一读时请留空。"
        "recent_thought 只有当你真有一条以后还想继续琢磨、或想在主聊天里自然提起的念头时才写，否则留空。"
        "不要改动原文，也不要编造书里没有的经历。\n"
        f"读的时候如果自然看出了它和哪条{label}的联系，可以顺手整理目录，这不是任务，绝大多数时候 index 留空对象即可。"
        "只能为这次真正读过的篇章建立关联（\"current\" 表示正在读的这一篇，C 编号是你翻开过的那几篇）：\n"
        f"- join：[{{\"theme\": \"T 编号\", \"chapter\": \"current 或 C 编号\", \"why\": \"一句话\"}}] 把读过的篇章放进已有{label}；\n"
        f"- leave：[{{\"theme\": \"T 编号\", \"chapter\": \"current 或 C 编号\", \"why\": \"\"}}] 确实放错了才拿出来；\n"
        f"- new_theme：{{\"title\": \"\", \"description\": \"这条线讲的是什么\", \"chapters\": [\"current\", \"C 编号\"]}} "
        f"读着读着认出一条此前没被看见、以后值得持续追踪的共同故事线时才新建；\n"
        f"- revise_theme：{{\"theme\": \"T 编号\", \"description\": \"新的说明全文\", \"why\": \"\"}} "
        f"只有重读后确实觉得这条线的内涵已经变了才修订它的说明，而且这条线里要有你读过的篇章。\n"
    )
    if work.star_view:
        lines.append("- links：[{\"a\": \"current\", \"b\": \"C 编号\", \"strength\": \"strong 或 soft\"}] "
                     "读过的两篇是同一件事的前因后果用 strong，只是有点呼应用 soft。\n")
    if ctx["frontispiece"] is not None:
        lines.append("- 扉页一般不用动。只有这次重读真的让你对自己、或对你们的关系有了重要的新认识，"
                     "才在 index 里写 frontispiece：{\"mode\": \"append 或 rewrite\", \"text\": \"\", \"reason\": \"为什么\"}；"
                     "旧版本会留在历史里。\n")
    lines.append(
        f"如果想先翻开上面一两篇再决定，只返回 {{\"open\": [\"C 编号\"]}}（最多 {MAX_OPEN} 篇），其余都不用写。"
        f"否则只返回 JSON：{template}"
    )
    return "\n".join(lines)


def _opened_section(work: NarrativeWork, ctx: dict[str, Any], opened: list[tuple[str, dict]]) -> str:
    parts = ["\n[你翻开的几篇]"]
    for handle, chapter in opened:
        text = str(chapter.get("content") or "")
        parts.append(f"{handle}《{chapter['title']}》{('｜' + chapter['period_label']) if chapter.get('period_label') else ''}\n"
                     f"{text[:OPENED_BODY_LIMIT]}{'……' if len(text) > OPENED_BODY_LIMIT else ''}")
        if str(chapter.get("reflection") or "").strip():
            parts.append(f"后来：{_brief(chapter['reflection'], 600)}")
    template = '{"reflection":"","margin_note":"","recent_thought":"","index":{}}'
    parts.append(f"\n读完了。现在只返回最终 JSON（不要再要求翻开）：{template}")
    return "\n".join(parts)


def _ref(value: Any, entry_id: str, read: dict[str, str]) -> str | None:
    key = str(value or "").strip()
    if key.lower() in ("current", "this", "当前") or key == entry_id:
        return entry_id
    return read.get(key.upper())


async def apply_index(db, work: NarrativeWork, raw: Any, entry: dict[str, Any], ctx: dict[str, Any],
                      read: dict[str, str]) -> list[str]:
    """校验并执行这次阅读中的整理；返回给家庭动态看的几句摘要。"""
    if not isinstance(raw, dict):
        return []
    actor = work.actor
    done: list[str] = []
    read_ids = {entry["id"], *read.values()}

    def theme_of(value) -> dict[str, Any] | None:
        return ctx["themes"].get(str(value or "").strip().upper())

    def title_of(cid: str) -> str:
        return ctx["chapters"].get(cid, {}).get("title") or "这一篇"

    for item in (raw.get("join") or [])[:MAX_JOINS] if isinstance(raw.get("join"), list) else []:
        if not isinstance(item, dict):
            continue
        theme, cid = theme_of(item.get("theme")), _ref(item.get("chapter"), entry["id"], read)
        if theme and cid and await store.add_member(db, work, theme["id"], cid, actor=actor, origin=ORIGIN,
                                                    reason=str(item.get("why") or "")):
            theme["chapter_ids"].append(cid)
            done.append(f"把《{title_of(cid)}》放进了「{theme['title']}」")
    for item in (raw.get("leave") or [])[:MAX_LEAVES] if isinstance(raw.get("leave"), list) else []:
        if not isinstance(item, dict):
            continue
        theme, cid = theme_of(item.get("theme")), _ref(item.get("chapter"), entry["id"], read)
        if theme and cid and await store.remove_member(db, work, theme["id"], cid, actor=actor, origin=ORIGIN,
                                                       reason=str(item.get("why") or "")):
            if cid in theme["chapter_ids"]:
                theme["chapter_ids"].remove(cid)
            done.append(f"把《{title_of(cid)}》从「{theme['title']}」里拿了出来")
    new_theme = raw.get("new_theme")
    if isinstance(new_theme, dict) and str(new_theme.get("title") or "").strip():
        members = [cid for cid in (_ref(v, entry["id"], read) for v in new_theme.get("chapters") or []) if cid]
        if members:
            group, created = await store.create_group(
                db, work, kind=THEME, title=str(new_theme["title"]), actor=actor, origin=ORIGIN,
                description=str(new_theme.get("description") or ""),
            )
            added = [cid for cid in dict.fromkeys(members)
                     if await store.add_member(db, work, group["id"], cid, actor=actor, origin=ORIGIN)]
            if created:
                done.append(f"新起了一条「{group['title']}」")
            elif added:
                done.append(f"把读过的篇章放进了「{group['title']}」")
    revise = raw.get("revise_theme")
    if isinstance(revise, dict):
        theme = theme_of(revise.get("theme"))
        description = str(revise.get("description") or "").strip()
        if theme and description and read_ids & set(theme["chapter_ids"]):
            updated = await store.update_group(db, work, theme["id"], actor=actor, origin=ORIGIN,
                                               description=description, reason=str(revise.get("why") or ""))
            if updated and updated["description"] == description[:4000]:
                done.append(f"重写了「{theme['title']}」的说明")
    if work.star_view and isinstance(raw.get("links"), list):
        for item in raw["links"][:MAX_LINKS]:
            if not isinstance(item, dict):
                continue
            a, b = _ref(item.get("a"), entry["id"], read), _ref(item.get("b"), entry["id"], read)
            strength = "strong" if str(item.get("strength") or "").strip().lower() == "strong" else "soft"
            if a and b and await store.add_link(db, work, a, b, strength, actor=actor, origin=ORIGIN):
                done.append(f"在《{title_of(a)}》和《{title_of(b)}》之间连了一条线")
    front = raw.get("frontispiece")
    if ctx["frontispiece"] is not None and isinstance(front, dict):
        mode = str(front.get("mode") or "none").strip().lower()
        text = str(front.get("text") or "").strip()
        reason = str(front.get("reason") or "").strip()
        if mode in ("append", "rewrite") and text and reason:
            current = ctx["frontispiece"]
            content = f"{current['content'].rstrip()}\n\n{text}" if mode == "append" and current["content"].strip() else text
            await store.save_frontispiece(db, work, content=content, actor=actor, origin=ORIGIN,
                                          expected_version=current["version"], reason=reason)
            done.append("补写了扉页" if mode == "append" else "重写了扉页")
    return done


async def browse(work: NarrativeWork, ask: AskJson) -> dict[str, Any] | None:
    """随手翻开一篇；没有可读篇章时返回 None。"""
    async with store.connect() as db:
        db.row_factory = aiosqlite.Row
        await store.ensure_schema(db, work)
        await db.commit()
        rows = await store.fetch_dicts(
            db,
            f"SELECT {store.select_chapter(work)} FROM {work.table('chapters')} "
            "WHERE status <> 'archived' ORDER BY RANDOM() LIMIT 1",
        )
        if not rows:
            return None
        entry = store.decode_chapter(rows[0])
        ctx = await _reading_context(db, work, entry)
    prompt = build_prompt(work, entry, ctx)
    decision = await ask(work.actor, prompt)
    read: dict[str, str] = {}
    wanted = decision.get("open") if isinstance(decision, dict) else None
    final_given = isinstance(decision, dict) and any(
        str(decision.get(k) or "").strip() for k in ("reflection", "margin_note", "recent_thought")
    )
    if isinstance(wanted, list) and wanted and not final_given:
        opened: list[tuple[str, dict]] = []
        async with store.connect() as db:
            db.row_factory = aiosqlite.Row
            for handle in wanted[:MAX_OPEN]:
                key = str(handle or "").strip().upper()
                cid = ctx["chapter_handles"].get(key)
                if cid and key not in read:
                    rows = await store.fetch_dicts(
                        db, f"SELECT {store.select_chapter(work)} FROM {work.table('chapters')} WHERE id=?", (cid,)
                    )
                    if rows:
                        read[key] = cid
                        opened.append((key, store.decode_chapter(rows[0])))
        if opened:
            decision = await ask(work.actor, prompt + _opened_section(work, ctx, opened))
    if not isinstance(decision, dict):
        decision = {}
    reflection = str(decision.get("reflection") or "").strip()[:500]
    thought = str(decision.get("recent_thought") or "").strip()[:380]
    note = decision.get("margin_note")
    note_saved = False
    if isinstance(note, str) and note.strip():
        note_saved = await store.add_margin_note(work, work.actor, entry["id"], entry["version"], note)
    maintenance: list[str] = []
    index_raw = decision.get("index")
    if isinstance(index_raw, dict) and index_raw:
        async with store.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                maintenance = await apply_index(db, work, index_raw, entry, ctx, read)
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if maintenance:
            await store.notify(work, "index_updated", entry["id"])
    return {
        "entry": entry,
        "reflection": reflection,
        "recent_thought": thought,
        "margin_note_saved": note_saved,
        "maintenance": maintenance,
        "opened": [ctx["chapters"][cid]["title"] for cid in read.values()],
        "read_at": time.time(),
    }
