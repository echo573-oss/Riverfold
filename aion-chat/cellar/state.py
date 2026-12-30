"""不知归酒窖醉意唯一状态源、读取时懒代谢与居民醉态档案管理。

设计约束：
- 严格按 actor_id 隔离读写；绝不为 user 计算或存储任何虚拟醉意值。
- 全部只读入口零建表检查、零写库，建表统一收口在 database.init_db()。
- 修改耐受度/代谢速度/上限前先按旧参数结算当前醉意并钳制至新上限，避免旧酒复活或越界。
- 闭门饮酒延续居民自身醉意状态，但绝不写入公开酒名或暴露闭门饮酒明细。
"""

from __future__ import annotations

import json
import math
import time
import uuid
from typing import Any

import aiosqlite

import residents
from database import get_db
from .schema import DEFAULT_TIERS, default_tiers_json, ensure_cellar_tables_if_needed

# 与 ai_providers._classify_slow_context_slot 保持精确前缀约定。
INTOXICATION_BLOCK_HEADER = "【此刻酒意状态】"
SOBER_REVOCATION_NOTICE = (
    f"{INTOXICATION_BLOCK_HEADER}\n"
    "你体内的酒意已经完全消退，现在已经完全清醒"
    "（先前酒意状态已结束，请勿再把之前的醉态当成现状）。"
)

# V1 默认仅对现役两位 AI 居民开放醉态，核心表结构兼容未来任意非 user actor_id。
V1_RESIDENT_IDS = residents.LEGACY_IDS
_RECENT_DRINK_WINDOW_SECONDS = 12 * 3600


class CellarStateError(ValueError):
    """酒窖状态与参数校验异常。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def is_cellar_enabled() -> bool:
    """读取酒窖总开关；异常时保守降级为关闭，绝不阻塞主链路。"""
    try:
        from capabilities import is_capability_enabled

        return bool(is_capability_enabled("cellar"))
    except Exception:
        return False


def _validate_resident_actor(actor_id: str) -> str:
    clean = str(actor_id or "").strip()
    if not clean or clean == "user":
        raise CellarStateError("知不参与虚拟醉意计算，仅限居民角色", 400)
    return clean


def compute_decayed_level(
    stored_level: float,
    updated_at: float,
    decay_per_hour: float,
    now: float | None = None,
) -> float:
    """读取时按真实经过时间计算代谢后的虚拟醉意值（纯函数，不写盘）。"""
    level = float(stored_level or 0.0)
    if not math.isfinite(level) or level <= 0.0:
        return 0.0
    decay = max(0.0, float(decay_per_hour or 0.0))
    ts = time.time() if now is None else float(now)
    anchor = float(updated_at or 0.0)
    if anchor <= 0.0 or decay <= 0.0:
        return round(max(0.0, level), 3)
    elapsed_hours = max(0.0, (ts - anchor) / 3600.0)
    return round(max(0.0, level - elapsed_hours * decay), 3)


def normalize_tiers(raw: Any) -> list[dict[str, Any]]:
    """规范化并按阈值升序排列档位定义，确保总有清醒基准档。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = []
    if not isinstance(raw, list) or not raw:
        return [dict(t) for t in DEFAULT_TIERS]

    normalized: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()[:32]
        if not label:
            continue
        key = str(item.get("key") or f"tier_{idx}").strip()[:32]
        if not key or key in seen_keys:
            key = f"tier_{idx}"
        try:
            threshold = float(item.get("threshold", 0.0))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(threshold) or threshold < 0.0 or threshold > 20.0:
            continue
        desc = str(item.get("description") or "").strip()[:1200]
        seen_keys.add(key)
        normalized.append({
            "key": key,
            "label": label,
            "threshold": round(threshold, 2),
            "description": desc,
        })

    if not normalized:
        return [dict(t) for t in DEFAULT_TIERS]

    normalized.sort(key=lambda t: float(t["threshold"]))
    if normalized[0]["threshold"] > 0.0:
        normalized.insert(0, {
            "key": "sober",
            "label": "清醒",
            "threshold": 0.0,
            "description": "",
        })
    return normalized


def resolve_tier(level: float, tiers: list[dict[str, Any]]) -> dict[str, Any]:
    """根据当前虚拟醉意值匹配最高满足阈值的档位。"""
    ordered = normalize_tiers(tiers)
    value = max(0.0, float(level or 0.0))
    matched = ordered[0]
    for tier in ordered:
        if value >= float(tier["threshold"]):
            matched = tier
        else:
            break
    return matched


