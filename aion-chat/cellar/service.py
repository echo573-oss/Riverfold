"""不知归酒窖核心业务服务：共享酒柜、多空间酒局状态机、独立酒杯与成员联动。

事实来源分工（防止双重名单失控）：
- 聊天室成员表 `chatroom_members`（由 resident_scenes 维护）负责消息可见性与发言权；
- 酒桌席位表 `cellar_cups` 负责谁此刻坐在酒桌旁、杯中饮品、递酒待回应与离席状态；
- 群聊中把不在房间的居民请上酒桌时，统一经聊天室完整成员新增流程（工作记忆清理、
  匿名映射与 chatroom_room_updated 广播）同步入房。
"""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from pathlib import Path
from typing import Any

import aiosqlite

import config
import residents
import resident_scenes as scenes
from database import get_db
from ws import manager

from .schema import (
    VALID_CATEGORIES,
    VALID_SESSION_MODES,
    VALID_SPACE_TYPES,
    ensure_cellar_tables,
    recommend_std_units,
)
from .state import (
    CellarStateError,
    V1_RESIDENT_IDS,
    apply_intoxication_delta,
    get_actor_intoxication,
    get_actor_profile,
    is_cellar_enabled,
    sober_up_actor,
)

MAX_IMAGE_BYTES = 5 * 1024 * 1024
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"RIFF", ".webp"),
)


def _require_enabled() -> None:
    if not is_cellar_enabled():
        raise CellarStateError("不知归酒窖当前已停用，历史记录已安全保留", 403)


def cellar_images_dir() -> Path:
    path = Path(config.DATA_DIR) / "cellar_images"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_filename(name: str) -> str:
    clean = Path(str(name or "")).name
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", clean):
        raise CellarStateError("无效的图片文件名", 400)
    return clean


def _detect_image_ext(data: bytes) -> str:
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise CellarStateError("图片为空或超过 5MB 限制", 400)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    raise CellarStateError("仅支持 PNG / JPG / WebP 图片", 400)


def actor_labels() -> dict[str, str]:
    """统一复用现役居民与用户称呼配置。"""
    try:
        from chatroom import get_chatroom_names

        user_name, aion_name, connor_name = get_chatroom_names()
    except Exception:
        user_name, aion_name, connor_name = "知", "岚", "Lumi"
    labels = {"user": user_name, "aion": aion_name, "connor": connor_name}
    for res in residents.DIRECTORY.active():
        labels.setdefault(res.id, res.name)
    return labels


def resolve_actor_token(raw: str) -> str:
    """将文本里的角色名或 ID 归一到规范 actor_id。"""
    token = str(raw or "").strip()
    if not token:
        return ""
    lower = token.lower()
    if lower in ("user", "知", "你", "我", "主人"):
        return "user"
    if lower in ("aion", "岚"):
        return "aion"
    if lower in ("connor", "lumi"):
        return "connor"
    labels = actor_labels()
    for actor_id, name in labels.items():
        if name and name.strip().lower() == lower:
            return actor_id
    return ""


async def _broadcast_cellar_update(session: dict[str, Any] | None = None, *, extra: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"type": "cellar_updated"}
    if session is not None:
        payload["session"] = session
    if extra:
        payload.update(extra)
    try:
        await manager.broadcast(payload)
    except Exception:
        pass


# ── 共享酒柜 CRUD ──────────────────────────────────────

def _row_to_drink(row: dict[str, Any]) -> dict[str, Any]:
    meta_raw = row.get("meta_json") or "{}"
    try:
        meta = json.loads(meta_raw) if isinstance(meta_raw, str) else dict(meta_raw)
    except (TypeError, ValueError):
        meta = {}
    img = str(row.get("image_path") or "")
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "name_en": str(row.get("name_en") or ""),
        "category": str(row.get("category") or "spirits"),
        "is_alcoholic": bool(row.get("is_alcoholic")),
        "abv": round(float(row.get("abv") or 0.0), 1),
        "serving_ml": int(row.get("serving_ml") or 0),
        "std_units": round(float(row.get("std_units") or 0.0), 2),
        "flavor_notes": str(row.get("flavor_notes") or ""),
        "image_path": img,
        "image_url": f"/api/cellar/images/{img}" if img else "",
        "creator_id": str(row.get("creator_id") or "system"),
        "collection_name": str(row.get("collection_name") or ""),
        "private_notes": str(row.get("private_notes") or ""),
        "meta": meta,
        "archived": bool(row.get("archived")),
        "created_at": float(row.get("created_at") or 0.0),
        "updated_at": float(row.get("updated_at") or 0.0),
    }


async def list_drinks(*, include_archived: bool = False, category: str = "", db=None) -> list[dict[str, Any]]:
    async def _query(conn) -> list[dict[str, Any]]:
        conn.row_factory = aiosqlite.Row
        clauses = []
        args: list[Any] = []
        if not include_archived:
            clauses.append("archived = 0")
        if category:
            clauses.append("category = ?")
            args.append(category)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = await conn.execute(
            f"SELECT * FROM cellar_drinks {where} ORDER BY is_alcoholic DESC, category ASC, created_at ASC",
            args,
        )
        return [_row_to_drink(dict(r)) for r in await cur.fetchall()]

    if db is not None:
        return await _query(db)
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        rows = await _query(conn)
        await conn.commit()
        return rows


async def find_drink(db, *, drink_id: str = "", name: str = "", include_archived: bool = False) -> dict[str, Any] | None:
    db.row_factory = aiosqlite.Row
    arch = "" if include_archived else "AND archived = 0"
    if drink_id:
        row = await (await db.execute(f"SELECT * FROM cellar_drinks WHERE id = ? {arch}", (drink_id,))).fetchone()
        if row:
            return _row_to_drink(dict(row))
    clean_name = str(name or "").strip()
    if clean_name:
        row = await (
            await db.execute(
                f"SELECT * FROM cellar_drinks WHERE LOWER(name) = LOWER(?) {arch}",
                (clean_name,),
            )
        ).fetchone()
        if row:
            return _row_to_drink(dict(row))
    return None


