import json
from typing import Optional

import aiosqlite
from fastapi import APIRouter, HTTPException, Query

import group_anonymous
import group_room_options
import resident_scenes as scenes
import residents
from chatroom import get_chatroom_names
from config import load_worldbook
from database import get_db

router = APIRouter(prefix="/api/search", tags=["search"])
VALID_SEARCH_SOURCES = {"all", "aion_private", "connor_private", "direct", "group"}


def _like_escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_content(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _attachments_count(raw: Optional[str]) -> int:
    if not raw:
        return 0
    try:
        data = json.loads(raw)
        return len(data) if isinstance(data, list) else 0
    except Exception:
        return 0


@router.get("/messages")
async def search_messages(
    q: str = Query(..., min_length=1, max_length=80),
    limit: int = Query(60, ge=1, le=120),
    source: Optional[str] = Query(None),
    target_id: Optional[str] = Query(None, max_length=120),
):
    normalized_source = (source or "all").strip().lower() or "all"
    if normalized_source not in VALID_SEARCH_SOURCES:
        raise HTTPException(status_code=400, detail="无效的筛选条件")

    scoped_target_id = target_id.strip() if isinstance(target_id, str) else ""
    if scoped_target_id and normalized_source == "all":
        raise HTTPException(status_code=400, detail="按单个对话搜索时请指定来源")

    keyword = q.strip()
    if not keyword:
        return {"items": [], "source": normalized_source}

    wb = load_worldbook()
    user_name, aion_name, connor_name = get_chatroom_names()
    user_name = user_name or wb.get("user_name") or "你"
    aion_name = aion_name or wb.get("ai_name") or "AI"
    connor_name = connor_name or "Connor"
    name_map = {
        "user": user_name,
        "assistant": aion_name,
        "aion": aion_name,
        "connor": connor_name,
        "system": "系统",
    }

    like = f"%{_like_escape(keyword)}%"
    main_limit = limit
    room_limit = limit
    query_main = normalized_source in ("all", "aion_private")
    query_room = normalized_source in ("all", "connor_private", "direct", "group")
    main_rows = []
    room_rows = []

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if query_main:
            main_where = "COALESCE(m.content,'') LIKE ? ESCAPE '\\'"
            main_params: list[object] = [like]
            if scoped_target_id:
                main_where += " AND m.conv_id = ?"
                main_params.append(scoped_target_id)
            main_params.append(main_limit)
            main_cur = await db.execute(
                "SELECT m.id, m.conv_id AS target_id, m.role AS speaker_key, m.content, m.attachments, "
                "m.created_at, c.title AS target_title "
                "FROM messages m "
                "LEFT JOIN conversations c ON c.id = m.conv_id "
                f"WHERE {main_where} "
                "ORDER BY m.created_at DESC LIMIT ?",
                tuple(main_params),
            )
            main_rows = await main_cur.fetchall()

        if query_room:
            room_filter = ""
            room_params: list[object] = [like]
            if normalized_source == "connor_private":
                # 单聊房型里还有别的居民的单聊：这个筛选只看 Lumi 自己的单聊。
                room_filter = f" AND {await scenes.direct_room_filter(db, residents.COMPANION)}"
            elif normalized_source == "direct":
                room_filter = f" AND COALESCE(r.type, 'group') = '{scenes.DIRECT}'"
            elif normalized_source == "group":
                room_filter = f" AND COALESCE(r.type, 'group') != '{scenes.DIRECT}'"
            if scoped_target_id:
                room_filter += " AND m.room_id = ?"
                room_params.append(scoped_target_id)
            room_params.append(room_limit)
            room_cur = await db.execute(
                "SELECT m.id, m.room_id AS target_id, m.sender AS speaker_key, m.seq, m.content, m.attachments, "
                "m.created_at, r.title AS target_title, r.type AS room_type, "
                "(SELECT dm.member_id FROM chatroom_members dm WHERE dm.room_id=m.room_id "
                "AND dm.member_id != 'user' AND dm.left_seq IS NULL ORDER BY dm.position LIMIT 1) AS direct_partner "
                "FROM chatroom_messages m "
                "LEFT JOIN chatroom_rooms r ON r.id = m.room_id "
                f"WHERE COALESCE(m.content,'') LIKE ? ESCAPE '\\'{room_filter} "
                "ORDER BY m.created_at DESC LIMIT ?",
                tuple(room_params),
            )
            room_rows = await room_cur.fetchall()

    items = []
    for row in main_rows:
        items.append({
            "source": "aion_private",
            "source_label": f"{aion_name}私聊",
            "id": row["id"],
            "target_id": row["target_id"],
            "target_title": row["target_title"] or f"{aion_name}私聊",
            "speaker_key": row["speaker_key"],
            "speaker_name": name_map.get(row["speaker_key"], row["speaker_key"]),
            "content": _clean_content(row["content"]),
            "attachments_count": _attachments_count(row["attachments"]),
            "created_at": row["created_at"],
            "url": f"/chat?conv={row['target_id']}&msg={row['id']}",
        })

    room_opt_cache: dict[str, dict] = {}
    for row in room_rows:
        room_type = row["room_type"] or "group"
        is_direct = room_type == scenes.DIRECT
        # 单聊对象以成员表为准：Lumi 的单聊归“Lumi 私聊”，别的居民的单聊按那位居民的名字标注。
        partner = row["direct_partner"] if is_direct else None
        is_connor_private = is_direct and partner in (None, residents.COMPANION)
        if is_connor_private:
            item_source, source_label = "connor_private", f"{connor_name}私聊"
        elif is_direct:
            item_source, source_label = "resident_private", f"{residents.display_name(partner)}私聊"
        else:
            item_source, source_label = "group", "群聊"

        speaker_key = row["speaker_key"]
        speaker_name = residents.display_name(speaker_key, name_map)
        room_id = row["target_id"]
        if room_id:
            opt = room_opt_cache.get(room_id)
            if opt is None:
                opt = group_room_options.get_room_options(room_id)
                room_opt_cache[room_id] = opt
            if opt.get("anonymous") or opt.get("anonymous_history"):
                masked = group_anonymous.mask_message_for_client(
                    {"sender": speaker_key, "seq": row["seq"], "created_at": row["created_at"]},
                    opt,
                )
                if masked.get("anonymous_masked"):
                    speaker_key = masked["sender"]
                    speaker_name = masked.get("anonymous_alias") or speaker_key

        items.append({
            "source": item_source,
            "source_label": source_label,
            "id": row["id"],
            "target_id": room_id,
            "target_title": row["target_title"] or source_label,
            "speaker_key": speaker_key,
            "speaker_name": speaker_name,
            "content": _clean_content(row["content"]),
            "attachments_count": _attachments_count(row["attachments"]),
            "created_at": row["created_at"],
            "url": f"/chatroom?{'view=lumi&' if is_direct else ''}room={room_id}&msg={row['id']}",
        })

    items.sort(key=lambda item: item.get("created_at") or 0, reverse=True)
    return {
        "items": items[:limit],
        "query": keyword,
        "source": normalized_source,
        "names": {"user": user_name, "aion": aion_name, "connor": connor_name},
    }
