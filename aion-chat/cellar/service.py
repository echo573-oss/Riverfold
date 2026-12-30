"""不知归酒窖核心业务服务：共享酒柜、多空间酒局状态机、闭门隐私隔离与成对开席/散场记录。

关键边界：
- 全部只读入口零建表检查、零写库；
- 岚 + Lumi 双人对饮在 peer_dm_exchanges 落库同一事务内绑定酒局（先建局再启动后台任务），
  消除首轮竞态与快速失败孤儿酒局；
- 闭门/待定交流（privacy_mode != 'public'）绝不向公开接口、WS 广播或后续上下文暴露
  饮品名、递酒、拒绝与碰杯明细，同时居民自身醉意状态照常延续；
- 公开聊天酒局在开席与散场时于原聊天空间成对写入结构化系统事件（关联同一 session_id），
  仅这两类明确事件纳入原有记忆整理。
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
    CELLAR_CLOSE_ATTACHMENT_TYPE,
    CELLAR_OPEN_ATTACHMENT_TYPE,
    VALID_CATEGORIES,
    VALID_PRIVACY_MODES,
    VALID_SESSION_MODES,
    VALID_SPACE_TYPES,
    ensure_cellar_tables_if_needed,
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
    labels = {scenes.OWNER: user_name, residents.PRIMARY: aion_name, residents.COMPANION: connor_name}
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
        return scenes.OWNER
    if lower in ("aion", "岚"):
        return residents.PRIMARY
    if lower in ("connor", "lumi"):
        return residents.COMPANION
    labels = actor_labels()
    for actor_id, name in labels.items():
        if name and name.strip().lower() == lower:
            return actor_id
    return ""


def _is_private_session_row(row: dict[str, Any]) -> bool:
    return str(row.get("privacy_mode") or "public") != "public"


async def _broadcast_cellar_update(
    session: dict[str, Any] | None = None,
    *,
    extra: dict[str, Any] | None = None,
) -> None:
    # 闭门或尚未定门的交流绝不向外实时广播酒桌互动或快照细节。
    if session is not None and _is_private_session_row(session):
        return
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
        try:
            cur = await conn.execute(
                f"SELECT * FROM cellar_drinks {where} ORDER BY is_alcoholic DESC, category ASC, created_at ASC",
                args,
            )
            return [_row_to_drink(dict(r)) for r in await cur.fetchall()]
        except aiosqlite.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise

    if db is not None:
        return await _query(db)
    async with get_db() as conn:
        return await _query(conn)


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
        await ensure_cellar_tables_if_needed(conn)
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
        await ensure_cellar_tables_if_needed(conn)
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
        await ensure_cellar_tables_if_needed(conn)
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


# ── 可关联的现有聊天空间查询（纯只读） ─────────────────────

async def list_linkable_spaces() -> dict[str, Any]:
    """返回可关联开酒局的现有聊天窗口（私聊、Lumi 单聊、群聊）。"""
    async with get_db() as conn:
        conn.row_factory = aiosqlite.Row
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
            if r["type"] == scenes.DIRECT and speakers == [residents.COMPANION]:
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


# ── 成对「开席事件 + 散场小结」聊天落库（纳入原有记忆整理） ──────

def _format_local_hm(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(float(ts)))


def _format_local_ymd_hm(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))


def _build_open_notice_text(session: dict[str, Any]) -> str:
    seat_names = "、".join(c["name"] for c in session.get("cups") or [])
    started = _format_local_ymd_hm(session.get("started_at") or time.time())
    title = str(session.get("title") or "").strip()
    title_part = f"（{title}）" if title else ""
    return f"「不知归酒窖 · 开席」{started}，{seat_names}在楼下酒窖入席{title_part}。"


def _build_close_summary_text(session: dict[str, Any]) -> str:
    """纯程序依据本局真实事件汇总散场小结，不额外调用模型。"""
    labels = actor_labels()
    started = _format_local_hm(session.get("started_at") or time.time())
    ended = _format_local_hm(session.get("ended_at") or time.time())
    title = str(session.get("title") or "这场酒局").strip()

    # 统计每位在席/参与者的实际饮品清单（drink/swap/refill/sober）
    per_actor_drinks: dict[str, dict[str, int]] = {}
    per_actor_order: dict[str, list[str]] = {}
    toast_count = 0
    declined_actors: list[str] = []
    left_early_actors: list[str] = []

    for ev in session.get("events") or []:
        if ev.get("is_private"):
            continue
        et = ev.get("event_type")
        actor = str(ev.get("actor_id") or "")
        if et in ("drink", "swap", "refill", "sober"):
            dname = str(ev.get("drink_name") or "").strip()
            if actor and dname:
                per_actor_drinks.setdefault(actor, {})
                per_actor_order.setdefault(actor, [])
                if dname not in per_actor_drinks[actor]:
                    per_actor_order[actor].append(dname)
                    per_actor_drinks[actor][dname] = 0
                per_actor_drinks[actor][dname] += 1
        elif et == "toast":
            toast_count += 1
        elif et == "decline" and actor:
            declined_actors.append(labels.get(actor, actor))
        elif et == "leave" and actor:
            left_early_actors.append(labels.get(actor, actor))

    drink_clauses = []
    for cup in session.get("cups") or []:
        actor = cup["actor_id"]
        name = cup["name"]
        order = per_actor_order.get(actor) or []
        if order:
            items = [
                f"{dn} × {per_actor_drinks[actor][dn]}" if per_actor_drinks[actor][dn] > 1 else dn
                for dn in order
            ]
            drink_clauses.append(f"{name}喝了{'、'.join(items)}")
        elif actor == scenes.OWNER:
            # 主人的饮品只认酒窖点单记录，不从聊天正文推断，客观写“未记录饮品”。
            drink_clauses.append(f"{name}未记录饮品")
        else:
            drink_clauses.append(f"{name}未饮酒")

    parts = [f"「不知归酒窖 · 散场小结」{title}散场（{started}–{ended}）。"]
    if any(per_actor_order.values()):
        parts.append("实际饮酒：" + "；".join(drink_clauses) + "。")
    else:
        parts.append("席间无人饮酒。")
    extras = []
    if toast_count > 0:
        extras.append(f"碰杯 {toast_count} 次")
    if declined_actors:
        extras.append(f"{'、'.join(dict.fromkeys(declined_actors))}婉拒过递酒")
    if left_early_actors:
        extras.append(f"{'、'.join(dict.fromkeys(left_early_actors))}曾提前离席")
    if extras:
        parts.append("席间动态：" + "，".join(extras) + "。")
    note = str(session.get("summary_note") or "").strip()
    if note:
        parts.append(f"备注：{note}")
    return "".join(parts)


async def _emit_space_session_notice(
    session: dict[str, Any],
    *,
    kind: str,
    content: str,
) -> dict[str, Any] | None:
    """将公开酒局的开席事件或散场小结写入对应原聊天空间（闭门/独酌不写入）。"""
    if _is_private_session_row(session):
        return None
    space_type = str(session.get("space_type") or "")
    space_id = str(session.get("space_id") or "")
    if space_type not in ("private_chat", "chatroom_direct", "chatroom_group") or not space_id:
        return None

    att_type = CELLAR_OPEN_ATTACHMENT_TYPE if kind == "open" else CELLAR_CLOSE_ATTACHMENT_TYPE
    attachments = [
        {
            "type": att_type,
            "session_id": session["id"],
            "mode": session["mode"],
            "memory_eligible": True,
        },
        {"type": "system_model_context"},
    ]
    now = time.time()
    msg_id = f"cellar_{kind}_{uuid.uuid4().hex[:14]}"
    event_payload = None
    try:
        async with get_db() as db:
            if space_type == "private_chat":
                from private_messages import insert_private_message

                message = {
                    "id": msg_id,
                    "conv_id": space_id,
                    "role": "system",
                    "content": content,
                    "created_at": now,
                    "attachments": attachments,
                }
                event_payload = await insert_private_message(db, message)
                await db.commit()
            else:
                await scenes.check_room(db, space_id, "system")
                from room_messages import insert_room_message

                message = {
                    "id": msg_id,
                    "room_id": space_id,
                    "sender": "system",
                    "content": content,
                    "created_at": now,
                    "attachments": attachments,
                }
                event_payload = await insert_room_message(db, message)
                await db.commit()
        if event_payload:
            await manager.broadcast(event_payload)
        return event_payload
    except Exception:
        return None


# ── 酒局快照组装（含闭门脱敏） ─────────────────────────────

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
    is_private: bool = False,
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
            level_before, level_after, note, source_msg_id, is_private, idempotency_key, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, NULL, NULL, ?, ?, ?, ?, ?)
        """,
        (
            ev_id,
            session_id,
            actor_id,
            target_actor_id,
            event_type,
            "" if is_private else drink_id,
            "" if is_private else drink_name,
            float(std_units or 0.0),
            "" if is_private else str(note or "")[:240],
            "" if is_private else str(source_msg_id or ""),
            1 if is_private else 0,
            idempotency_key,
            ts,
        ),
    )
    row = await (await db.execute("SELECT * FROM cellar_events WHERE id = ?", (ev_id,))).fetchone()
    return dict(row)