async def create_drink(payload: dict[str, Any], *, creator_id: str = "user") -> dict[str, Any]:
    _require_enabled()
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 60:
        raise CellarStateError("饮品名称需为 1–60 字", 400)
    category = str(payload.get("category") or "non_alcoholic").strip()
    if category not in VALID_CATEGORIES:
        raise CellarStateError("无效的饮品类别", 400)

    is_alcoholic = bool(payload.get("is_alcoholic", category not in ("non_alcoholic", "sober_aid")))
    abv = float(payload.get("abv", 0.0) or 0.0)
    serving_ml = int(payload.get("serving_ml", 50 if is_alcoholic else 220) or 0)
    if not math.isfinite(abv) or abv < 0 or abv > 96:
        raise CellarStateError("酒精度需在 0–96% 之间", 400)
    if serving_ml < 0 or serving_ml > 2000:
        raise CellarStateError("单杯容量需在 0–2000 ml 之间", 400)

    if payload.get("std_units") is None or payload.get("std_units") == "":
        std_units = -2.0 if category == "sober_aid" else recommend_std_units(abv, serving_ml, is_alcoholic=is_alcoholic)
    else:
        std_units = float(payload["std_units"])
    if not math.isfinite(std_units) or std_units < -10.0 or std_units > 6.0:
        raise CellarStateError("虚拟醉意参数需在 -10 到 6 之间", 400)
    if category == "non_alcoholic":
        is_alcoholic = False
        abv = 0.0
        std_units = 0.0
    elif category == "sober_aid":
        is_alcoholic = False
        abv = 0.0
        if std_units >= 0:
            raise CellarStateError("醒酒饮品的醉意参数应为负数", 400)
    elif std_units < 0:
        raise CellarStateError("只有醒酒饮品可设置负的醉意参数", 400)

    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    now = time.time()
    drink_id = "drink_" + uuid.uuid4().hex[:12]

    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        try:
            dup = await (
                await conn.execute("SELECT id FROM cellar_drinks WHERE LOWER(name) = LOWER(?)", (name,))
            ).fetchone()
            if dup:
                raise CellarStateError(f"酒柜中已有「{name}」", 409)
            await conn.execute(
                """
                INSERT INTO cellar_drinks (
                    id, name, name_en, category, is_alcoholic, abv, serving_ml,
                    std_units, flavor_notes, image_path, creator_id, collection_name,
                    private_notes, meta_json, archived, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    drink_id,
                    name,
                    str(payload.get("name_en") or "").strip()[:80],
                    category,
                    1 if is_alcoholic else 0,
                    round(abv, 1),
                    serving_ml,
                    round(std_units, 2),
                    str(payload.get("flavor_notes") or "").strip()[:500],
                    str(creator_id or "user"),
                    str(payload.get("collection_name") or "").strip()[:80],
                    str(payload.get("private_notes") or "").strip()[:1000],
                    json.dumps(meta, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            created = await find_drink(conn, drink_id=drink_id, include_archived=True)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(extra={"drinks_changed": True})
    return created


async def update_drink(drink_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    _require_enabled()
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        try:
            current = await find_drink(conn, drink_id=drink_id, include_archived=True)
            if not current:
                raise CellarStateError("酒柜中找不到这杯饮品", 404)

            name = str(payload.get("name", current["name"]) or "").strip()
            if not name or len(name) > 60:
                raise CellarStateError("饮品名称需为 1–60 字", 400)
            category = str(payload.get("category", current["category"]) or "").strip()
            if category not in VALID_CATEGORIES:
                raise CellarStateError("无效的饮品类别", 400)

            is_alcoholic = bool(payload.get("is_alcoholic", current["is_alcoholic"]))
            abv = float(payload.get("abv", current["abv"]))
            serving_ml = int(payload.get("serving_ml", current["serving_ml"]))
            std_units = float(payload.get("std_units", current["std_units"]))
            if not math.isfinite(abv) or abv < 0 or abv > 96:
                raise CellarStateError("酒精度需在 0–96% 之间", 400)
            if serving_ml < 0 or serving_ml > 2000:
                raise CellarStateError("单杯容量需在 0–2000 ml 之间", 400)
            if not math.isfinite(std_units) or std_units < -10.0 or std_units > 6.0:
                raise CellarStateError("虚拟醉意参数需在 -10 到 6 之间", 400)
            if category == "non_alcoholic":
                is_alcoholic, abv, std_units = False, 0.0, 0.0
            elif category == "sober_aid":
                is_alcoholic, abv = False, 0.0
                if std_units >= 0:
                    raise CellarStateError("醒酒饮品的醉意参数应为负数", 400)
            elif std_units < 0:
                raise CellarStateError("只有醒酒饮品可设置负的醉意参数", 400)

            if name.lower() != current["name"].lower():
                dup = await (
                    await conn.execute(
                        "SELECT id FROM cellar_drinks WHERE LOWER(name) = LOWER(?) AND id != ?",
                        (name, drink_id),
                    )
                ).fetchone()
                if dup:
                    raise CellarStateError(f"酒柜中已有「{name}」", 409)

            meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else current["meta"]
            archived = 1 if payload.get("archived", current["archived"]) else 0
            now = time.time()
            await conn.execute(
                """
                UPDATE cellar_drinks
                SET name = ?, name_en = ?, category = ?, is_alcoholic = ?,
                    abv = ?, serving_ml = ?, std_units = ?, flavor_notes = ?,
                    collection_name = ?, private_notes = ?, meta_json = ?,
                    archived = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    str(payload.get("name_en", current["name_en"]) or "").strip()[:80],
                    category,
                    1 if is_alcoholic else 0,
                    round(abv, 1),
                    serving_ml,
                    round(std_units, 2),
                    str(payload.get("flavor_notes", current["flavor_notes"]) or "").strip()[:500],
                    str(payload.get("collection_name", current["collection_name"]) or "").strip()[:80],
                    str(payload.get("private_notes", current["private_notes"]) or "").strip()[:1000],
                    json.dumps(meta, ensure_ascii=False),
                    archived,
                    now,
                    drink_id,
                ),
            )
            updated = await find_drink(conn, drink_id=drink_id, include_archived=True)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(extra={"drinks_changed": True})
    return updated