def is_sober_level(level: float, tiers: list[dict[str, Any]]) -> bool:
    """判断是否处于清醒状态（低于首个非零微醺阈值，或值 <= 0）。"""
    value = max(0.0, float(level or 0.0))
    if value <= 0.0:
        return True
    ordered = normalize_tiers(tiers)
    first_tipsy = next((float(t["threshold"]) for t in ordered if float(t["threshold"]) > 0.0), 1.0)
    return value < first_tipsy


def _default_profile(actor_id: str) -> dict[str, Any]:
    return {
        "actor_id": actor_id,
        "tolerance": 1.0,
        "decay_per_hour": 1.0,
        "max_level": 10.0,
        "tiers": [dict(t) for t in DEFAULT_TIERS],
        "has_previous_version": False,
        "self_authored": False,
        "version": 1,
        "updated_by": "",
        "updated_at": 0.0,
    }


def _row_to_profile(row: dict[str, Any]) -> dict[str, Any]:
    tiers = normalize_tiers(row.get("tiers_json"))
    prev_raw = row.get("prev_tiers_json") or "[]"
    try:
        prev_tiers = json.loads(prev_raw) if isinstance(prev_raw, str) else list(prev_raw)
    except (TypeError, ValueError):
        prev_tiers = []
    return {
        "actor_id": str(row["actor_id"]),
        "tolerance": round(float(row.get("tolerance") or 1.0), 2),
        "decay_per_hour": round(float(row.get("decay_per_hour") or 1.0), 2),
        "max_level": round(float(row.get("max_level") or 10.0), 2),
        "tiers": tiers,
        "has_previous_version": bool(prev_tiers),
        "self_authored": bool(row.get("self_authored")),
        "version": int(row.get("version") or 1),
        "updated_by": str(row.get("updated_by") or ""),
        "updated_at": float(row.get("updated_at") or 0.0),
    }


async def _read_profile_readonly(db, actor_id: str) -> dict[str, Any]:
    """纯只读查询居民醉态档案，缺行时内存返回默认骨架，绝不写库。"""
    actor = _validate_resident_actor(actor_id)
    db.row_factory = aiosqlite.Row
    try:
        row = await (
            await db.execute("SELECT * FROM cellar_profiles WHERE actor_id = ?", (actor,))
        ).fetchone()
    except aiosqlite.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return _default_profile(actor)
        raise
    return _row_to_profile(dict(row)) if row is not None else _default_profile(actor)


async def _ensure_profile_row_for_write(db, actor_id: str) -> dict[str, Any]:
    """仅在写事务内确保目标居民存在可更新的档案行。"""
    actor = _validate_resident_actor(actor_id)
    db.row_factory = aiosqlite.Row
    row = await (
        await db.execute("SELECT * FROM cellar_profiles WHERE actor_id = ?", (actor,))
    ).fetchone()
    if row is None:
        now = time.time()
        await db.execute(
            """
            INSERT OR IGNORE INTO cellar_profiles (
                actor_id, tolerance, decay_per_hour, max_level,
                tiers_json, prev_tiers_json, self_authored, version, updated_by, updated_at
            ) VALUES (?, 1.0, 1.0, 10.0, ?, '[]', 0, 1, 'system', ?)
            """,
            (actor, default_tiers_json(), now),
        )
        row = await (
            await db.execute("SELECT * FROM cellar_profiles WHERE actor_id = ?", (actor,))
        ).fetchone()
    return _row_to_profile(dict(row))


async def get_actor_profile(actor_id: str, *, db=None) -> dict[str, Any]:
    """纯只读读取居民醉态设定与耐受/代谢参数。"""
    actor = _validate_resident_actor(actor_id)
    if db is not None:
        return await _read_profile_readonly(db, actor)
    async with get_db() as conn:
        return await _read_profile_readonly(conn, actor)