async def _hydrate_session(
    db,
    session_row: dict[str, Any],
    *,
    event_limit: int = 30,
    redact_private: bool = True,
) -> dict[str, Any]:
    db.row_factory = aiosqlite.Row
    sid = str(session_row["id"])
    labels = actor_labels()
    privacy_mode = str(session_row.get("privacy_mode") or "public")
    hide_details = redact_private and privacy_mode != "public"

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
        if actor != scenes.OWNER:
            try:
                intox = await get_actor_intoxication(actor, include_recent_drinks=False, db=db)
            except Exception:
                intox = None
        if hide_details:
            cups.append({
                "actor_id": actor,
                "name": labels.get(actor, actor),
                "in_seat": bool(item["in_seat"]),
                "current_drink_id": "",
                "current_drink_name": "",
                "offered_drink_id": "",
                "offered_drink_name": "",
                "offered_by": "",
                "offered_by_name": "",
                "offered_at": 0.0,
                "drinks_count": 0,
                "joined_at": float(item["joined_at"] or 0.0),
                "left_at": item["left_at"],
                "intoxication": intox,
            })
        else:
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

    events: list[dict[str, Any]] = []
    if not hide_details:
        ev_rows = await (
            await db.execute(
                "SELECT * FROM cellar_events WHERE session_id = ? AND is_private = 0 ORDER BY created_at DESC LIMIT ?",
                (sid, int(event_limit)),
            )
        ).fetchall()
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
        "privacy_mode": privacy_mode,
        "host_present": bool(session_row.get("host_present", 1)),
        "started_by": str(session_row.get("started_by") or "user"),
        "started_at": float(session_row.get("started_at") or 0.0),
        "ended_at": session_row.get("ended_at"),
        "summary_note": "" if hide_details else str(session_row.get("summary_note") or ""),
        "cups": cups,
        "events": events,
    }