async def save_drink_image(drink_id: str, data: bytes) -> dict[str, Any]:
    _require_enabled()
    ext = _detect_image_ext(data)
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        current = await find_drink(conn, drink_id=drink_id, include_archived=True)
        if not current:
            raise CellarStateError("酒柜中找不到这杯饮品", 404)
        filename = _safe_filename(f"{drink_id}_{uuid.uuid4().hex[:8]}{ext}")
        target = cellar_images_dir() / filename
        target.write_bytes(data)
        old = current.get("image_path") or ""
        await conn.execute(
            "UPDATE cellar_drinks SET image_path = ?, updated_at = ? WHERE id = ?",
            (filename, time.time(), drink_id),
        )
        updated = await find_drink(conn, drink_id=drink_id, include_archived=True)
        await conn.commit()
    if old and old != filename:
        try:
            old_path = cellar_images_dir() / _safe_filename(old)
            if old_path.is_file():
                old_path.unlink()
        except Exception:
            pass
    await _broadcast_cellar_update(extra={"drinks_changed": True})
    return updated


def get_drink_image_path(filename: str) -> Path:
    safe = _safe_filename(filename)
    path = cellar_images_dir() / safe
    if not path.is_file():
        raise CellarStateError("图片不存在", 404)
    return path


# ── 可关联的现有聊天空间查询 ─────────────────────────────

async def list_linkable_spaces() -> dict[str, Any]:
    """返回可关联开酒局的现有聊天窗口（私聊、Lumi 单聊、群聊）。"""
    async with get_db() as conn:
        conn.row_factory = aiosqlite.Row
        await ensure_cellar_tables(conn)
        priv_rows = await (
            await conn.execute(
                "SELECT id, title, updated_at FROM conversations ORDER BY updated_at DESC LIMIT 20"
            )
        ).fetchall()
        room_rows = await (
            await conn.execute(
                "SELECT id, title, type, updated_at FROM chatroom_rooms ORDER BY updated_at DESC LIMIT 30"
            )
        ).fetchall()
        group_rooms = []
        direct_rooms = []
        for r in room_rows:
            try:
                roster = await scenes.roster(conn, r["id"])
            except Exception:
                continue
            speakers = [m for m in roster.speakers if m in V1_RESIDENT_IDS]
            item = {
                "id": r["id"],
                "title": r["title"],
                "type": r["type"],
                "speakers": speakers,
                "updated_at": float(r["updated_at"] or 0.0),
            }
            if r["type"] == scenes.DIRECT and speakers == ["connor"]:
                direct_rooms.append(item)
            elif r["type"] == scenes.GROUP and speakers:
                group_rooms.append(item)
        return {
            "private_chats": [
                {"id": r["id"], "title": r["title"], "updated_at": float(r["updated_at"] or 0.0)}
                for r in priv_rows
            ],
            "direct_rooms": direct_rooms,
            "group_rooms": group_rooms,
        }


# ── 酒局快照组装 ──────────────────────────────────────