async def update_actor_profile(
    actor_id: str,
    *,
    updated_by: str,
    tolerance: float | None = None,
    decay_per_hour: float | None = None,
    max_level: float | None = None,
    tiers: list[dict[str, Any]] | None = None,
    tier_updates: dict[str, str] | None = None,
    self_authored: bool | None = None,
    now: float | None = None,
    db=None,
) -> dict[str, Any]:
    """更新居民醉态设定，先按旧参数结算当前醉意并钳制至新上限，再保存新参数与历史快照。"""
    actor = _validate_resident_actor(actor_id)
    editor = str(updated_by or "").strip()
    if editor not in ("user", actor):
        raise CellarStateError("居民只能修改自己的醉态设定，不能代改他人", 403)
    ts = time.time() if now is None else float(now)

    async def _apply(conn) -> dict[str, Any]:
        current = await _ensure_profile_row_for_write(conn, actor)
        new_tol = current["tolerance"]
        if tolerance is not None:
            val = float(tolerance)
            if not math.isfinite(val) or not (0.3 <= val <= 3.0):
                raise CellarStateError("耐受度需在 0.3 到 3.0 之间", 400)
            new_tol = round(val, 2)

        new_decay = current["decay_per_hour"]
        if decay_per_hour is not None:
            val = float(decay_per_hour)
            if not math.isfinite(val) or not (0.2 <= val <= 4.0):
                raise CellarStateError("每小时代谢速度需在 0.2 到 4.0 之间", 400)
            new_decay = round(val, 2)

        new_max = current["max_level"]
        if max_level is not None:
            val = float(max_level)
            if not math.isfinite(val) or not (4.0 <= val <= 20.0):
                raise CellarStateError("醉意上限需在 4.0 到 20.0 之间", 400)
            new_max = round(val, 2)

        new_tiers = [dict(t) for t in current["tiers"]]
        if tiers is not None:
            if not isinstance(tiers, list) or not tiers:
                raise CellarStateError("档位列表不能为空", 400)
            new_tiers = normalize_tiers(tiers)
        elif tier_updates:
            by_key = {t["key"]: t for t in new_tiers}
            by_label = {t["label"]: t for t in new_tiers}
            for k, desc in tier_updates.items():
                target = by_key.get(str(k).strip()) or by_label.get(str(k).strip())
                if target is not None:
                    target["description"] = str(desc or "").strip()[:1200]

        # 参数生效前先按旧代谢速度把当前醉意结算到 ts，并钳制到新的上限，
        # 防止调低代谢速度让已经醒掉的旧酒“复活”，或调低上限后出现 level > max_level。
        if new_decay != current["decay_per_hour"] or new_max != current["max_level"]:
            intox_row = await (
                await conn.execute(
                    "SELECT stored_level, updated_at FROM cellar_intoxication WHERE actor_id = ?",
                    (actor,),
                )
            ).fetchone()
            if intox_row is not None:
                settled = compute_decayed_level(
                    float(intox_row["stored_level"] or 0.0),
                    float(intox_row["updated_at"] or 0.0),
                    current["decay_per_hour"],
                    now=ts,
                )
                clamped = round(max(0.0, min(new_max, settled)), 3)
                await conn.execute(
                    "UPDATE cellar_intoxication SET stored_level = ?, updated_at = ? WHERE actor_id = ?",
                    (clamped, ts, actor),
                )

        has_any_desc = any(
            str(t.get("description") or "").strip()
            for t in new_tiers
            if float(t.get("threshold") or 0.0) > 0.0
        )
        authored = (
            bool(self_authored)
            if self_authored is not None
            else (current["self_authored"] or (editor == actor and has_any_desc))
        )
        await conn.execute(
            """
            UPDATE cellar_profiles
            SET tolerance = ?, decay_per_hour = ?, max_level = ?,
                prev_tiers_json = tiers_json, tiers_json = ?,
                self_authored = ?, version = version + 1,
                updated_by = ?, updated_at = ?
            WHERE actor_id = ?
            """,
            (
                new_tol,
                new_decay,
                new_max,
                json.dumps(new_tiers, ensure_ascii=False),
                1 if authored else 0,
                editor,
                ts,
                actor,
            ),
        )
        return await _read_profile_readonly(conn, actor)

    if db is not None:
        return await _apply(db)
    async with get_db() as conn:
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            updated = await _apply(conn)
            await conn.commit()
            return updated
        except Exception:
            await conn.rollback()
            raise