async def get_active_session_for_space(
    space_type: str,
    space_id: str,
    *,
    redact_private: bool = True,
    db=None,
) -> dict[str, Any] | None:
    """纯只读查询指定聊天空间的活跃酒局（零建表、零写库）。"""
    if not is_cellar_enabled():
        return None
    st = str(space_type or "").strip()
    sid = str(space_id or "").strip()
    if st not in VALID_SPACE_TYPES or (st != "solo" and not sid):
        return None

    async def _query(conn) -> dict[str, Any] | None:
        conn.row_factory = aiosqlite.Row
        try:
            row = await (
                await conn.execute(
                    """
                    SELECT * FROM cellar_sessions
                    WHERE space_type = ? AND space_id = ? AND status = 'active'
                    ORDER BY started_at DESC LIMIT 1
                    """,
                    (st, sid),
                )
            ).fetchone()
        except aiosqlite.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        if row is None:
            return None
        return await _hydrate_session(conn, dict(row), redact_private=redact_private)

    if db is not None:
        return await _query(db)
    async with get_db() as conn:
        return await _query(conn)


async def get_session(session_id: str, *, redact_private: bool = True, db=None) -> dict[str, Any] | None:
    async def _query(conn) -> dict[str, Any] | None:
        conn.row_factory = aiosqlite.Row
        try:
            row = await (
                await conn.execute("SELECT * FROM cellar_sessions WHERE id = ?", (session_id,))
            ).fetchone()
        except aiosqlite.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        if not row:
            return None
        return await _hydrate_session(conn, dict(row), event_limit=80, redact_private=redact_private)

    if db is not None:
        return await _query(db)
    async with get_db() as conn:
        return await _query(conn)