async def _record_simple_event(
    db,
    *,
    session_id: str,
    actor_id: str,
    event_type: str,
    target_actor_id: str = "",
    drink_id: str = "",
    drink_name: str = "",
    std_units: float = 0.0,
    note: str = "",
    source_msg_id: str = "",
    idempotency_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    db.row_factory = aiosqlite.Row
    if idempotency_key:
        existing = await (
            await db.execute("SELECT * FROM cellar_events WHERE idempotency_key = ?", (idempotency_key,))
        ).fetchone()
        if existing is not None:
            return dict(existing)
    ev_id = "cev_" + uuid.uuid4().hex[:16]
    await db.execute(
        """
        INSERT INTO cellar_events (
            id, session_id, actor_id, target_actor_id, event_type,
            drink_id, drink_name, std_units, effective_delta,
            level_before, level_after, note, source_msg_id, idempotency_key, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, NULL, NULL, ?, ?, ?, ?)
        """,
        (
            ev_id,
            session_id,
            actor_id,
            target_actor_id,
            event_type,
            drink_id,
            drink_name,
            float(std_units or 0.0),
            str(note or "")[:240],
            str(source_msg_id or ""),
            idempotency_key,
            ts,
        ),
    )
    row = await (await db.execute("SELECT * FROM cellar_events WHERE id = ?", (ev_id,))).fetchone()
    return dict(row)


async def _hydrate_session(db, session_row: dict[str, Any], *, event_limit: int = 30) -> dict[str, Any]:
    db.row_factory = aiosqlite.Row
    sid = str(session_row["id"])
    labels = actor_labels()

    cup_rows = await (
        await db.execute(
            "SELECT * FROM cellar_cups WHERE session_id = ? ORDER BY joined_at ASC, actor_id ASC",
            (sid,),
        )
    ).fetchall()
    cups: list[dict[str, Any]] = []
    for raw in cup_rows:
        item = dict(raw)
        actor = item["actor_id"]
        intox = None
        if actor != "user":
            try:
                intox = await get_actor_intoxication(actor, include_recent_drinks=False, db=db)
            except Exception:
                intox = None
        cups.append({
            "actor_id": actor,
            "name": labels.get(actor, actor),
            "in_seat": bool(item["in_seat"]),
            "current_drink_id": item["current_drink_id"],
            "current_drink_name": item["current_drink_name"],
            "offered_drink_id": item["offered_drink_id"],
            "offered_drink_name": item["offered_drink_name"],
            "offered_by": item["offered_by"],
            "offered_by_name": labels.get(item["offered_by"], item["offered_by"]) if item["offered_by"] else "",
            "offered_at": float(item["offered_at"] or 0.0),
            "drinks_count": int(item["drinks_count"] or 0),
            "joined_at": float(item["joined_at"] or 0.0),
            "left_at": item["left_at"],
            "intoxication": intox,
        })

    ev_rows = await (
        await db.execute(
            "SELECT * FROM cellar_events WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
            (sid, int(event_limit)),
        )
    ).fetchall()
    events = []
    for raw in reversed(ev_rows):
        ev = dict(raw)
        ev["actor_name"] = labels.get(ev["actor_id"], ev["actor_id"])
        ev["target_name"] = labels.get(ev["target_actor_id"], ev["target_actor_id"]) if ev["target_actor_id"] else ""
        events.append(ev)

    space_type = str(session_row.get("space_type") or "solo")
    space_id = str(session_row.get("space_id") or "")
    space_url = ""
    if space_type == "private_chat" and space_id:
        space_url = f"/chat?conv={space_id}"
    elif space_type in ("chatroom_direct", "chatroom_group") and space_id:
        space_url = f"/chatroom?room={space_id}"
    elif space_type == "peer_dm":
        space_url = "/chatroom"

    return {
        "id": sid,
        "title": str(session_row.get("title") or ""),
        "mode": str(session_row.get("mode") or "solo"),
        "status": str(session_row.get("status") or "active"),
        "space_type": space_type,
        "space_id": space_id,
        "space_url": space_url,
        "host_present": bool(session_row.get("host_present", 1)),
        "started_by": str(session_row.get("started_by") or "user"),
        "started_at": float(session_row.get("started_at") or 0.0),
        "ended_at": session_row.get("ended_at"),
        "summary_note": str(session_row.get("summary_note") or ""),
        "cups": cups,
        "events": events,
    }


async def get_active_session_for_space(space_type: str, space_id: str, *, db=None) -> dict[str, Any] | None:
    if not is_cellar_enabled():
        return None
    st = str(space_type or "").strip()
    sid = str(space_id or "").strip()
    if st not in VALID_SPACE_TYPES or (st != "solo" and not sid):
        return None

    async def _query(conn) -> dict[str, Any] | None:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(
            """
            SELECT * FROM cellar_sessions
            WHERE space_type = ? AND space_id = ? AND status = 'active'
            ORDER BY started_at DESC LIMIT 1
            """,
            (st, sid),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return await _hydrate_session(conn, dict(row))

    if db is not None:
        return await _query(db)
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        result = await _query(conn)
        await conn.commit()
        return result


async def get_session(session_id: str, *, db=None) -> dict[str, Any] | None:
    async def _query(conn) -> dict[str, Any] | None:
        conn.row_factory = aiosqlite.Row
        row = await (
            await conn.execute("SELECT * FROM cellar_sessions WHERE id = ?", (session_id,))
        ).fetchone()
        if not row:
            return None
        return await _hydrate_session(conn, dict(row), event_limit=80)

    if db is not None:
        return await _query(db)
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        result = await _query(conn)
        await conn.commit()
        return result


async def list_sessions(*, status: str = "", limit: int = 30) -> list[dict[str, Any]]:
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        conn.row_factory = aiosqlite.Row
        if status in ("active", "ended"):
            rows = await (
                await conn.execute(
                    "SELECT * FROM cellar_sessions WHERE status = ? ORDER BY started_at DESC LIMIT ?",
                    (status, int(limit)),
                )
            ).fetchall()
        else:
            rows = await (
                await conn.execute(
                    "SELECT * FROM cellar_sessions ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, started_at DESC LIMIT ?",
                    (int(limit),),
                )
            ).fetchall()
        items = [await _hydrate_session(conn, dict(r), event_limit=12) for r in rows]
        await conn.commit()
        return items


# ── 酒局开局与跨空间关联 ─────────────────────────────────

async def _validate_and_resolve_participants(
    db,
    *,
    mode: str,
    space_type: str,
    space_id: str,
    participants: list[str] | None,
) -> tuple[str, str, list[str], bool]:
    """校验空间存在性并得出 (mode, resolved_space_type, actor_ids, host_present)。"""
    db.row_factory = aiosqlite.Row
    if space_type == "solo":
        raw_parts = [str(p).strip() for p in (participants or ["user"]) if str(p).strip()]
        if not raw_parts:
            raw_parts = ["user"]
        allowed = {"user", *V1_RESIDENT_IDS}
        actors = [p for p in dict.fromkeys(raw_parts) if p in allowed]
        if not actors:
            actors = ["user"]
        host_present = "user" in actors
        return "solo", "solo", actors, host_present

    if space_type == "private_chat":
        row = await (await db.execute("SELECT id FROM conversations WHERE id = ?", (space_id,))).fetchone()
        if not row:
            raise CellarStateError("所选私聊窗口不存在", 404)
        return "duo_user_aion", "private_chat", [scenes.OWNER, residents.PRIMARY], True

    if space_type == "chatroom_direct":
        row = await (
            await db.execute("SELECT id, type FROM chatroom_rooms WHERE id = ?", (space_id,))
        ).fetchone()
        if not row or row["type"] != scenes.DIRECT:
            raise CellarStateError("所选单聊房间不存在", 404)
        roster = await scenes.roster(db, space_id)
        partner = scenes.direct_partner(roster)
        if partner not in V1_RESIDENT_IDS:
            raise CellarStateError("V1 酒窖仅支持岚与 Lumi", 400)
        resolved_mode = "duo_user_lumi" if partner == residents.COMPANION else "duo_user_aion"
        return resolved_mode, "chatroom_direct", [scenes.OWNER, partner], True

    if space_type == "chatroom_group":
        row = await (
            await db.execute("SELECT id, type FROM chatroom_rooms WHERE id = ?", (space_id,))
        ).fetchone()
        if not row or row["type"] != scenes.GROUP:
            raise CellarStateError("所选群聊房间不存在", 404)
        roster = await scenes.roster(db, space_id)
        speakers = [s for s in roster.speakers if s in V1_RESIDENT_IDS]
        if not speakers:
            raise CellarStateError("当前群聊内没有可参与酒局的居民", 400)
        req_actors = [str(p).strip() for p in (participants or []) if str(p).strip()]
        if req_actors:
            selected_ai = [a for a in dict.fromkeys(req_actors) if a in speakers]
            if not selected_ai:
                selected_ai = speakers
            host_present = scenes.OWNER in req_actors
        else:
            selected_ai = speakers
            host_present = mode != "duo_ai_only"
        actors = ([scenes.OWNER] if host_present else []) + selected_ai
        legacy_set = set(residents.LEGACY_IDS)
        if not host_present and set(selected_ai) == legacy_set:
            resolved_mode = "duo_ai_only"
        elif host_present and set(selected_ai) == legacy_set:
            resolved_mode = "trio"
        elif host_present and selected_ai == [residents.PRIMARY]:
            resolved_mode = "duo_user_aion"
        elif host_present and selected_ai == [residents.COMPANION]:
            resolved_mode = "duo_user_lumi"
        else:
            resolved_mode = mode if mode in VALID_SESSION_MODES else "custom"
        return resolved_mode, "chatroom_group", actors, host_present

    if space_type == "peer_dm":
        row = await (
            await db.execute("SELECT id FROM peer_dm_exchanges WHERE id = ?", (space_id,))
        ).fetchone()
        if not row:
            raise CellarStateError("所选双人交流会话不存在", 404)
        return "duo_ai_only", "peer_dm", list(residents.LEGACY_IDS), False

    raise CellarStateError("不支持的酒局空间类型", 400)


async def _create_new_group_room_for_cellar(title: str, ai_members: list[str]) -> str:
    """仅当用户在酒窖页显式选择新建群聊组局时，复用聊天室正式建房接口。"""
    from routes.chatroom import RoomCreate, create_room

    members = [m for m in dict.fromkeys(ai_members) if m in V1_RESIDENT_IDS]
    if not members:
        members = list(residents.LEGACY_IDS)
    room_title = (title or "不知归酒窖").strip()[:60]
    created = await create_room(RoomCreate(title=room_title, type=scenes.GROUP, members=members))
    return str(created["id"])


async def start_session(
    *,
    mode: str = "solo",
    space_type: str = "solo",
    space_id: str = "",
    title: str = "",
    participants: list[str] | None = None,
    create_new_room: bool = False,
    started_by: str = "user",
    opener: str | None = None,
    opener_context: str = "",
) -> dict[str, Any]:
    """发起一场新酒局。

    默认沿用发起时所在的已有聊天空间（私聊/Lumi单聊/群聊/AI双人交流）；
    独自小酌无需聊天窗口；仅当 create_new_room=True 时才通过聊天室接口创建新房。
    """
    _require_enabled()
    req_mode = str(mode or "solo").strip()
    if req_mode not in VALID_SESSION_MODES:
        raise CellarStateError("不支持的酒局组合", 400)

    req_space_type = str(space_type or "solo").strip()
    req_space_id = str(space_id or "").strip()

    # 岚 + Lumi 纯 AI 自主对饮：若未传既有 space_id，默认复用 peer_dm.start_exchange。
    if req_mode == "duo_ai_only" and req_space_type == "peer_dm" and not req_space_id:
        import peer_dm

        exchange_id = await peer_dm.start_exchange(
            opener=opener if opener in V1_RESIDENT_IDS else None,
            opener_context=opener_context or "你们来到了楼下的「不知归」酒窖小酌聊天。",
        )
        if not exchange_id:
            raise CellarStateError("岚与 Lumi 当前正在另一场双人交流中，请稍后再试", 409)
        req_space_id = exchange_id

    if create_new_room:
        if req_space_type != "chatroom_group":
            req_space_type = "chatroom_group"
        ai_members = [p for p in (participants or []) if p in V1_RESIDENT_IDS]
        if not ai_members:
            if req_mode == "duo_user_aion":
                ai_members = [residents.PRIMARY]
            elif req_mode == "duo_user_lumi":
                ai_members = [residents.COMPANION]
            else:
                ai_members = list(residents.LEGACY_IDS)
        req_space_id = await _create_new_group_room_for_cellar(title or "不知归酒窖", ai_members)

    if req_space_type not in VALID_SPACE_TYPES:
        raise CellarStateError("无效的酒局空间类型", 400)

    now = time.time()
    session_id = "csess_" + uuid.uuid4().hex[:14]

    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        try:
            if req_space_type != "solo":
                existing = await (
                    await conn.execute(
                        """
                        SELECT * FROM cellar_sessions
                        WHERE space_type = ? AND space_id = ? AND status = 'active'
                        LIMIT 1
                        """,
                        (req_space_type, req_space_id),
                    )
                ).fetchone()
                if existing is not None:
                    hydrated = await _hydrate_session(conn, dict(existing))
                    await conn.commit()
                    return hydrated

            resolved_mode, resolved_space_type, actors, host_present = await _validate_and_resolve_participants(
                conn,
                mode=req_mode,
                space_type=req_space_type,
                space_id=req_space_id,
                participants=participants,
            )
            labels = actor_labels()
            default_title = (
                "独自小酌"
                if resolved_mode == "solo"
                else " · ".join(labels.get(a, a) for a in actors) + " 的酒局"
            )
            clean_title = (title or default_title).strip()[:80]
            await conn.execute(
                """
                INSERT INTO cellar_sessions (
                    id, title, mode, status, space_type, space_id,
                    host_present, started_by, started_at, ended_at, summary_note
                ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, NULL, '')
                """,
                (
                    session_id,
                    clean_title,
                    resolved_mode,
                    resolved_space_type,
                    req_space_id if resolved_space_type != "solo" else "",
                    1 if host_present else 0,
                    str(started_by or "user"),
                    now,
                ),
            )
            for actor in actors:
                await conn.execute(
                    """
                    INSERT INTO cellar_cups (
                        session_id, actor_id, in_seat, current_drink_id, current_drink_name,
                        offered_drink_id, offered_drink_name, offered_by, offered_at,
                        drinks_count, joined_at, left_at, updated_at
                    ) VALUES (?, ?, 1, '', '', '', '', '', 0.0, 0, ?, NULL, ?)
                    """,
                    (session_id, actor, now, now),
                )
            await _record_simple_event(
                conn,
                session_id=session_id,
                actor_id=str(started_by or "user"),
                event_type="start",
                note=clean_title,
                now=now,
            )
            row = await (await conn.execute("SELECT * FROM cellar_sessions WHERE id = ?", (session_id,))).fetchone()
            session = await _hydrate_session(conn, dict(row))
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    await _broadcast_cellar_update(session)
    return session


# ── 酒桌互动动作（点酒、喝、拒绝、换酒、碰杯、续杯、醒酒、入席/离席、散场） ──

async def _load_active_session_row(db, session_id: str) -> dict[str, Any]:
    db.row_factory = aiosqlite.Row
    row = await (await db.execute("SELECT * FROM cellar_sessions WHERE id = ?", (session_id,))).fetchone()
    if not row:
        raise CellarStateError("酒局不存在", 404)
    if row["status"] != "active":
        raise CellarStateError("这场酒局已经散场了", 409)
    return dict(row)


async def _ensure_cup_in_seat(db, session_id: str, actor_id: str) -> dict[str, Any]:
    db.row_factory = aiosqlite.Row
    row = await (
        await db.execute(
            "SELECT * FROM cellar_cups WHERE session_id = ? AND actor_id = ?",
            (session_id, actor_id),
        )
    ).fetchone()
    if not row or not int(row["in_seat"]):
        raise CellarStateError("该参与者当前不在酒桌席上", 409)
    return dict(row)


async def offer_drink(
    session_id: str,
    *,
    from_actor: str,
    target_actor: str,
    drink_id: str = "",
    drink_name: str = "",
    note: str = "",
    source_msg_id: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """点酒/递酒/回敬：只把酒放到对方酒杯前待回应，绝不自动增加对方醉意。"""
    _require_enabled()
    now = time.time()
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await _load_active_session_row(conn, session_id)
            await _ensure_cup_in_seat(conn, session_id, from_actor)
            await _ensure_cup_in_seat(conn, session_id, target_actor)
            drink = await find_drink(conn, drink_id=drink_id, name=drink_name)
            if not drink:
                raise CellarStateError(f"酒柜中没有「{drink_name or drink_id}」", 404)
            await conn.execute(
                """
                UPDATE cellar_cups
                SET offered_drink_id = ?, offered_drink_name = ?, offered_by = ?, offered_at = ?, updated_at = ?
                WHERE session_id = ? AND actor_id = ?
                """,
                (drink["id"], drink["name"], from_actor, now, now, session_id, target_actor),
            )
            ev = await _record_simple_event(
                conn,
                session_id=session_id,
                actor_id=from_actor,
                target_actor_id=target_actor,
                event_type="offer",
                drink_id=drink["id"],
                drink_name=drink["name"],
                std_units=drink["std_units"],
                note=note,
                source_msg_id=source_msg_id,
                idempotency_key=idempotency_key,
                now=now,
            )
            s_row = await _load_active_session_row(conn, session_id)
            session = await _hydrate_session(conn, s_row)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev, "drink": drink}


async def consume_drink(
    session_id: str,
    *,
    actor_id: str,
    drink_id: str = "",
    drink_name: str = "",
    custom_user_drink_name: str = "",
    event_type: str = "drink",
    note: str = "",
    source_msg_id: str = "",
    idempotency_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """参与者自己喝下一杯（接受递酒 / 自点 / 换杯 / 续杯 / 喝醒酒茶）。

    规则：
    - 居民必须引用酒柜中已有饮品，不允许自填虚拟醉意旁路；
    - 知（user）允许选择酒柜饮品或自由输入自定义无酒精/日常饮品名，且不计算任何醉意值。
    """
    _require_enabled()
    ts = time.time() if now is None else float(now)
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await _load_active_session_row(conn, session_id)
            cup = await _ensure_cup_in_seat(conn, session_id, actor_id)

            target_drink_id = drink_id
            target_drink_name = drink_name
            if event_type == "refill" and not target_drink_id and not target_drink_name:
                target_drink_id = cup["current_drink_id"]
                target_drink_name = cup["current_drink_name"]
            elif not target_drink_id and not target_drink_name and cup["offered_drink_id"]:
                target_drink_id = cup["offered_drink_id"]
                target_drink_name = cup["offered_drink_name"]

            drink = await find_drink(conn, drink_id=target_drink_id, name=target_drink_name)
            if drink is None:
                if actor_id == "user" and (custom_user_drink_name or target_drink_name):
                    custom_name = str(custom_user_drink_name or target_drink_name).strip()[:60]
                    drink = {
                        "id": "",
                        "name": custom_name,
                        "std_units": 0.0,
                        "category": "non_alcoholic",
                    }
                else:
                    raise CellarStateError(
                        f"酒柜中没有「{target_drink_name or target_drink_id}」，请从酒柜已有饮品中选择",
                        404,
                    )

            if event_type == "sober" and float(drink["std_units"]) >= 0:
                raise CellarStateError(f"「{drink['name']}」不是醒酒饮品，不能用于醒酒", 400)

            actual_event_type = "sober" if float(drink["std_units"]) < 0 else event_type
            duplicate = False
            intox_state = None
            if actor_id == "user":
                ev = await _record_simple_event(
                    conn,
                    session_id=session_id,
                    actor_id="user",
                    event_type=actual_event_type,
                    drink_id=drink["id"],
                    drink_name=drink["name"],
                    std_units=0.0,
                    note=note,
                    source_msg_id=source_msg_id,
                    idempotency_key=idempotency_key,
                    now=ts,
                )
            else:
                settled = await apply_intoxication_delta(
                    conn,
                    actor_id=actor_id,
                    std_units=float(drink["std_units"]),
                    drink_id=drink["id"],
                    drink_name=drink["name"],
                    session_id=session_id,
                    event_type=actual_event_type,
                    note=note,
                    source_msg_id=source_msg_id,
                    idempotency_key=idempotency_key,
                    now=ts,
                )
                duplicate = bool(settled["duplicate"])
                ev = settled["event"]
                intox_state = settled["state"]

            if not duplicate:
                await conn.execute(
                    """
                    UPDATE cellar_cups
                    SET current_drink_id = ?, current_drink_name = ?,
                        offered_drink_id = '', offered_drink_name = '', offered_by = '', offered_at = 0.0,
                        drinks_count = drinks_count + 1, updated_at = ?
                    WHERE session_id = ? AND actor_id = ?
                    """,
                    (drink["id"], drink["name"], ts, session_id, actor_id),
                )
            s_row = await _load_active_session_row(conn, session_id)
            session = await _hydrate_session(conn, s_row)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev, "drink": drink, "state": intox_state, "duplicate": duplicate}


async def decline_offer(
    session_id: str,
    *,
    actor_id: str,
    reason: str = "",
    source_msg_id: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """拒绝递到面前的饮品（清空待回应槽位，绝不涨醉意）。"""
    _require_enabled()
    now = time.time()
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await _load_active_session_row(conn, session_id)
            cup = await _ensure_cup_in_seat(conn, session_id, actor_id)
            offered_id = cup["offered_drink_id"]
            offered_name = cup["offered_drink_name"]
            offered_by = cup["offered_by"]
            await conn.execute(
                """
                UPDATE cellar_cups
                SET offered_drink_id = '', offered_drink_name = '', offered_by = '', offered_at = 0.0, updated_at = ?
                WHERE session_id = ? AND actor_id = ?
                """,
                (now, session_id, actor_id),
            )
            ev = await _record_simple_event(
                conn,
                session_id=session_id,
                actor_id=actor_id,
                target_actor_id=offered_by,
                event_type="decline",
                drink_id=offered_id,
                drink_name=offered_name,
                note=reason,
                source_msg_id=source_msg_id,
                idempotency_key=idempotency_key,
                now=now,
            )
            s_row = await _load_active_session_row(conn, session_id)
            session = await _hydrate_session(conn, s_row)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev}


async def toast_actors(
    session_id: str,
    *,
    actor_id: str,
    target_actor: str = "",
    note: str = "",
    source_msg_id: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """碰杯事件：记录酒桌互动，不强制额外计杯。"""
    _require_enabled()
    now = time.time()
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await _load_active_session_row(conn, session_id)
            cup = await _ensure_cup_in_seat(conn, session_id, actor_id)
            if target_actor:
                await _ensure_cup_in_seat(conn, session_id, target_actor)
            ev = await _record_simple_event(
                conn,
                session_id=session_id,
                actor_id=actor_id,
                target_actor_id=target_actor,
                event_type="toast",
                drink_id=cup["current_drink_id"],
                drink_name=cup["current_drink_name"],
                note=note,
                source_msg_id=source_msg_id,
                idempotency_key=idempotency_key,
                now=now,
            )
            s_row = await _load_active_session_row(conn, session_id)
            session = await _hydrate_session(conn, s_row)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev}


async def join_seat(
    session_id: str,
    *,
    actor_id: str,
    sync_chatroom_member: bool = True,
) -> dict[str, Any]:
    """中途入席。

    - 若酒局关联群聊且居民尚未在房间成员表中，先复用聊天室完整 add_room_member 流程
      （工作记忆清理、匿名映射与群聊广播），再更新酒桌席位；
    - 知中途入席仅更新 host_present 与 cellar_cups，不动 chatroom_members 常驻 user。
    """
    _require_enabled()
    actor = str(actor_id or "").strip()
    if actor not in ("user", *V1_RESIDENT_IDS):
        raise CellarStateError("V1 仅支持知、岚或 Lumi 入席", 400)

    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        s_row = await _load_active_session_row(conn, session_id)
        space_type = s_row["space_type"]
        space_id = s_row["space_id"]
        need_room_join = False
        if space_type == "chatroom_group" and actor != "user" and sync_chatroom_member:
            roster = await scenes.roster(conn, space_id)
            if actor not in roster.ids:
                need_room_join = True
        elif space_type == "private_chat" and actor not in ("user", "aion"):
            raise CellarStateError("当前私聊窗口仅支持知与岚；如需三人同饮请在群聊开局", 400)
        elif space_type == "chatroom_direct" and actor != "user":
            roster = await scenes.roster(conn, space_id)
            if actor not in roster.ids:
                raise CellarStateError("当前单聊窗口不能加第三位成员；如需三人同饮请在群聊开局", 400)
        elif space_type == "peer_dm" and actor == "user":
            raise CellarStateError("岚与 Lumi 的双人交流保持其原隐私边界，知不直接加入该会话", 400)

    if need_room_join:
        from routes.chatroom import MemberAdd, add_room_member

        await add_room_member(space_id, MemberAdd(member_id=actor))

    now = time.time()
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await _load_active_session_row(conn, session_id)
            await conn.execute(
                """
                INSERT INTO cellar_cups (
                    session_id, actor_id, in_seat, current_drink_id, current_drink_name,
                    offered_drink_id, offered_drink_name, offered_by, offered_at,
                    drinks_count, joined_at, left_at, updated_at
                ) VALUES (?, ?, 1, '', '', '', '', '', 0.0, 0, ?, NULL, ?)
                ON CONFLICT(session_id, actor_id) DO UPDATE SET
                    in_seat = 1, left_at = NULL, updated_at = excluded.updated_at
                """,
                (session_id, actor, now, now),
            )
            if actor == "user":
                await conn.execute(
                    "UPDATE cellar_sessions SET host_present = 1 WHERE id = ?",
                    (session_id,),
                )
            ev = await _record_simple_event(
                conn,
                session_id=session_id,
                actor_id=actor,
                event_type="join",
                now=now,
            )
            s_row = await _load_active_session_row(conn, session_id)
            session = await _hydrate_session(conn, s_row)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev}


async def leave_seat(
    session_id: str,
    *,
    actor_id: str,
    remove_from_chatroom: bool = False,
    reason: str = "",
    source_msg_id: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """提前离席（不清零已有醉意；群聊可选同步走聊天室完整移出流程）。"""
    _require_enabled()
    actor = str(actor_id or "").strip()
    now = time.time()

    room_to_remove: tuple[str, str] | None = None
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            s_row = await _load_active_session_row(conn, session_id)
            await _ensure_cup_in_seat(conn, session_id, actor)
            await conn.execute(
                """
                UPDATE cellar_cups
                SET in_seat = 0,
                    offered_drink_id = '', offered_drink_name = '', offered_by = '', offered_at = 0.0,
                    left_at = ?, updated_at = ?
                WHERE session_id = ? AND actor_id = ?
                """,
                (now, now, session_id, actor),
            )
            if actor == "user":
                await conn.execute(
                    "UPDATE cellar_sessions SET host_present = 0 WHERE id = ?",
                    (session_id,),
                )
            ev = await _record_simple_event(
                conn,
                session_id=session_id,
                actor_id=actor,
                event_type="leave",
                note=reason,
                source_msg_id=source_msg_id,
                idempotency_key=idempotency_key,
                now=now,
            )
            if (
                remove_from_chatroom
                and actor != "user"
                and s_row["space_type"] == "chatroom_group"
                and s_row["space_id"]
            ):
                room_to_remove = (s_row["space_id"], actor)
            s_row = await _load_active_session_row(conn, session_id)
            session = await _hydrate_session(conn, s_row)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    if room_to_remove:
        from routes.chatroom import remove_room_member

        await remove_room_member(room_to_remove[0], room_to_remove[1])

    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev}


async def end_session(
    session_id: str,
    *,
    ended_by: str = "user",
    summary_note: str = "",
) -> dict[str, Any]:
    """散场：只结束酒局记录，不清零居民醉意，也不删除所关联的聊天窗口。"""
    _require_enabled()
    now = time.time()
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await _load_active_session_row(conn, session_id)
            await conn.execute(
                """
                UPDATE cellar_sessions
                SET status = 'ended', ended_at = ?, summary_note = COALESCE(NULLIF(?, ''), summary_note)
                WHERE id = ?
                """,
                (now, str(summary_note or "").strip()[:500], session_id),
            )
            await conn.execute(
                """
                UPDATE cellar_cups
                SET offered_drink_id = '', offered_drink_name = '', offered_by = '', offered_at = 0.0, updated_at = ?
                WHERE session_id = ?
                """,
                (now, session_id),
            )
            ev = await _record_simple_event(
                conn,
                session_id=session_id,
                actor_id=str(ended_by or "user"),
                event_type="end",
                note=str(summary_note or "").strip()[:240],
                now=now,
            )
            conn.row_factory = aiosqlite.Row
            row = await (await conn.execute("SELECT * FROM cellar_sessions WHERE id = ?", (session_id,))).fetchone()
            session = await _hydrate_session(conn, dict(row))
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev}