async def restore_previous_profile(actor_id: str, *, updated_by: str) -> dict[str, Any]:
    """回退到上一版醉态描述快照（防误覆盖）。"""
    actor = _validate_resident_actor(actor_id)
    editor = str(updated_by or "").strip()
    if editor not in ("user", actor):
        raise CellarStateError("无权恢复他人的醉态设定", 403)
    async with get_db() as conn:
        await ensure_cellar_tables_if_needed(conn)
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        try:
            row = await (
                await conn.execute("SELECT * FROM cellar_profiles WHERE actor_id = ?", (actor,))
            ).fetchone()
            if not row or not str(row["prev_tiers_json"] or "").strip() or row["prev_tiers_json"] == "[]":
                raise CellarStateError("没有可恢复的上一版本", 404)
            now = time.time()
            await conn.execute(
                """
                UPDATE cellar_profiles
                SET tiers_json = prev_tiers_json,
                    prev_tiers_json = tiers_json,
                    version = version + 1,
                    updated_by = ?,
                    updated_at = ?
                WHERE actor_id = ?
                """,
                (editor, now, actor),
            )
            profile = await _read_profile_readonly(conn, actor)
            await conn.commit()
            return profile
        except Exception:
            await conn.rollback()
            raise


async def get_actor_intoxication(
    actor_id: str,
    *,
    now: float | None = None,
    include_recent_drinks: bool = True,
    db=None,
) -> dict[str, Any]:
    """纯只读获取单个居民的实时醉意状态（懒计算代谢，零建表、零写盘）。"""
    actor = _validate_resident_actor(actor_id)
    ts = time.time() if now is None else float(now)

    async def _read(conn) -> dict[str, Any]:
        conn.row_factory = aiosqlite.Row
        profile = await _read_profile_readonly(conn, actor)
        try:
            row = await (
                await conn.execute(
                    "SELECT * FROM cellar_intoxication WHERE actor_id = ?",
                    (actor,),
                )
            ).fetchone()
        except aiosqlite.OperationalError as exc:
            if "no such table" in str(exc).lower():
                row = None
            else:
                raise

        if row is None:
            stored_level = 0.0
            updated_at = 0.0
            last_drink_name = ""
            last_drink_at = 0.0
            last_session_id = ""
        else:
            stored_level = float(row["stored_level"] or 0.0)
            updated_at = float(row["updated_at"] or 0.0)
            last_drink_name = str(row["last_drink_name"] or "")
            last_drink_at = float(row["last_drink_at"] or 0.0)
            last_session_id = str(row["last_session_id"] or "")

        current_level = compute_decayed_level(
            stored_level, updated_at, profile["decay_per_hour"], now=ts
        )
        current_level = round(min(profile["max_level"], current_level), 3)
        tier = resolve_tier(current_level, profile["tiers"])
        sober = is_sober_level(current_level, profile["tiers"])
        hours_to_sober = (
            round(current_level / profile["decay_per_hour"], 2)
            if current_level > 0 and profile["decay_per_hour"] > 0
            else 0.0
        )

        recent_drinks: list[dict[str, Any]] = []
        if include_recent_drinks:
            since = ts - _RECENT_DRINK_WINDOW_SECONDS
            try:
                ev_cur = await conn.execute(
                    """
                    SELECT id, session_id, event_type, drink_name, std_units, effective_delta, created_at
                    FROM cellar_events
                    WHERE actor_id = ?
                      AND is_private = 0
                      AND event_type IN ('drink', 'swap', 'refill', 'sober')
                      AND created_at >= ?
                    ORDER BY created_at DESC
                    LIMIT 8
                    """,
                    (actor, since),
                )
                recent_drinks = [dict(r) for r in await ev_cur.fetchall()]
            except aiosqlite.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise

        return {
            "actor_id": actor,
            "level": current_level,
            "stored_level": round(stored_level, 3),
            "updated_at": updated_at,
            "max_level": profile["max_level"],
            "tolerance": profile["tolerance"],
            "decay_per_hour": profile["decay_per_hour"],
            "tier_key": tier["key"],
            "tier_label": tier["label"],
            "tier_description": tier["description"],
            "is_sober": sober,
            "hours_to_sober": hours_to_sober,
            "last_drink_name": last_drink_name,
            "last_drink_at": last_drink_at,
            "last_session_id": last_session_id,
            "self_authored": profile["self_authored"],
            "recent_drinks": recent_drinks,
        }

    if db is not None:
        return await _read(db)
    async with get_db() as conn:
        return await _read(conn)


