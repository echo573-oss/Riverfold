"""家庭动态统一聚合与三方视角筛选。

所有家庭动态入口（网页 /api/timeline、居民闲时唤醒上下文）共用同一份数据源：
- 各类生活内容继续沿用自身已有的可见范围与权限规则；
- 区分“活动事实（基本行动说明）”与“具体私密内容”；
- 日记按阅读权限展示标题，无权限整条不出现；
- 近期想法仅按原始创建时间进入知的家庭动态，不按状态过滤；
- 去除无依据的固定正文截断。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import time
from typing import Any, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiosqlite

import residents
from autonomy_state import wake_summary_timeline_title
from chatroom import load_chatroom_config
from config import load_worldbook
from database import get_db
from family_events import build_user_timeline_items, list_grouped_user_events
from location import load_location_status
from memory_compression import list_compression_events

VALID_VIEWERS = ("user", *residents.LEGACY_IDS)
_RETURN_PARAM = quote("/family-dynamics", safe="")
_BEIJING = ZoneInfo("Asia/Shanghai")

_TIMELINE_IDLE_ACTIONS = {
    "home_dynamics",  # 保留历史“查看家庭动态”活动记录展示
    "memory_browse",
    "memory_browse_result",
    "private_chat",
    "seeky_interaction",
    "role_chat",
    "cam_check",
    "web_roam",
    "xhs_roam",
    "friend_visit_completed",
    "friend_visit_interrupted",
    "wish_pool",
    "river_browse",
    "nebula_browse",
    "diary_browse",
    "room_visit",
    "error",
}

_FAILED_BOOK_OUTCOMES = {
    "unavailable",
    "cancelled",
    "failed",
    "decision_failed",
    "no_action",
}

_UNCOMPLETED_OUTCOMES = {
    "cancelled",
    "unavailable",
    "failed",
    "decision_failed",
    "no_action",
    "no_direction",
    "tool_failed",
    "round_limit",
    "interrupted",
    "finish_failed",
    "summary_save_failed",
    "takeaway_failed",
}

_BOOK_PAGE_CONFIG = {
    "river_browse": ("/river", "《河》", residents.PRIMARY),
    "nebula_browse": ("/memory-nebula", "《记忆星云》", residents.COMPANION),
}

_CROSS_RESIDENT_BASIC_TITLES = {
    "river_browse": "{actor}阅读了《河》",
    "nebula_browse": "{actor}阅读了《记忆星云》",
    "memory_browse": "{actor}翻看了记忆库",
    "memory_browse_result": "{actor}翻看了记忆库",
    "diary_browse": "{actor}翻阅了旧日记",
    "room_visit": "{actor}回到了自己的房间",
    "seeky_interaction": "{actor}在自己的心树里待了一会儿",
    "wish_pool": "{actor}查看了许愿池",
    "cam_check": "{actor}查看了家里画面",
}


def normalize_viewer(viewer: str | None) -> str:
    value = str(viewer or "user").strip().lower()
    if value in VALID_VIEWERS:
        return value
    return "user"


def _json_list(raw: Any) -> list:
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _parse_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _timeline_names() -> dict[str, str]:
    wb = load_worldbook()
    try:
        cr = load_chatroom_config()
    except Exception:
        cr = {}
    return {
        "user": wb.get("user_name", "用户"),
        "assistant": wb.get("ai_name", "AI"),
        "aion": wb.get("ai_name", "AI"),
        "connor": cr.get("connor_name", "第二位AI"),
        "system": "系统",
    }


def _actor_name(actor: str, names: dict[str, str]) -> str:
    return names.get(actor, actor or "未知")


def _normalize_actor_id(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    if value == "assistant":
        return residents.PRIMARY
    return value


def _timeline_item(
    ts: float,
    kind: str,
    actor: str,
    title: str,
    detail: str = "",
    source_id: str = "",
    attachments=None,
    *,
    actor_id: str = "",
    reflection: str | None = None,
    link: dict[str, str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "timestamp": float(ts),
        "time": time.strftime("%H:%M", time.localtime(float(ts))),
        "kind": kind,
        "actor": actor,
        "title": title,
        "detail": (detail or "").strip(),
        "source_id": str(source_id or ""),
        "attachments": list(attachments or []),
    }
    if actor_id:
        item["actor_id"] = actor_id
    if reflection is not None:
        item["reflection"] = reflection
    if link:
        item["link"] = link
    return item


def _idle_event_timeline_title(
    row,
    actor: str,
    shown_diary_ids: set[str],
    shown_moment_ids: set[str],
) -> Optional[str]:
    action = str(row["action"] or "")
    result_type = str(row["result_type"] or "")
    result_id = str(row["result_id"] or "")
    meta = _parse_metadata(row["metadata"])

    if meta.get("autonomy_wake_internal") and action != "wake_summary":
        return None
    if action == "select":
        return None
    if action == "wake_summary":
        return wake_summary_timeline_title(row["title"], actor, meta)
    if action == "seeky_interaction":
        # 心树内容只有本人可见，活动流里只说"去待了一会儿"，不露说了什么。
        return f"{actor}在自己的心树里待了一会儿"
    if action == "home_dynamics_result":
        return None
    if action in ("billiards_invite", "billiards_result"):
        return row["title"]
    if action.endswith("_result") and result_type == "message":
        return None
    if action == "memory_browse_result":
        if result_type == "diary" and result_id in shown_diary_ids:
            return None
        if result_type == "moment" and result_id in shown_moment_ids:
            return None
        if result_type not in ("diary", "moment"):
            return None
    if action not in _TIMELINE_IDLE_ACTIONS:
        return None
    return row["title"]


def _is_cross_resident(viewer: str, actor_id: str) -> bool:
    return (
        viewer in residents.LEGACY_IDS
        and actor_id in residents.LEGACY_IDS
        and viewer != actor_id
    )


def _match_nearby_event_ref(
    records: list[tuple[float, str]],
    target_ts: float,
    *,
    max_lookback: float = 300.0,
    max_lookahead: float = 5.0,
) -> str:
    best_id = ""
    best_gap = float("inf")
    for ts, ref_id in records:
        delta = target_ts - ts
        if -max_lookahead <= delta <= max_lookback:
            gap = abs(delta)
            if gap < best_gap:
                best_gap = gap
                best_id = ref_id
    return best_id


async def _load_wish_visibilities(db: aiosqlite.Connection, wish_ids: set[str]) -> dict[str, str]:
    clean_ids = [wid for wid in wish_ids if wid]
    if not clean_ids:
        return {}
    placeholders = ",".join("?" for _ in clean_ids)
    try:
        cur = await db.execute(
            f"SELECT id, visibility FROM wishes WHERE id IN ({placeholders})",
            clean_ids,
        )
        return {
            str(r["id"]): str(r["visibility"] or "shared").strip().lower()
            for r in await cur.fetchall()
        }
    except aiosqlite.OperationalError:
        return {}


def _shared_album_photo_urls(album_photos: list[Any]) -> tuple[list[str], bool]:
    """仅保留确认仍属于家庭共享相册的照片；只要存在未共享或无法确认项即返回 False。"""
    if not album_photos:
        return [], True
    from album import get_album_store

    try:
        store = get_album_store()
    except Exception:
        return [], False
    urls: list[str] = []
    for photo in album_photos[:2]:
        if not isinstance(photo, dict):
            return [], False
        pid = str(photo.get("id") or "").strip()
        url = str(photo.get("url") or "").strip()
        if not pid or not url.startswith("/uploads/album/"):
            return [], False
        try:
            record = store.get_photo(pid)
        except Exception:
            return [], False
        if not record or record.get("album_id") != "family":
            return [], False
        urls.append(url)
    return urls, True


def _build_book_link(
    effective_action: str,
    viewer: str,
    outcome: str,
    chapter_id: str,
) -> dict[str, str] | None:
    cfg = _BOOK_PAGE_CONFIG.get(effective_action)
    if not cfg:
        return None
    base_path, book_name, owner_actor = cfg
    if viewer not in ("user", owner_actor):
        return None
    if outcome in _FAILED_BOOK_OUTCOMES:
        return None
    if chapter_id:
        href = f"{base_path}?chapter={quote(chapter_id, safe='')}&return={_RETURN_PARAM}"
    else:
        href = f"{base_path}?return={_RETURN_PARAM}"
    return {"href": href, "label": f"去{book_name}阅读"}


def _has_confirmed_private_delivery(meta: dict[str, Any]) -> bool:
    """以真实投递凭据为准，判断本次唤醒是否实际发出了私聊/聊天窗口消息。"""
    deliveries = meta.get("deliveries")
    if isinstance(deliveries, list):
        return any(mode in {"private", "active_chat"} for mode in deliveries)
    return False


def _may_contain_private_followup(meta: dict[str, Any]) -> bool:
    return _has_confirmed_private_delivery(meta) or meta.get("followup_chat") == "private_chat"


def _structured_action_trace(meta: dict[str, Any]) -> list[str]:
    raw = meta.get("action_trace")
    if not isinstance(raw, list):
        return []
    return [str(part).strip() for part in raw if isinstance(part, str) and str(part).strip()]


def _format_cross_resident_idle_event(
    *,
    action: str,
    effective_action: str,
    title: str,
    detail: str,
    result_type: str,
    result_id: str,
    actor_name: str,
    user_name: str,
    meta: dict[str, Any],
    wish_visibility: str | None,
    album_photos: list[Any],
) -> tuple[Optional[str], str, list[str]]:
    # 历史老记录中涉及日记的事件，按日记特殊规则处理：未获授权不出现。
    if result_type == "diary":
        return None, "", []

    # 私密许愿沿用原有可见性规则：不向另一位居民展示。
    if effective_action == "wish_pool" and wish_visibility == "private":
        return None, "", []

    # 双方共同参与的公开台球约球与战报（非 wake_summary，不含个人私密动机）。
    if action in ("billiards_invite", "billiards_result"):
        return title, detail, []

    is_wake_summary = action == "wake_summary"
    outcome = str(meta.get("outcome") or "").strip()
    receipt_v1 = meta.get("receipt_version") == 1
    confirmed_private = _has_confirmed_private_delivery(meta)
    may_have_private = _may_contain_private_followup(meta)

    if effective_action == "memory_browse" and is_wake_summary and "memory_reads" in meta:
        # 新回执的标题只由确认过的结果生成；不能把没打开正文改写成已翻看。
        return title, "", []

    # 1. 先按真实执行结果处理：取消、失败、条件不满足或中断，绝不能按选中动作改写成既成事实。
    if is_wake_summary and outcome in _UNCOMPLETED_OUTCOMES:
        safe_title = title
        if effective_action in _BOOK_PAGE_CONFIG and safe_title.count("《") >= 2:
            safe_title = f"{actor_name}这次未能翻看{_BOOK_PAGE_CONFIG[effective_action][1]}"
        return safe_title, "", []

    # 2. 私聊活动以成功投递凭据为准，无凭据不得显示为已发送。
    if effective_action == "private_chat":
        if is_wake_summary and receipt_v1:
            sent = outcome == "finished" and confirmed_private
        else:
            sent = outcome in ("", "finished") and (action != "private_chat" or bool(result_id))
        if sent:
            return f"{actor_name}给{user_name}发了一条私聊", "", []
        return f"{actor_name}尝试给{user_name}发私聊，但没有发出", "", []

    # 3. 白名单放行结构上可确认公开的详情（不含原始动机 reason 与私聊摘要）。
    if effective_action == "album_browse":
        if confirmed_private:
            return f"{actor_name}浏览了相册，并给{user_name}发了消息", "", []
        if not may_have_private and outcome in ("", "finished", "partial"):
            shared_urls, all_shared = _shared_album_photo_urls(album_photos)
            reflection = str(meta.get("album_reflection") or "").strip()
            if all_shared and reflection:
                return title, reflection, shared_urls
        return f"{actor_name}浏览了家庭相册", "", []

    if effective_action == "web_roam":
        if confirmed_private:
            return f"{actor_name}去网上冲浪了，并给{user_name}发了消息", "", []
        if is_wake_summary and not may_have_private and outcome == "finished":
            trace = _structured_action_trace(meta)
            if trace:
                return title, "；".join(trace), []
        return title, "", []

    # 4. 其余个人/单线与默认活动：只展示基本活动事实，绝不默认透传可能混入动机/私密感想的 detail。
    if effective_action in _CROSS_RESIDENT_BASIC_TITLES:
        basic = _CROSS_RESIDENT_BASIC_TITLES[effective_action].format(
            actor=actor_name,
            user=user_name,
        )
        return basic, "", []

    if confirmed_private:
        if "发了消息" not in title:
            return f"{title}，并给{user_name}发了消息", "", []
        return title, "", []

    return title, "", []


def _thought_source_label(source_action: str) -> str:
    try:
        from recent_thoughts import _ACTION_LABELS
    except Exception:
        return ""
    return str(_ACTION_LABELS.get(str(source_action or "").strip(), "") or "").strip()


async def list_family_timeline(
    *,
    viewer: str = "user",
    hours: int = 24,
    limit: int = 300,
    _exclude_today_self_wake_summaries: bool = False,
    _now: float | None = None,
) -> dict[str, Any]:
    """按阅读者视角聚合家庭动态。"""
    viewer_id = normalize_viewer(viewer)
    hours = max(1, min(int(hours), 24 * 30))
    limit = max(20, min(int(limit), 1000))
    ref_now = float(time.time() if _now is None else _now)
    cutoff = ref_now - hours * 3600
    today_start = 0.0
    tomorrow_start = 0.0
    if _exclude_today_self_wake_summaries and viewer_id in residents.LEGACY_IDS:
        today_dt = datetime.fromtimestamp(ref_now, _BEIJING).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        today_start = today_dt.timestamp()
        tomorrow_start = (today_dt + timedelta(days=1)).timestamp()
    names = _timeline_names()
    user_name = _actor_name("user", names)
    items: list[dict[str, Any]] = []
    shown_moment_ids: set[str] = set()
    shown_diary_ids: set[str] = set()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        # 1. 公开朋友圈：三方可见完整正文与图片
        cur = await db.execute(
            "SELECT id, author, content, attachments, created_at FROM moments "
            "WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            author_id = _normalize_actor_id(r["author"])
            actor = _actor_name(author_id, names)
            atts = _json_list(r["attachments"])
            shown_moment_ids.add(str(r["id"]))
            title = f"{actor} 发布了朋友圈"
            if atts:
                title += f"（{len(atts)}张图）"
            items.append(
                _timeline_item(
                    r["created_at"],
                    "moment",
                    actor,
                    title,
                    str(r["content"] or ""),
                    r["id"],
                    atts,
                    actor_id=author_id,
                )
            )

        # 2. 日记：按阅读权限展示标题并支持进入阅读；无权限整条不出现
        from rooms import list_diary_timeline_events

        for evt in await list_diary_timeline_events(db, cutoff, limit, viewer_id=viewer_id):
            owner_id = _normalize_actor_id(evt["owner_id"])
            actor = _actor_name(owner_id, names)
            shown_diary_ids.add(evt["id"])
            diary_title = str(evt.get("title") or "").strip()
            title = f"{actor}写了一篇日记：《{diary_title}》" if diary_title else f"{actor}写了一篇日记"
            link = (
                {
                    "href": f"/rooms?room={quote(owner_id, safe='')}&note={quote(evt['id'], safe='')}&return={_RETURN_PARAM}",
                    "label": "去房间阅读",
                }
                if viewer_id == "user"
                else None
            )
            items.append(
                _timeline_item(
                    evt["created_at"],
                    "diary",
                    actor,
                    title,
                    "",
                    evt["id"],
                    actor_id=owner_id,
                    link=link,
                )
            )

        # 3. 近期想法：仅按原始创建时间进入知的家庭动态，不按状态过滤
        if viewer_id == "user":
            try:
                cur = await db.execute(
                    "SELECT id, actor, content, source_action, created_at FROM recent_thoughts "
                    "WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
                    (cutoff, limit),
                )
                thought_rows = await cur.fetchall()
            except aiosqlite.OperationalError as exc:
                if "no such table: recent_thoughts" not in str(exc):
                    raise
                thought_rows = []
            for r in thought_rows:
                actor_id = _normalize_actor_id(r["actor"])
                actor = _actor_name(actor_id, names)
                src_label = _thought_source_label(r["source_action"])
                title = f"{actor}记下了一个想法（{src_label}）" if src_label else f"{actor}记下了一个想法"
                items.append(
                    _timeline_item(
                        r["created_at"],
                        "recent_thought",
                        actor,
                        title,
                        str(r["content"] or ""),
                        r["id"],
                        actor_id=actor_id,
                    )
                )

        # 4. 送给知的礼物：按关系归属隔离详情，另一位居民仅见基本行动说明
        cur = await db.execute(
            "SELECT id, image_path, message, created_at, sender FROM gifts "
            "WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            sender_id = _normalize_actor_id(r["sender"] or residents.PRIMARY)
            actor = _actor_name(sender_id, names)
            if _is_cross_resident(viewer_id, sender_id):
                items.append(
                    _timeline_item(
                        r["created_at"],
                        "gift",
                        actor,
                        f"{actor}给{user_name}送了一份礼物",
                        "",
                        r["id"],
                        [],
                        actor_id=sender_id,
                    )
                )
            else:
                image_path = (r["image_path"] or "").strip()
                atts = (
                    [image_path if image_path.startswith("/uploads/") else f"/uploads/{image_path}"]
                    if image_path
                    else []
                )
                items.append(
                    _timeline_item(
                        r["created_at"],
                        "gift",
                        actor,
                        f"{actor} 给 {user_name} 送了礼物",
                        str(r["message"] or ""),
                        r["id"],
                        atts,
                        actor_id=sender_id,
                    )
                )

        # 5. 自主活动 idle_events（先扫附带的内部引用以精准还原书卷章节与私密许愿，不改写入链路）
        cur = await db.execute(
            "SELECT id, actor, action, title, detail, target_type, target_id, result_type, result_id, metadata, created_at "
            "FROM idle_events WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff - 300, max(limit * 3, limit)),
        )
        idle_rows = await cur.fetchall()

        book_refs: dict[tuple[str, str], list[tuple[float, str]]] = {}
        wish_refs: dict[str, list[tuple[float, str]]] = {}
        referenced_wish_ids: set[str] = set()
        for r in idle_rows:
            r_actor_id = _normalize_actor_id(r["actor"])
            r_action = str(r["action"] or "")
            r_ts = float(r["created_at"] or 0)
            r_meta = _parse_metadata(r["metadata"])
            if r_action in _BOOK_PAGE_CONFIG and str(r["target_id"] or "").strip():
                book_refs.setdefault((r_actor_id, r_action), []).append((r_ts, str(r["target_id"]).strip()))
            if r_action in ("wish_pool", "wish_pool_result"):
                wid = str(r_meta.get("wish_id") or "").strip()
                if wid:
                    wish_refs.setdefault(r_actor_id, []).append((r_ts, wid))
                    referenced_wish_ids.add(wid)

        wish_visibilities = (
            await _load_wish_visibilities(db, referenced_wish_ids)
            if viewer_id in residents.LEGACY_IDS and referenced_wish_ids
            else {}
        )

        idle_added = 0
        for r in idle_rows:
            r_ts = float(r["created_at"] or 0)
            if r_ts < cutoff:
                continue
            actor_id = _normalize_actor_id(r["actor"])
            action = str(r["action"] or "")
            if (
                _exclude_today_self_wake_summaries
                and action == "wake_summary"
                and actor_id == viewer_id
                and today_start <= r_ts < tomorrow_start
                and r_ts <= ref_now
            ):
                continue
            actor = _actor_name(actor_id, names)
            title = _idle_event_timeline_title(r, actor, shown_diary_ids, shown_moment_ids)
            if not title:
                continue
            meta = _parse_metadata(r["metadata"])
            selected_action = str(meta.get("selected_action") or "")
            effective_action = selected_action if action == "wake_summary" else action
            result_type = str(r["result_type"] or "")
            result_id = str(r["result_id"] or "")
            album_photos = meta.get("album_photos", []) if effective_action == "album_browse" else []
            detail = "" if result_type == "diary" else str(r["detail"] or "")

            if _is_cross_resident(viewer_id, actor_id):
                wish_vis: str | None = None
                if effective_action == "wish_pool":
                    wid = str(meta.get("wish_id") or "").strip() or _match_nearby_event_ref(
                        wish_refs.get(actor_id, []),
                        r_ts,
                    )
                    wish_vis = wish_visibilities.get(wid) if wid else None
                out_title, out_detail, out_atts = _format_cross_resident_idle_event(
                    action=action,
                    effective_action=effective_action,
                    title=title,
                    detail=detail,
                    result_type=result_type,
                    result_id=result_id,
                    actor_name=actor,
                    user_name=user_name,
                    meta=meta,
                    wish_visibility=wish_vis,
                    album_photos=album_photos,
                )
                if not out_title:
                    continue
                items.append(
                    _timeline_item(
                        r_ts,
                        "idle_event",
                        actor,
                        out_title,
                        out_detail,
                        r["id"],
                        out_atts,
                        actor_id=actor_id,
                    )
                )
            else:
                photo_urls = [
                    p["url"]
                    for p in album_photos[:2]
                    if isinstance(p, dict) and str(p.get("url", "")).startswith("/uploads/album/")
                ]
                chapter_id = ""
                if effective_action in _BOOK_PAGE_CONFIG:
                    chapter_id = str(r["target_id"] or "").strip() or _match_nearby_event_ref(
                        book_refs.get((actor_id, effective_action), []),
                        r_ts,
                    )
                link = (
                    _build_book_link(
                        effective_action,
                        viewer_id,
                        str(meta.get("outcome") or ""),
                        chapter_id,
                    )
                    if viewer_id == "user"
                    else None
                )
                items.append(
                    _timeline_item(
                        r_ts,
                        "idle_event",
                        actor,
                        title,
                        detail,
                        r["id"],
                        photo_urls,
                        actor_id=actor_id,
                        link=link,
                    )
                )
            idle_added += 1
            if idle_added >= limit:
                break

    # 6. 知的生活事件（三方共享）
    user_groups = await list_grouped_user_events(since=cutoff, limit=limit)
    for item in build_user_timeline_items(user_groups, user_name):
        item.setdefault("actor_id", "user")
        items.append(item)

    # 7. 记忆整理：本人与知可见详情及感悟，另一位居民仅见基本行动说明
    for event in await list_compression_events(since=cutoff, limit=limit):
        author_id = _normalize_actor_id(event.get("author") or "")
        actor = event.get("actor") or _actor_name(author_id, names)
        if _is_cross_resident(viewer_id, author_id):
            items.append(
                _timeline_item(
                    event["timestamp"],
                    "memory_compression",
                    actor,
                    f"{actor}进行了记忆整理",
                    "",
                    event.get("source_id", ""),
                    [],
                    actor_id=author_id,
                    reflection="",
                )
            )
        else:
            out = dict(event)
            out["actor_id"] = author_id
            out.setdefault("time", time.strftime("%H:%M", time.localtime(float(out["timestamp"]))))
            items.append(out)

    # 8. 知的位置状态（三方共享）
    status = load_location_status()
    changed_at = float(status.get("state_changed_at") or 0)
    if changed_at >= cutoff:
        state = status.get("state", "unknown")
        state_label = {"at_home": "在家", "outside": "外出", "unknown": "未知"}.get(state, state)
        detail_parts = []
        if status.get("address"):
            detail_parts.append(status.get("address"))
        dist = status.get("distance_from_home")
        if isinstance(dist, (int, float)) and dist >= 0 and state == "outside":
            detail_parts.append(f"距家约 {int(dist)} 米")
        items.append(
            _timeline_item(
                changed_at,
                "location",
                user_name,
                f"{user_name} 的位置状态变为{state_label}",
                "；".join(detail_parts),
                actor_id="user",
            )
        )

    items.sort(key=lambda x: x["timestamp"], reverse=True)
    return {"items": items[:limit], "hours": hours, "total": len(items)}


async def format_timeline_for_autonomy(
    actor: str,
    *,
    hours: int = 24,
    limit: int = 60,
    exclude_today_self_wakes: bool = False,
    now: float | None = None,
) -> str:
    """将按居民视角筛选后的近期家庭动态格式化为闲时唤醒参考文本。"""
    viewer_id = residents.require_actor(str(actor or "").strip().lower())
    data = await list_family_timeline(
        viewer=viewer_id,
        hours=hours,
        limit=limit,
        _exclude_today_self_wake_summaries=exclude_today_self_wakes,
        _now=now,
    )
    items = list(data.get("items") or [])
    if not items:
        return ""
    items.sort(key=lambda x: float(x.get("timestamp") or 0))
    today_date = time.strftime("%Y-%m-%d", time.localtime())
    lines: list[str] = []
    for item in items:
        ts = float(item.get("timestamp") or 0)
        lt = time.localtime(ts)
        stamp = (
            time.strftime("%H:%M", lt)
            if time.strftime("%Y-%m-%d", lt) == today_date
            else time.strftime("%m-%d %H:%M", lt)
        )
        title = str(item.get("title") or "").strip()
        detail = str(item.get("detail") or "").strip()
        if detail and detail not in title:
            lines.append(f"- [{stamp}] {title}\n  {detail}")
        elif title:
            lines.append(f"- [{stamp}] {title}")
    if not lines:
        return ""
    return (
        f"\n\n[最近 {hours} 小时的家庭动态]\n"
        "以下为你可见范围内的近期家庭动态，帮助你自然了解自己和家人最近的生活；"
        "不需要逐条回应，想做什么仍由你决定。\n"
        + "\n".join(lines)
    )