async def end_session_for_space(space_type: str, space_id: str, *, ended_by: str = "system") -> None:
    """当关联的 peer_dm 结束时静默收尾活跃酒局（绝不抛异常阻断主流程）。"""
    if not space_type or not space_id:
        return
    try:
        active = await get_active_session_for_space(space_type, space_id)
        if active:
            await end_session(active["id"], ended_by=ended_by)
    except Exception:
        pass


async def overview_payload() -> dict[str, Any]:
    """给酒窖独立页面的一次性只读总览数据。"""
    enabled = is_cellar_enabled()
    labels = actor_labels()
    async with get_db() as conn:
        await ensure_cellar_tables(conn)
        drinks = await list_drinks(include_archived=False, db=conn)
        residents_state = []
        for actor in V1_RESIDENT_IDS:
            profile = await get_actor_profile(actor, db=conn)
            intox = await get_actor_intoxication(actor, include_recent_drinks=True, db=conn)
            residents_state.append({
                "actor_id": actor,
                "name": labels.get(actor, actor),
                "profile": profile,
                "intoxication": intox,
            })
        await conn.commit()
    active_sessions = await list_sessions(status="active", limit=10)
    recent_sessions = await list_sessions(status="ended", limit=20)
    return {
        "enabled": enabled,
        "names": labels,
        "drinks": drinks,
        "residents": residents_state,
        "active_sessions": active_sessions,
        "recent_sessions": recent_sessions,
    }