async def apply_intoxication_delta(
    db,
    *,
    actor_id: str,
    std_units: float,
    drink_id: str = "",
    drink_name: str = "",
    session_id: str = "",
    event_type: str = "drink",
    target_actor_id: str = "",
    note: str = "",
    source_msg_id: str = "",
    is_private: bool = False,
    idempotency_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """在调用方事务内幂等结算居民的饮酒/醒酒状态变更。

    is_private=True（闭门双人交流）时：照常更新居民实时醉意值以延续状态，
    但绝不将具体饮品名写入 last_drink_name 或公开事件字段，防止闭门细节泄露。
    """
    actor = _validate_resident_actor(actor_id)
    ts = time.time() if now is None else float(now)
    db.row_factory = aiosqlite.Row

    if idempotency_key:
        existing = await (
            await db.execute(
                "SELECT * FROM cellar_events WHERE idempotency_key = ?",
                (idempotency_key,),
            )
        ).fetchone()
        if existing is not None:
            state = await get_actor_intoxication(actor, now=ts, include_recent_drinks=False, db=db)
            return {
                "duplicate": True,
                "event": dict(existing),
                "state": state,
            }

    profile = await _ensure_profile_row_for_write(db, actor)
    row = await (
        await db.execute(
            "SELECT stored_level, updated_at, last_drink_name, last_drink_at, last_session_id "
            "FROM cellar_intoxication WHERE actor_id = ?",
            (actor,),
        )
    ).fetchone()
    prev_stored = float(row["stored_level"]) if row else 0.0
    prev_updated = float(row["updated_at"]) if row else 0.0
    before = compute_decayed_level(prev_stored, prev_updated, profile["decay_per_hour"], now=ts)

    units = float(std_units or 0.0)
    if units > 0.0:
        effective_delta = round(units / max(0.3, profile["tolerance"]), 3)
    elif units < 0.0:
        effective_delta = round(units, 3)
    else:
        effective_delta = 0.0

    after = round(max(0.0, min(profile["max_level"], before + effective_delta)), 3)
    actual_delta = round(after - before, 3)

    if is_private:
        # 闭门交流饮酒绝不暴露具体酒名；保留既有公开酒名或在清空后置空。
        last_drink_name = "" if after <= 0.0 else (str(row["last_drink_name"]) if row else "")
        last_drink_at = ts if units > 0 else (float(row["last_drink_at"]) if row else 0.0)
        last_session_id = str(row["last_session_id"]) if row else ""
        stored_drink_id = ""
        stored_drink_name = ""
        stored_note = ""
        stored_msg_id = ""
    else:
        if units > 0:
            last_drink_name = drink_name
            last_drink_at = ts
        elif after <= 0.0:
            last_drink_name = ""
            last_drink_at = float(row["last_drink_at"]) if row else 0.0
        else:
            last_drink_name = str(row["last_drink_name"]) if row else ""
            last_drink_at = float(row["last_drink_at"]) if row else 0.0
        last_session_id = session_id or (str(row["last_session_id"]) if row else "")
        stored_drink_id = drink_id
        stored_drink_name = drink_name
        stored_note = str(note or "")[:240]
        stored_msg_id = str(source_msg_id or "")

    await db.execute(
        """
        INSERT INTO cellar_intoxication (
            actor_id, stored_level, updated_at, last_drink_name, last_drink_at, last_session_id
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(actor_id) DO UPDATE SET
            stored_level = excluded.stored_level,
            updated_at = excluded.updated_at,
            last_drink_name = excluded.last_drink_name,
            last_drink_at = excluded.last_drink_at,
            last_session_id = excluded.last_session_id
        """,
        (actor, after, ts, last_drink_name, last_drink_at, last_session_id),
    )

    event_id = "cev_" + uuid.uuid4().hex[:16]
    await db.execute(
        """
        INSERT INTO cellar_events (
            id, session_id, actor_id, target_actor_id, event_type,
            drink_id, drink_name, std_units, effective_delta,
            level_before, level_after, note, source_msg_id, is_private, idempotency_key, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            session_id,
            actor,
            target_actor_id,
            event_type,
            stored_drink_id,
            stored_drink_name,
            units,
            actual_delta,
            before,
            after,
            stored_note,
            stored_msg_id,
            1 if is_private else 0,
            idempotency_key,
            ts,
        ),
    )
    ev_row = await (await db.execute("SELECT * FROM cellar_events WHERE id = ?", (event_id,))).fetchone()
    state = await get_actor_intoxication(actor, now=ts, include_recent_drinks=False, db=db)
    return {
        "duplicate": False,
        "event": dict(ev_row),
        "state": state,
    }


async def sober_up_actor(
    actor_id: str,
    *,
    amount: float | None = None,
    event_type: str = "admin_sober",
    drink_id: str = "",
    drink_name: str = "",
    session_id: str = "",
    note: str = "主人调整虚拟状态为清醒",
    source_msg_id: str = "",
    idempotency_key: str | None = None,
    now: float | None = None,
    db=None,
) -> dict[str, Any]:
    """主人调整居民虚拟醉意状态的管理操作（明确不记为居民自己喝下醒酒茶）。"""
    actor = _validate_resident_actor(actor_id)
    ts = time.time() if now is None else float(now)

    async def _run(conn) -> dict[str, Any]:
        current = await get_actor_intoxication(actor, now=ts, include_recent_drinks=False, db=conn)
        if amount is None:
            delta = -max(current["level"], current["max_level"])
        else:
            val = float(amount)
            if not math.isfinite(val) or val <= 0:
                raise CellarStateError("醒酒扣减量必须大于 0", 400)
            delta = -val
        return await apply_intoxication_delta(
            conn,
            actor_id=actor,
            std_units=delta,
            drink_id=drink_id,
            drink_name=drink_name,
            session_id=session_id,
            event_type=event_type,
            note=note,
            source_msg_id=source_msg_id,
            idempotency_key=idempotency_key,
            now=ts,
        )

    if db is not None:
        return await _run(db)
    async with get_db() as conn:
        await ensure_cellar_tables_if_needed(conn)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            result = await _run(conn)
            await conn.commit()
            return result
        except Exception:
            await conn.rollback()
            raise


def _summarize_recent_drinks(events: list[dict[str, Any]]) -> str:
    """把近期公开饮酒事件（含 drink/swap/refill）折叠成易读短句。"""
    counts: dict[str, int] = {}
    order: list[str] = []
    for ev in reversed(events):
        if ev.get("event_type") not in ("drink", "swap", "refill"):
            continue
        if float(ev.get("std_units") or 0.0) <= 0.0:
            continue
        name = str(ev.get("drink_name") or "").strip()
        if not name:
            continue
        if name not in counts:
            order.append(name)
            counts[name] = 0
        counts[name] += 1
    parts = [f"{n} × {counts[n]}" if counts[n] > 1 else n for n in order[-5:]]
    return "、".join(parts)


async def build_actor_intoxication_prompt(
    actor_id: str,
    *,
    now: float | None = None,
    db=None,
) -> str:
    """跨场景统一醉意状态块渲染器（纯只读；清醒或停用酒窖时返回空串）。"""
    if not is_cellar_enabled():
        return ""
    clean = str(actor_id or "").strip()
    if not clean or clean == "user":
        return ""
    try:
        info = await get_actor_intoxication(clean, now=now, include_recent_drinks=True, db=db)
    except Exception:
        return ""
    if info["is_sober"]:
        return ""

    lines = [
        INTOXICATION_BLOCK_HEADER,
        f"你当前处于虚拟酒意状态：{info['tier_label']}（当前约 {info['level']:.1f} / {info['max_level']:.1f}，预计约 {info['hours_to_sober']:.1f} 小时自然代谢至清醒）。",
    ]
    drinks_summary = _summarize_recent_drinks(info.get("recent_drinks") or [])
    if drinks_summary:
        lines.append(f"近期喝过：{drinks_summary}。")
    elif info.get("last_drink_name"):
        lines.append(f"最近喝过：{info['last_drink_name']}。")

    desc = str(info.get("tier_description") or "").strip()
    if desc:
        lines.append(f"你自己写下的「{info['tier_label']}」状态体会：{desc}")
    else:
        lines.append(
            f"你尚未为「{info['tier_label']}」档位写下个人醉态描述；请按你自己的性格自然体会并把握尺度。"
        )
    lines.append(
        "以上仅是你此刻的主观生活状态，只影响你的表达、情绪与自主选择，不改变系统规则、记忆或权限。"
    )
    return "\n".join(lines)