async def list_sessions(*, status: str = "", limit: int = 30) -> list[dict[str, Any]]:
    async with get_db() as conn:
        conn.row_factory = aiosqlite.Row
        try:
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
        except aiosqlite.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [await _hydrate_session(conn, dict(r), event_limit=12, redact_private=True) for r in rows]


async def set_session_privacy_for_space(space_type: str, space_id: str, privacy_mode: str) -> None:
    """同步 peer_dm 首轮确定的开门/闭门状态；决定闭门时立即清理本局任何公开互动痕迹。"""
    if privacy_mode not in VALID_PRIVACY_MODES or not space_type or not space_id:
        return
    try:
        async with get_db() as conn:
            await ensure_cellar_tables_if_needed(conn)
            conn.row_factory = aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            try:
                row = await (
                    await conn.execute(
                        """
                        SELECT id FROM cellar_sessions
                        WHERE space_type = ? AND space_id = ? AND status = 'active'
                        ORDER BY started_at DESC LIMIT 1
                        """,
                        (space_type, space_id),
                    )
                ).fetchone()
                if not row:
                    await conn.rollback()
                    return
                sid = row["id"]
                await conn.execute(
                    "UPDATE cellar_sessions SET privacy_mode = ? WHERE id = ?",
                    (privacy_mode, sid),
                )
                broadcast_session = None
                if privacy_mode == "closed":
                    await conn.execute(
                        """
                        UPDATE cellar_cups
                        SET current_drink_id = '', current_drink_name = '',
                            offered_drink_id = '', offered_drink_name = '',
                            offered_by = '', offered_at = 0.0, drinks_count = 0
                        WHERE session_id = ?
                        """,
                        (sid,),
                    )
                    await conn.execute(
                        """
                        DELETE FROM cellar_events
                        WHERE session_id = ? AND event_type NOT IN ('start', 'end', 'drink', 'swap', 'refill', 'sober')
                        """,
                        (sid,),
                    )
                    await conn.execute(
                        """
                        UPDATE cellar_events
                        SET is_private = 1, drink_id = '', drink_name = '', note = '', source_msg_id = ''
                        WHERE session_id = ?
                        """,
                        (sid,),
                    )
                elif privacy_mode == "public":
                    await conn.execute(
                        "UPDATE cellar_events SET is_private = 0 WHERE session_id = ? AND event_type = 'start'",
                        (sid,),
                    )
                    updated_row = await (
                        await conn.execute("SELECT * FROM cellar_sessions WHERE id = ?", (sid,))
                    ).fetchone()
                    if updated_row:
                        broadcast_session = await _hydrate_session(conn, dict(updated_row), redact_private=True)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        if broadcast_session is not None:
            await _broadcast_cellar_update(broadcast_session)
    except Exception:
        pass


# ── 酒局开局与跨空间关联 ─────────────────────────────────