async def sober_resident_action(
    actor_id: str,
    *,
    session_id: str = "",
    drink_id: str = "",
    amount: float | None = None,
    note: str = "",
) -> dict[str, Any]:
    """页面或快捷操作触发的主动醒酒（支持指定醒酒饮品或直接扣减/清零）。"""
    _require_enabled()
    if drink_id and session_id:
        return await consume_drink(
            session_id,
            actor_id=actor_id,
            drink_id=drink_id,
            event_type="sober",
            note=note,
        )
    if drink_id:
        async with get_db() as conn:
            await ensure_cellar_tables(conn)
            drink = await find_drink(conn, drink_id=drink_id)
            if not drink or float(drink["std_units"]) >= 0:
                raise CellarStateError("请选择酒柜中的醒酒饮品", 400)
            settled = await sober_up_actor(
                actor_id,
                amount=abs(float(drink["std_units"])),
                drink_id=drink["id"],
                drink_name=drink["name"],
                note=note,
                db=conn,
            )
            await conn.commit()
        await _broadcast_cellar_update(extra={"actor_updated": actor_id})
        return settled

    settled = await sober_up_actor(
        actor_id,
        amount=amount,
        drink_name="主动醒酒",
        session_id=session_id,
        note=note,
    )
    session = await get_session(session_id) if session_id else None
    await _broadcast_cellar_update(session, extra={"actor_updated": actor_id})
    return {"session": session, **settled}