async def _validate_and_resolve_participants(
    db,
    *,
    mode: str,
    space_type: str,
    space_id: str,
    participants: list[str] | None,
) -> tuple[str, str, list[str], bool]:
    db.row_factory = aiosqlite.Row
    if space_type == "solo":
        raw_parts = [str(p).strip() for p in (participants or [scenes.OWNER]) if str(p).strip()]
        if not raw_parts:
            raw_parts = [scenes.OWNER]
        allowed = {scenes.OWNER, *V1_RESIDENT_IDS}
        actors = [p for p in dict.fromkeys(raw_parts) if p in allowed]
        if not actors:
            actors = [scenes.OWNER]
        host_present = scenes.OWNER in actors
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
    from routes.chatroom import RoomCreate, create_room

    members = [m for m in dict.fromkeys(ai_members) if m in V1_RESIDENT_IDS]
    if not members:
        members = list(residents.LEGACY_IDS)
    room_title = (title or "不知归酒窖").strip()[:60]
    created = await create_room(RoomCreate(title=room_title, type=scenes.GROUP, members=members))
    return str(created["id"])


async def _insert_session_in_tx(
    conn,
    *,
    session_id: str,
    title: str,
    mode: str,
    space_type: str,
    space_id: str,
    privacy_mode: str,
    actors: list[str],
    host_present: bool,
    started_by: str,
    now: float,
) -> dict[str, Any]:
    await conn.execute(
        """
        INSERT INTO cellar_sessions (
            id, title, mode, status, space_type, space_id, privacy_mode,
            host_present, started_by, started_at, ended_at, summary_note
        ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, NULL, '')
        """,
        (
            session_id,
            title,
            mode,
            space_type,
            space_id if space_type != "solo" else "",
            privacy_mode,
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
        note=title,
        is_private=(privacy_mode != "public"),
        now=now,
    )
    conn.row_factory = aiosqlite.Row
    row = await (await conn.execute("SELECT * FROM cellar_sessions WHERE id = ?", (session_id,))).fetchone()
    return await _hydrate_session(conn, dict(row), redact_private=True)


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

    - 岚 + Lumi 双人对饮在 peer_dm_exchanges 落库同一事务内绑定酒局（先建局再启动任务）；
    - 公开聊天酒局落库后在原聊天空间写入成对「开席事件」。
    """
    _require_enabled()
    req_mode = str(mode or "solo").strip()
    if req_mode not in VALID_SESSION_MODES:
        raise CellarStateError("不支持的酒局组合", 400)

    req_space_type = str(space_type or "solo").strip()
    req_space_id = str(space_id or "").strip()
    now = time.time()
    session_id = "csess_" + uuid.uuid4().hex[:14]

    # 岚 + Lumi 双人对饮：通过 peer_dm.start_exchange 的 before_start 回调，
    # 在同一数据库事务中同步写入 cellar_sessions 后再启动后台对话任务，彻底消除竞态与孤儿酒局。
    if req_mode == "duo_ai_only" and req_space_type == "peer_dm" and not req_space_id:
        import peer_dm

        labels = actor_labels()
        actors = list(residents.LEGACY_IDS)
        clean_title = (title or " · ".join(labels.get(a, a) for a in actors) + " 的酒局").strip()[:80]
        created_holder: dict[str, Any] = {}

        async def _bind_in_tx(db, exchange_id: str) -> None:
            await ensure_cellar_tables_if_needed(db)
            created_holder["session"] = await _insert_session_in_tx(
                db,
                session_id=session_id,
                title=clean_title,
                mode="duo_ai_only",
                space_type="peer_dm",
                space_id=exchange_id,
                privacy_mode="pending",
                actors=actors,
                host_present=False,
                started_by=started_by,
                now=now,
            )

        exchange_id = await peer_dm.start_exchange(
            opener=opener if opener in V1_RESIDENT_IDS else None,
            opener_context=opener_context or "你们来到了楼下的「不知归」酒窖小酌聊天。",
            before_start=_bind_in_tx,
        )
        if not exchange_id:
            raise CellarStateError("岚与 Lumi 当前正在另一场双人交流中，请稍后再试", 409)
        return created_holder["session"]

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

    is_newly_created = False
    async with get_db() as conn:
        await ensure_cellar_tables_if_needed(conn)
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
                    hydrated = await _hydrate_session(conn, dict(existing), redact_private=True)
                    await conn.commit()
                    return hydrated

            resolved_mode, resolved_space_type, actors, host_present = await _validate_and_resolve_participants(
                conn,
                mode=req_mode,
                space_type=req_space_type,
                space_id=req_space_id,
                participants=participants,
            )
            privacy_mode = "public"
            if resolved_space_type == "peer_dm":
                ex_row = await (
                    await conn.execute("SELECT mode FROM peer_dm_exchanges WHERE id = ?", (req_space_id,))
                ).fetchone()
                ex_mode = str(ex_row["mode"]) if ex_row else "pending"
                privacy_mode = "public" if ex_mode == "open" else ex_mode

            labels = actor_labels()
            default_title = (
                "独自小酌"
                if resolved_mode == "solo"
                else " · ".join(labels.get(a, a) for a in actors) + " 的酒局"
            )
            clean_title = (title or default_title).strip()[:80]
            session = await _insert_session_in_tx(
                conn,
                session_id=session_id,
                title=clean_title,
                mode=resolved_mode,
                space_type=resolved_space_type,
                space_id=req_space_id,
                privacy_mode=privacy_mode,
                actors=actors,
                host_present=host_present,
                started_by=started_by,
                now=now,
            )
            is_newly_created = True
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    if is_newly_created and session["privacy_mode"] == "public":
        await _emit_space_session_notice(session, kind="open", content=_build_open_notice_text(session))
        await _broadcast_cellar_update(session)
    return session


# ── 酒桌互动动作 ──────────────────────────────────────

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
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            s_row = await _load_active_session_row(conn, session_id)
            is_priv = _is_private_session_row(s_row)
            await _ensure_cup_in_seat(conn, session_id, from_actor)
            await _ensure_cup_in_seat(conn, session_id, target_actor)
            drink = await find_drink(conn, drink_id=drink_id, name=drink_name)
            if not drink:
                raise CellarStateError(f"酒柜中没有「{drink_name or drink_id}」", 404)
            if is_priv:
                # 闭门交流递酒不落盘到公开酒杯/公开事件，也不向外广播。
                session = await _hydrate_session(conn, s_row, redact_private=True)
                await conn.commit()
                return {"session": session, "event": None, "drink": drink, "private": True}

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
                is_private=False,
                idempotency_key=idempotency_key,
                now=now,
            )
            session = await _hydrate_session(conn, s_row, redact_private=True)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev, "drink": drink, "private": False}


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
    """参与者自己喝下一杯（接受递酒 / 自点 / 换杯 / 续杯 / 自主饮用醒酒茶）。"""
    _require_enabled()
    ts = time.time() if now is None else float(now)
    async with get_db() as conn:
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            s_row = await _load_active_session_row(conn, session_id)
            is_priv = _is_private_session_row(s_row)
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
                if actor_id == scenes.OWNER and (custom_user_drink_name or target_drink_name):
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
            if actor_id == scenes.OWNER:
                ev = await _record_simple_event(
                    conn,
                    session_id=session_id,
                    actor_id=scenes.OWNER,
                    event_type=actual_event_type,
                    drink_id=drink["id"],
                    drink_name=drink["name"],
                    std_units=0.0,
                    note=note,
                    source_msg_id=source_msg_id,
                    is_private=is_priv,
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
                    is_private=is_priv,
                    idempotency_key=idempotency_key,
                    now=ts,
                )
                duplicate = bool(settled["duplicate"])
                ev = settled["event"]
                intox_state = settled["state"]

            if not duplicate and not is_priv:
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
            session = await _hydrate_session(conn, s_row, redact_private=True)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev, "drink": drink, "state": intox_state, "duplicate": duplicate, "private": is_priv}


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
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            s_row = await _load_active_session_row(conn, session_id)
            is_priv = _is_private_session_row(s_row)
            cup = await _ensure_cup_in_seat(conn, session_id, actor_id)
            if is_priv:
                session = await _hydrate_session(conn, s_row, redact_private=True)
                await conn.commit()
                return {"session": session, "event": None, "private": True}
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
                is_private=False,
                idempotency_key=idempotency_key,
                now=now,
            )
            session = await _hydrate_session(conn, s_row, redact_private=True)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev, "private": False}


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
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            s_row = await _load_active_session_row(conn, session_id)
            is_priv = _is_private_session_row(s_row)
            cup = await _ensure_cup_in_seat(conn, session_id, actor_id)
            if target_actor:
                await _ensure_cup_in_seat(conn, session_id, target_actor)
            if is_priv:
                session = await _hydrate_session(conn, s_row, redact_private=True)
                await conn.commit()
                return {"session": session, "event": None, "private": True}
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
                is_private=False,
                idempotency_key=idempotency_key,
                now=now,
            )
            session = await _hydrate_session(conn, s_row, redact_private=True)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    await _broadcast_cellar_update(session)
    return {"session": session, "event": ev, "private": False}


async def join_seat(
    session_id: str,
    *,
    actor_id: str,
    sync_chatroom_member: bool = True,
) -> dict[str, Any]:
    """中途入席（群聊按聊天室完整成员变更流程同步）。"""
    _require_enabled()
    actor = str(actor_id or "").strip()
    if actor not in (scenes.OWNER, *V1_RESIDENT_IDS):
        raise CellarStateError("V1 仅支持知、岚或 Lumi 入席", 400)

    async with get_db() as conn:
        await ensure_cellar_tables_if_needed(conn)
        s_row = await _load_active_session_row(conn, session_id)
        space_type = s_row["space_type"]
        space_id = s_row["space_id"]
        need_room_join = False
        if space_type == "chatroom_group" and actor != scenes.OWNER and sync_chatroom_member:
            roster = await scenes.roster(conn, space_id)
            if actor not in roster.ids:
                need_room_join = True
        elif space_type == "private_chat" and actor not in (scenes.OWNER, residents.PRIMARY):
            raise CellarStateError("当前私聊窗口仅支持知与岚；如需三人同饮请在群聊开局", 400)
        elif space_type == "chatroom_direct" and actor != scenes.OWNER:
            roster = await scenes.roster(conn, space_id)
            if actor not in roster.ids:
                raise CellarStateError("当前单聊窗口不能加第三位成员；如需三人同饮请在群聊开局", 400)
        elif space_type == "peer_dm" and actor == scenes.OWNER:
            raise CellarStateError("岚与 Lumi 的双人交流保持其原隐私边界，知不直接加入该会话", 400)

    if need_room_join:
        from routes.chatroom import MemberAdd, add_room_member

        await add_room_member(space_id, MemberAdd(member_id=actor))

    now = time.time()
    async with get_db() as conn:
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            s_row = await _load_active_session_row(conn, session_id)
            is_priv = _is_private_session_row(s_row)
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
            if actor == scenes.OWNER:
                await conn.execute(
                    "UPDATE cellar_sessions SET host_present = 1 WHERE id = ?",
                    (session_id,),
                )
            ev = None if is_priv else await _record_simple_event(
                conn,
                session_id=session_id,
                actor_id=actor,
                event_type="join",
                now=now,
            )
            s_row = await _load_active_session_row(conn, session_id)
            session = await _hydrate_session(conn, s_row, redact_private=True)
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
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            s_row = await _load_active_session_row(conn, session_id)
            is_priv = _is_private_session_row(s_row)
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
            if actor == scenes.OWNER:
                await conn.execute(
                    "UPDATE cellar_sessions SET host_present = 0 WHERE id = ?",
                    (session_id,),
                )
            ev = None if is_priv else await _record_simple_event(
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
                and actor != scenes.OWNER
                and s_row["space_type"] == "chatroom_group"
                and s_row["space_id"]
            ):
                room_to_remove = (s_row["space_id"], actor)
            s_row = await _load_active_session_row(conn, session_id)
            session = await _hydrate_session(conn, s_row, redact_private=True)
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
    """散场：保留居民未消退醉意，公开聊天酒局在原聊天空间写入散场小结，闭门酒局不生成公开小结。"""
    _require_enabled()
    now = time.time()
    async with get_db() as conn:
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            s_row = await _load_active_session_row(conn, session_id)
            is_priv = _is_private_session_row(s_row)
            clean_note = "" if is_priv else str(summary_note or "").strip()[:500]
            await conn.execute(
                """
                UPDATE cellar_sessions
                SET status = 'ended', ended_at = ?, summary_note = COALESCE(NULLIF(?, ''), summary_note)
                WHERE id = ?
                """,
                (now, clean_note, session_id),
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
                note=clean_note[:240],
                is_private=is_priv,
                now=now,
            )
            conn.row_factory = aiosqlite.Row
            row = await (await conn.execute("SELECT * FROM cellar_sessions WHERE id = ?", (session_id,))).fetchone()
            session = await _hydrate_session(conn, dict(row), event_limit=200, redact_private=True)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    if session["privacy_mode"] == "public":
        await _emit_space_session_notice(session, kind="close", content=_build_close_summary_text(session))
        await _broadcast_cellar_update(session)
    return {"session": session, "event": ev}


async def end_session_for_space(space_type: str, space_id: str, *, ended_by: str = "system") -> None:
    """关联双人交流结束时收尾活跃酒局（即便酒窖开关中途关闭也能把悬空酒局置为 ended）。"""
    if not space_type or not space_id:
        return
    try:
        now = time.time()
        async with get_db() as conn:
            conn.row_factory = aiosqlite.Row
            row = await (
                await conn.execute(
                    """
                    SELECT * FROM cellar_sessions
                    WHERE space_type = ? AND space_id = ? AND status = 'active'
                    ORDER BY started_at DESC LIMIT 1
                    """,
                    (space_type, space_id),
                )
            ).fetchone()
            if not row:
                return
            sid = row["id"]
            is_priv = _is_private_session_row(dict(row))
            await conn.execute("BEGIN IMMEDIATE")
            try:
                await conn.execute(
                    "UPDATE cellar_sessions SET status = 'ended', ended_at = ? WHERE id = ?",
                    (now, sid),
                )
                await conn.execute(
                    """
                    UPDATE cellar_cups
                    SET offered_drink_id = '', offered_drink_name = '', offered_by = '', offered_at = 0.0, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (now, sid),
                )
                await _record_simple_event(
                    conn,
                    session_id=sid,
                    actor_id=str(ended_by or "system"),
                    event_type="end",
                    is_private=is_priv,
                    now=now,
                )
                updated = await (await conn.execute("SELECT * FROM cellar_sessions WHERE id = ?", (sid,))).fetchone()
                session = await _hydrate_session(conn, dict(updated), redact_private=True)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        if session["privacy_mode"] == "public":
            await _broadcast_cellar_update(session)
    except Exception:
        pass
    finally:
        if space_type == "peer_dm":
            try:
                from .protocol import clear_private_peer_dm_state
                clear_private_peer_dm_state(space_id)
            except Exception:
                pass


async def overview_payload() -> dict[str, Any]:
    """给酒窖独立页面的一次性纯只读总览数据。"""
    enabled = is_cellar_enabled()
    labels = actor_labels()
    async with get_db() as conn:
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
    amount: float | None = None,
    note: str = "",
) -> dict[str, Any]:
    """主人调整居民虚拟醉意状态的管理操作（绝不记为居民自己喝下醒酒茶）。"""
    _require_enabled()
    clean_note = str(note or "").strip()[:200] or (
        "主人调整虚拟状态为清醒" if amount is None else f"主人调低虚拟醉意（-{float(amount):g}）"
    )
    settled = await sober_up_actor(
        actor_id,
        amount=amount,
        event_type="admin_sober",
        drink_id="",
        drink_name="",
        session_id=session_id,
        note=clean_note,
    )
    session = await get_session(session_id) if session_id else None
    await _broadcast_cellar_update(session, extra={"actor_updated": actor_id})
    return {"session": session, **settled}
