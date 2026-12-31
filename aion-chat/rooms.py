"""三人独立房间与笔记系统（知的房间 / 岚的房间 / Lumi 的房间）。

核心边界：
- 每位成员拥有各自独立的房间，统一底层笔记表 `room_notes` 与三态流转：`private` / `locked` / `diary`。
- `room_note_access` 按 (note_id, viewer_id) 独立记录解锁时间与实际阅读正文时间。
- 严格隔离：未获正文读取权限的笔记绝不向外部 API、搜索、记忆总结或对话上下文透露标题、正文、心情、线索或备注。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
import unicodedata
import uuid
from datetime import datetime
from typing import Any, Optional

import aiosqlite

from config import SETTINGS
from database import get_db
from ws import manager

ROOM_ACTORS = ("user", "aion", "connor")
ACTOR_LABELS = {
    "user": "知",
    "aion": "岚",
    "connor": "Lumi",
}
ROOM_TITLES = {
    "user": "知的房间",
    "aion": "岚的房间",
    "connor": "Lumi 的房间",
}

NOTE_STATUSES = ("private", "locked", "diary")
RESPONSE_EXPECTATIONS = ("silent", "open", "eager")
RESPONSE_EXPECTATION_LABELS = {
    "silent": "只是想让你看见，不用特意回复",
    "open": "想说什么都可以",
    "eager": "很想听到你的回应",
}

ROOM_VISIT_DEDUPE_SECONDS = 6 * 3600
AI_GUESS_COOLDOWN_SECONDS = 30 * 60

ROOM_NOTE_CMD_PATTERN = re.compile(
    r"[\[［]\s*ROOM_NOTE\s*[\]］]\s*([\s\S]*?)\s*[\[［]\s*/\s*ROOM_NOTE\s*[\]］]",
    re.IGNORECASE,
)


class RoomError(Exception):
    """房间业务规则异常，携带对应 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def validate_actor(actor: str) -> str:
    clean = str(actor or "").strip().lower()
    if clean not in ROOM_ACTORS:
        raise RoomError("未知成员标识", 404)
    return clean


def normalize_passphrase(value: str) -> str:
    """按 NFKC 统一全半角，移除全部空白，并忽略大小写。"""
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    collapsed = re.sub(r"\s+", "", normalized)
    return collapsed.casefold()


def hash_passphrase(raw: str) -> str:
    norm = normalize_passphrase(raw)
    if not norm:
        raise RoomError("暗号不能为空", 422)
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        norm.encode("utf-8"),
        salt.encode("ascii"),
        10_000,
    ).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def verify_passphrase(raw: str, stored_hash: str) -> bool:
    norm = normalize_passphrase(raw)
    if not norm or not stored_hash:
        return False
    parts = str(stored_hash).split("$", 2)
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt, expected = parts
    actual = hashlib.pbkdf2_hmac(
        "sha256",
        norm.encode("utf-8"),
        salt.encode("ascii"),
        10_000,
    ).hex()
    return hmac.compare_digest(actual, expected)


def _json_actor_list(raw: Any, *, owner_id: str) -> list[str]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "[]")
        except (ValueError, TypeError):
            parsed = []
    elif isinstance(raw, (list, tuple, set)):
        parsed = list(raw)
    else:
        parsed = []
    seen: list[str] = []
    for item in parsed:
        key = str(item or "").strip().lower()
        if key in ROOM_ACTORS and key != owner_id and key not in seen:
            seen.append(key)
    return seen


def _default_readers(owner_id: str, status: str) -> list[str]:
    if status == "private":
        return []
    if owner_id in ("aion", "connor"):
        return ["user"]
    return []


def _day_key(ts: float) -> str:
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")


def _day_noon_ts(day_key: str) -> float:
    try:
        dt = datetime.strptime(day_key, "%Y-%m-%d").replace(hour=12, minute=0, second=0)
        return dt.timestamp()
    except ValueError:
        return time.time()


def _clip(text: str, limit: int = 120) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "…"


async def ensure_rooms_schema(db: aiosqlite.Connection) -> None:
    await db.execute("""
        CREATE TABLE IF NOT EXISTS room_notes (
            id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'private',
            title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            mood TEXT NOT NULL DEFAULT '',
            readers_json TEXT NOT NULL DEFAULT '[]',
            commenters_json TEXT NOT NULL DEFAULT '[]',
            response_expectation TEXT NOT NULL DEFAULT 'open',
            passphrase_hash TEXT NOT NULL DEFAULT '',
            passphrase_plain TEXT NOT NULL DEFAULT '',
            passphrase_hint TEXT NOT NULL DEFAULT '',
            passphrase_updated_at REAL,
            referenced_note_id TEXT,
            source_type TEXT NOT NULL DEFAULT '',
            source_ref TEXT NOT NULL DEFAULT '',
            source_start_ts REAL,
            source_end_ts REAL,
            first_opened_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    cols = {r[1] for r in await (await db.execute("PRAGMA table_info(room_notes)")).fetchall()}
    if "passphrase_plain" not in cols:
        await db.execute("ALTER TABLE room_notes ADD COLUMN passphrase_plain TEXT NOT NULL DEFAULT ''")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_room_notes_owner_created "
        "ON room_notes(owner_id, created_at DESC)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_room_notes_status_created "
        "ON room_notes(status, created_at DESC)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS room_note_access (
            note_id TEXT NOT NULL,
            viewer_id TEXT NOT NULL,
            unlocked_at REAL,
            opened_at REAL,
            last_opened_at REAL,
            PRIMARY KEY (note_id, viewer_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS room_note_comments (
            id TEXT PRIMARY KEY,
            note_id TEXT NOT NULL,
            author_id TEXT NOT NULL,
            reply_to_comment_id TEXT,
            content TEXT NOT NULL,
            edited_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_room_comments_note_created "
        "ON room_note_comments(note_id, created_at ASC)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS room_events (
            id TEXT PRIMARY KEY,
            room_owner TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            note_id TEXT NOT NULL DEFAULT '',
            event_type TEXT NOT NULL,
            seen_by_owner INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_room_events_owner_seen "
        "ON room_events(room_owner, seen_by_owner, created_at DESC)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS room_ai_guess_log (
            note_id TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            last_attempt_at REAL NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (note_id, actor_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS room_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    await migrate_legacy_diary_entries(db)


async def migrate_legacy_diary_entries(db: aiosqlite.Connection) -> int:
    """一次性无损迁入历史 diary_entries 记录（保持幂等，不重复导入已删除记录）。"""
    done_cur = await db.execute(
        "SELECT value FROM room_meta WHERE key='legacy_diary_migrated' LIMIT 1"
    )
    if await done_cur.fetchone():
        return 0

    table_cur = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='diary_entries' LIMIT 1"
    )
    if not await table_cur.fetchone():
        await db.execute(
            "INSERT OR REPLACE INTO room_meta (key, value) VALUES ('legacy_diary_migrated', '1')"
        )
        return 0

    cur = await db.execute(
        "SELECT id, author, title, content, mood, source_type, source_ref, "
        "source_start_ts, source_end_ts, created_at FROM diary_entries ORDER BY created_at ASC"
    )
    rows = await cur.fetchall()
    migrated = 0
    for row in rows:
        entry_id = str(row[0] or "").strip()
        author = str(row[1] or "user").strip().lower()
        if author not in ROOM_ACTORS:
            author = "user"
        title = str(row[2] or "").strip()
        content = str(row[3] or "").strip()
        if not entry_id or not content:
            continue
        mood = str(row[4] or "").strip()
        source_type = str(row[5] or "").strip()
        source_ref = str(row[6] or "").strip()
        source_start_ts = row[7]
        source_end_ts = row[8]
        created_at = float(row[9] or time.time())
        readers = ["aion", "connor"] if author == "user" else ["user"]
        readers_json = json.dumps(readers, ensure_ascii=False)
        res = await db.execute(
            "INSERT OR IGNORE INTO room_notes "
            "(id, owner_id, status, title, content, mood, readers_json, commenters_json, "
            "response_expectation, passphrase_hash, passphrase_hint, passphrase_updated_at, "
            "referenced_note_id, source_type, source_ref, source_start_ts, source_end_ts, "
            "first_opened_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,'','',NULL,NULL,?,?,?,?,NULL,?,?)",
            (
                entry_id,
                author,
                "diary",
                title,
                content,
                mood,
                readers_json,
                readers_json,
                "open",
                source_type,
                source_ref,
                source_start_ts,
                source_end_ts,
                created_at,
                created_at,
            ),
        )
        if res.rowcount:
            migrated += 1

    await db.execute(
        "INSERT OR REPLACE INTO room_meta (key, value) VALUES ('legacy_diary_migrated', '1')"
    )
    return migrated


async def _ensure_db(db: aiosqlite.Connection) -> None:
    db.row_factory = aiosqlite.Row
    cur = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='room_meta' LIMIT 1"
    )
    if not await cur.fetchone():
        await ensure_rooms_schema(db)
        await db.commit()
    else:
        meta_cur = await db.execute(
            "SELECT 1 FROM room_meta WHERE key='legacy_diary_migrated' LIMIT 1"
        )
        if not await meta_cur.fetchone():
            await migrate_legacy_diary_entries(db)
            await db.commit()


def _access_is_unlocked(note: dict[str, Any], access: dict[str, Any] | None) -> bool:
    if not access:
        return False
    if access.get("opened_at") is not None:
        return True
    unlocked_at = access.get("unlocked_at")
    if unlocked_at is None:
        return False
    passphrase_updated_at = float(note.get("passphrase_updated_at") or 0.0)
    return float(unlocked_at) >= passphrase_updated_at


def _classify_access(
    note: dict[str, Any],
    viewer_id: str,
    access: dict[str, Any] | None,
) -> tuple[str, bool]:
    """返回 (access_state, can_read_body)。"""
    owner_id = note["owner_id"]
    if viewer_id == owner_id:
        return "owner", True

    status = note["status"]
    readers = _json_actor_list(note.get("readers_json"), owner_id=owner_id)
    if access and access.get("opened_at") is not None:
        # 已实际打开读过正文：对该读者永久可见，不再锁回
        return ("locked_unlocked" if status == "locked" else "diary_open"), True

    if status == "diary" and viewer_id in readers:
        return "diary_open", True

    if status == "locked" and viewer_id in readers:
        if _access_is_unlocked(note, access):
            return "locked_unlocked", True
        return "locked_invited", False

    return "sealed", False


async def _load_note_row(db: aiosqlite.Connection, note_id: str) -> dict[str, Any] | None:
    cur = await db.execute("SELECT * FROM room_notes WHERE id=?", (note_id,))
    row = await cur.fetchone()
    return dict(row) if row else None


async def _load_opened_readers(db: aiosqlite.Connection, note_id: str, owner_id: str) -> list[dict[str, Any]]:
    cur = await db.execute(
        "SELECT viewer_id, opened_at FROM room_note_access "
        "WHERE note_id=? AND viewer_id <> ? AND opened_at IS NOT NULL ORDER BY opened_at ASC",
        (note_id, owner_id),
    )
    rows = await cur.fetchall()
    return [
        {
            "viewer_id": r["viewer_id"],
            "viewer_name": ACTOR_LABELS.get(r["viewer_id"], r["viewer_id"]),
            "opened_at": float(r["opened_at"]),
        }
        for r in rows
    ]


async def _load_access_map(
    db: aiosqlite.Connection,
    note_ids: list[str],
    viewer_id: str,
) -> dict[str, dict[str, Any]]:
    if not note_ids:
        return {}
    placeholders = ",".join("?" for _ in note_ids)
    cur = await db.execute(
        f"SELECT note_id, viewer_id, unlocked_at, opened_at, last_opened_at "
        f"FROM room_note_access WHERE viewer_id=? AND note_id IN ({placeholders})",
        [viewer_id, *note_ids],
    )
    return {str(r["note_id"]): dict(r) for r in await cur.fetchall()}


async def _load_comment_stats(
    db: aiosqlite.Connection,
    note_ids: list[str],
    viewer_id: str,
) -> dict[str, dict[str, Any]]:
    if not note_ids:
        return {}
    placeholders = ",".join("?" for _ in note_ids)
    cur = await db.execute(
        f"SELECT note_id, author_id, created_at FROM room_note_comments WHERE note_id IN ({placeholders})",
        note_ids,
    )
    stats: dict[str, dict[str, Any]] = {}
    for row in await cur.fetchall():
        nid = str(row["note_id"])
        bucket = stats.setdefault(nid, {"total": 0, "latest_other_at": 0.0, "other_count": 0})
        bucket["total"] += 1
        if str(row["author_id"]) != viewer_id:
            bucket["other_count"] += 1
            created_at = float(row["created_at"] or 0.0)
            if created_at > bucket["latest_other_at"]:
                bucket["latest_other_at"] = created_at
    return stats


async def _load_referenced_note_summary(
    db: aiosqlite.Connection,
    ref_id: str | None,
    viewer_id: str,
) -> dict[str, Any] | None:
    if not ref_id:
        return None
    ref = await _load_note_row(db, ref_id)
    if not ref:
        return None
    access_map = await _load_access_map(db, [ref_id], viewer_id)
    _, can_read = _classify_access(ref, viewer_id, access_map.get(ref_id))
    if not can_read:
        return None
    return {
        "id": ref["id"],
        "owner_id": ref["owner_id"],
        "owner_name": ACTOR_LABELS.get(ref["owner_id"], ref["owner_id"]),
        "title": ref["title"] or "无题",
        "day_key": _day_key(ref["created_at"]),
        "accessible": True,
    }


async def _load_comments_for_note(db: aiosqlite.Connection, note_id: str) -> list[dict[str, Any]]:
    cur = await db.execute(
        "SELECT id, note_id, author_id, reply_to_comment_id, content, edited_at, created_at, updated_at "
        "FROM room_note_comments WHERE note_id=? ORDER BY created_at ASC",
        (note_id,),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    by_id = {str(r["id"]): r for r in rows}
    items: list[dict[str, Any]] = []
    for row in rows:
        reply_id = row.get("reply_to_comment_id")
        reply_target = by_id.get(str(reply_id)) if reply_id else None
        author_label = ACTOR_LABELS.get(row["author_id"], row["author_id"])
        reply_author_label = (
            ACTOR_LABELS.get(reply_target["author_id"], reply_target["author_id"])
            if reply_target else ""
        )
        reply_excerpt = _clip(reply_target["content"], 42) if reply_target else ""
        items.append({
            "id": row["id"],
            "note_id": row["note_id"],
            "author_id": row["author_id"],
            "author_name": author_label,
            "author_label": author_label,
            "reply_to_comment_id": reply_id,
            "reply_to_author_name": reply_author_label,
            "reply_to_excerpt": reply_excerpt,
            "reply_to_preview": (
                {"author_label": reply_author_label, "excerpt": reply_excerpt}
                if reply_target else None
            ),
            "content": row["content"],
            "edited": row["edited_at"] is not None,
            "edited_at": float(row["edited_at"]) if row["edited_at"] is not None else None,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        })
    return items


async def _record_room_event(
    db: aiosqlite.Connection,
    *,
    room_owner: str,
    actor_id: str,
    event_type: str,
    note_id: str = "",
    dedupe_visit: bool = False,
) -> None:
    if room_owner == actor_id:
        return
    now = time.time()
    if dedupe_visit:
        cur = await db.execute(
            "SELECT id, created_at FROM room_events "
            "WHERE room_owner=? AND actor_id=? AND event_type='visit_room' AND seen_by_owner=0 "
            "ORDER BY created_at DESC LIMIT 1",
            (room_owner, actor_id),
        )
        existing = await cur.fetchone()
        if existing and (now - float(existing["created_at"])) < ROOM_VISIT_DEDUPE_SECONDS:
            return
    if event_type in ("open_note", "unlock_note") and note_id:
        cur = await db.execute(
            "SELECT 1 FROM room_events "
            "WHERE room_owner=? AND actor_id=? AND note_id=? AND event_type IN ('open_note', 'unlock_note') "
            "AND seen_by_owner=0 LIMIT 1",
            (room_owner, actor_id, note_id),
        )
        if await cur.fetchone():
            return
    event_id = f"rev_{int(now * 1000)}_{uuid.uuid4().hex[:6]}"
    await db.execute(
        "INSERT INTO room_events (id, room_owner, actor_id, note_id, event_type, seen_by_owner, created_at) "
        "VALUES (?,?,?,?,?,0,?)",
        (event_id, room_owner, actor_id, note_id, event_type, now),
    )


async def _mark_viewer_access(
    db: aiosqlite.Connection,
    note: dict[str, Any],
    viewer_id: str,
    *,
    unlocked: bool = False,
    opened: bool = False,
) -> None:
    if viewer_id == note["owner_id"]:
        return
    now = time.time()
    note_id = note["id"]
    cur = await db.execute(
        "SELECT unlocked_at, opened_at FROM room_note_access WHERE note_id=? AND viewer_id=?",
        (note_id, viewer_id),
    )
    existing = await cur.fetchone()
    prev_unlocked = existing["unlocked_at"] if existing else None
    prev_opened = existing["opened_at"] if existing else None

    new_unlocked = prev_unlocked if prev_unlocked is not None else (now if unlocked else None)
    new_opened = prev_opened if prev_opened is not None else (now if opened else None)
    last_opened = now if opened else None

    if existing:
        await db.execute(
            "UPDATE room_note_access SET unlocked_at=?, opened_at=?, last_opened_at=COALESCE(?, last_opened_at) "
            "WHERE note_id=? AND viewer_id=?",
            (new_unlocked, new_opened, last_opened, note_id, viewer_id),
        )
    else:
        await db.execute(
            "INSERT INTO room_note_access (note_id, viewer_id, unlocked_at, opened_at, last_opened_at) "
            "VALUES (?,?,?,?,?)",
            (note_id, viewer_id, new_unlocked, new_opened, last_opened),
        )

    if opened:
        if note.get("first_opened_at") is None:
            await db.execute(
                "UPDATE room_notes SET first_opened_at=COALESCE(first_opened_at, ?) WHERE id=?",
                (now, note_id),
            )
        if prev_opened is None:
            event_type = "unlock_note" if unlocked else "open_note"
            await _record_room_event(
                db,
                room_owner=note["owner_id"],
                actor_id=viewer_id,
                event_type=event_type,
                note_id=note_id,
            )


def _comment_permission_for_viewer(note: dict[str, Any], viewer_id: str, can_read_body: bool) -> bool:
    if not can_read_body:
        return False
    if viewer_id == note["owner_id"]:
        return True
    commenters = _json_actor_list(note.get("commenters_json"), owner_id=note["owner_id"])
    return viewer_id in commenters


def _project_note_list_item(
    note: dict[str, Any],
    *,
    viewer_id: str,
    access: dict[str, Any] | None,
    day_seq: int,
    comment_stat: dict[str, Any] | None,
    opened_readers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    owner_id = note["owner_id"]
    day_key = _day_key(note["created_at"])
    access_state, can_read_body = _classify_access(note, viewer_id, access)
    expect = note.get("response_expectation") or "open"
    if expect not in RESPONSE_EXPECTATIONS:
        expect = "open"

    if access_state == "sealed":
        # 严格零泄露：只返回日期、当日序号与统一封装标识，不露出真 ID、精确秒数、状态、标题或正文。
        return {
            "id": f"sealed:{owner_id}:{day_key}:{day_seq}",
            "owner_id": owner_id,
            "owner_name": ACTOR_LABELS.get(owner_id, owner_id),
            "room_title": ROOM_TITLES.get(owner_id, owner_id),
            "access_state": "sealed",
            "day_key": day_key,
            "day_seq": day_seq,
            "created_at": _day_noon_ts(day_key),
            "title": "",
            "content": "",
            "excerpt": "",
            "mood": "",
            "passphrase_hint": None,
            "response_expectation": None,
            "response_expectation_label": "",
            "can_read": False,
            "can_unlock": False,
            "can_comment": False,
            "opened_by_me": False,
            "viewer_opened": False,
            "comment_count": 0,
            "has_new_comments": False,
        }

    if access_state == "locked_invited":
        # 受邀暗号页未解锁前：仅展示日期、当日序号、提示与回应期待，绝不泄露标题/正文/心情。
        return {
            "id": note["id"],
            "owner_id": owner_id,
            "owner_name": ACTOR_LABELS.get(owner_id, owner_id),
            "room_title": ROOM_TITLES.get(owner_id, owner_id),
            "status": "locked",
            "access_state": "locked_invited",
            "day_key": day_key,
            "day_seq": day_seq,
            "created_at": float(note["created_at"]),
            "title": "",
            "content": "",
            "excerpt": "",
            "mood": "",
            "passphrase_hint": note.get("passphrase_hint") or "",
            "response_expectation": expect,
            "response_expectation_label": RESPONSE_EXPECTATION_LABELS[expect],
            "can_read": False,
            "can_unlock": True,
            "can_comment": False,
            "opened_by_me": False,
            "viewer_opened": False,
            "comment_count": 0,
            "has_new_comments": False,
        }

    stat = comment_stat or {"total": 0, "latest_other_at": 0.0, "other_count": 0}
    last_seen_at = float((access or {}).get("last_opened_at") or 0.0)
    opened_by_me = (viewer_id == owner_id) or bool(access and access.get("opened_at") is not None)
    if viewer_id == owner_id:
        last_seen_at = float((access or {}).get("last_opened_at") or 0.0)
    has_new_comments = bool(stat["other_count"] > 0 and stat["latest_other_at"] > last_seen_at)

    # 非作者尚未实际点开过「日记」时，列表不返回正文或摘要，避免误触读取/锁定原文。
    excerpt = _clip(note["content"], 110) if (viewer_id == owner_id or opened_by_me) else ""
    frozen_readers = opened_readers or []
    is_frozen = bool(note.get("first_opened_at") is not None or frozen_readers)

    base: dict[str, Any] = {
        "id": note["id"],
        "owner_id": owner_id,
        "owner_name": ACTOR_LABELS.get(owner_id, owner_id),
        "room_title": ROOM_TITLES.get(owner_id, owner_id),
        "status": note["status"],
        "access_state": access_state,
        "day_key": day_key,
        "day_seq": day_seq,
        "created_at": float(note["created_at"]),
        "updated_at": float(note["updated_at"]),
        "title": note.get("title") or "",
        "excerpt": excerpt,
        "mood": note.get("mood") or "",
        "readers": _json_actor_list(note.get("readers_json"), owner_id=owner_id),
        "commenters": _json_actor_list(note.get("commenters_json"), owner_id=owner_id),
        "response_expectation": expect,
        "response_expectation_label": RESPONSE_EXPECTATION_LABELS[expect],
        "can_read": can_read_body,
        "can_unlock": False,
        "can_comment": _comment_permission_for_viewer(note, viewer_id, can_read_body),
        "opened_by_me": opened_by_me,
        "viewer_opened": opened_by_me,
        "is_unread_for_me": (viewer_id != owner_id and not opened_by_me),
        "is_frozen": is_frozen,
        "comment_count": stat["total"],
        "has_new_comments": has_new_comments,
        "has_tts": bool(owner_id in ("aion", "connor") and can_read_body),
    }

    if viewer_id == owner_id:
        base.update({
            "passphrase": note.get("passphrase_plain") or "",
            "passphrase_hint": note.get("passphrase_hint") or "",
            "has_passphrase": bool(note.get("passphrase_hash")),
            "referenced_note_id": note.get("referenced_note_id"),
            "opened_readers": frozen_readers,
            "can_edit_body": not is_frozen,
            "can_delete": not is_frozen,
        })
    return base


async def _project_note_detail(
    db: aiosqlite.Connection,
    note: dict[str, Any],
    *,
    viewer_id: str,
) -> dict[str, Any]:
    access_map = await _load_access_map(db, [note["id"]], viewer_id)
    access = access_map.get(note["id"])
    comment_stats = await _load_comment_stats(db, [note["id"]], viewer_id)
    opened_readers = (
        await _load_opened_readers(db, note["id"], note["owner_id"])
        if viewer_id == note["owner_id"] else None
    )
    item = _project_note_list_item(
        note,
        viewer_id=viewer_id,
        access=access,
        day_seq=1,
        comment_stat=comment_stats.get(note["id"]),
        opened_readers=opened_readers,
    )
    item["content"] = note["content"]
    item["excerpt"] = _clip(note["content"], 110)
    item["comments"] = await _load_comments_for_note(db, note["id"])
    item["referenced_note"] = await _load_referenced_note_summary(
        db, note.get("referenced_note_id"), viewer_id
    )
    return item


async def _broadcast_rooms_changed(owner_id: str, kind: str) -> None:
    """只发送不含标题/正文/私密条数的刷新信号。"""
    try:
        await manager.broadcast({
            "type": "rooms_changed",
            "data": {"owner_id": owner_id, "kind": kind},
        })
    except Exception:
        pass


async def _summarize_unseen_events_for_owner(
    db: aiosqlite.Connection,
    owner_id: str,
) -> dict[str, Any]:
    cur = await db.execute(
        "SELECT e.id, e.actor_id, e.note_id, e.event_type, e.created_at, n.title AS note_title "
        "FROM room_events e "
        "LEFT JOIN room_notes n ON n.id = e.note_id "
        "WHERE e.room_owner=? AND e.seen_by_owner=0 ORDER BY e.created_at DESC LIMIT 40",
        (owner_id,),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return {"count": 0, "summary_lines": [], "events": []}

    visit_actors: list[str] = []
    visit_times: dict[str, float] = {}
    comment_pairs: dict[tuple[str, str], dict[str, Any]] = {}
    open_pairs: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        actor = row["actor_id"]
        actor_name = ACTOR_LABELS.get(actor, actor)
        etype = row["event_type"]
        note_id = str(row.get("note_id") or "")
        note_title = str(row.get("note_title") or "一页笔记").strip() or "一页笔记"
        if etype == "visit_room":
            if actor not in visit_actors:
                visit_actors.append(actor)
                visit_times[actor] = float(row["created_at"])
        elif etype in ("comment", "reply_comment") and note_id:
            key = (actor, note_id)
            if key not in comment_pairs:
                comment_pairs[key] = {
                    "actor_id": actor,
                    "actor_name": actor_name,
                    "note_id": note_id,
                    "note_title": note_title,
                    "text": f"{actor_name} 在《{note_title}》下留了言",
                    "created_at": float(row["created_at"]),
                }
        elif etype in ("open_note", "unlock_note") and note_id:
            key = (actor, note_id)
            if key not in open_pairs:
                verb = "解开了暗号页" if etype == "unlock_note" else "看过"
                open_pairs[key] = {
                    "actor_id": actor,
                    "actor_name": actor_name,
                    "note_id": note_id,
                    "note_title": note_title,
                    "text": f"{actor_name} {verb}《{note_title}》",
                    "created_at": float(row["created_at"]),
                }

    summary_lines: list[str] = []
    structured_events: list[dict[str, Any]] = []
    for actor in visit_actors:
        actor_name = ACTOR_LABELS.get(actor, actor)
        line = f"{actor_name} 来过你的房间"
        summary_lines.append(line)
        structured_events.append({
            "event_type": "visit_room",
            "actor_id": actor,
            "actor_name": actor_name,
            "note_id": "",
            "text": line,
            "created_at": visit_times.get(actor, 0.0),
        })
    for item in list(open_pairs.values())[:6]:
        summary_lines.append(item["text"])
        structured_events.append({"event_type": "open_note", **item})
    for item in list(comment_pairs.values())[:6]:
        summary_lines.append(item["text"])
        structured_events.append({"event_type": "comment", **item})

    return {
        "count": len(rows),
        "summary_lines": summary_lines,
        "events": structured_events,
    }


async def ack_owner_events(owner_id: str) -> int:
    owner_id = validate_actor(owner_id)
    async with get_db() as db:
        await _ensure_db(db)
        cur = await db.execute(
            "UPDATE room_events SET seen_by_owner=1 WHERE room_owner=? AND seen_by_owner=0",
            (owner_id,),
        )
        await db.commit()
        return cur.rowcount or 0


async def _room_unread_stats_for_viewer(
    db: aiosqlite.Connection,
    room_owner: str,
    viewer_id: str,
) -> dict[str, int]:
    cur = await db.execute("SELECT * FROM room_notes WHERE owner_id=?", (room_owner,))
    notes = [dict(r) for r in await cur.fetchall()]
    note_ids = [n["id"] for n in notes]
    access_map = await _load_access_map(db, note_ids, viewer_id)
    comment_stats = await _load_comment_stats(db, note_ids, viewer_id)

    unread_notes = 0
    invited_locked = 0
    unread_comments = 0
    visible_notes = 0
    for note in notes:
        nid = note["id"]
        access = access_map.get(nid)
        state, can_read = _classify_access(note, viewer_id, access)
        if state != "sealed":
            visible_notes += 1
        if state == "locked_invited":
            invited_locked += 1
        elif state == "diary_open" and viewer_id != room_owner and (not access or access.get("opened_at") is None):
            unread_notes += 1
        if can_read:
            stat = comment_stats.get(nid)
            last_seen = float((access or {}).get("last_opened_at") or 0.0)
            if stat and stat["other_count"] > 0 and stat["latest_other_at"] > last_seen:
                unread_comments += 1

    unseen_events = 0
    if viewer_id == room_owner:
        ev_cur = await db.execute(
            "SELECT COUNT(*) FROM room_events WHERE room_owner=? AND seen_by_owner=0",
            (room_owner,),
        )
        unseen_events = int((await ev_cur.fetchone())[0])

    total_badge = unread_notes + invited_locked + unread_comments + unseen_events
    note_count = len(notes) if viewer_id == room_owner else visible_notes
    return {
        "note_count": note_count,
        "unread_notes": unread_notes,
        "invited_locked": invited_locked,
        "unseen_count": unread_notes + invited_locked,
        "unread_comments": unread_comments,
        "unseen_events": unseen_events,
        "badge_count": total_badge,
    }


async def get_rooms_overview(viewer_id: str = "user") -> dict[str, Any]:
    viewer_id = validate_actor(viewer_id)
    async with get_db() as db:
        await _ensure_db(db)
        rooms: list[dict[str, Any]] = []
        total_badge = 0
        for owner_id in ROOM_ACTORS:
            stats = await _room_unread_stats_for_viewer(db, owner_id, viewer_id)
            total_badge += stats["badge_count"]
            cur = await db.execute(
                "SELECT created_at FROM room_notes WHERE owner_id=? ORDER BY created_at DESC LIMIT 1",
                (owner_id,),
            )
            latest = await cur.fetchone()
            alerts = (
                (await _summarize_unseen_events_for_owner(db, owner_id))["events"]
                if owner_id == viewer_id else []
            )
            rooms.append({
                "owner_id": owner_id,
                "room_title": ROOM_TITLES[owner_id],
                "actor_name": ACTOR_LABELS[owner_id],
                "is_own_room": owner_id == viewer_id,
                "last_lit_day": _day_key(latest["created_at"]) if latest else "",
                "alerts": alerts,
                **stats,
            })
        return {
            "viewer_id": viewer_id,
            "rooms": rooms,
            "total_badge": total_badge,
        }


async def get_rooms_unread_badge(viewer_id: str = "user") -> dict[str, Any]:
    overview = await get_rooms_overview(viewer_id=viewer_id)
    return {
        "has_unread": overview["total_badge"] > 0,
        "unread_count": overview["total_badge"],
    }


async def list_room_notes(
    room_owner: str,
    *,
    viewer_id: str = "user",
    filter_kind: str = "all",
    month: str = "",
    date: str = "",
    q: str = "",
    record_visit: bool = False,
) -> dict[str, Any]:
    room_owner = validate_actor(room_owner)
    viewer_id = validate_actor(viewer_id)
    needle = str(q or "").strip().casefold()
    month_filter = str(month or "").strip()
    date_filter = str(date or "").strip()

    async with get_db() as db:
        await _ensure_db(db)
        if record_visit and viewer_id != room_owner:
            await _record_room_event(
                db,
                room_owner=room_owner,
                actor_id=viewer_id,
                event_type="visit_room",
                dedupe_visit=True,
            )
            await db.commit()

        cur = await db.execute(
            "SELECT * FROM room_notes WHERE owner_id=? ORDER BY created_at DESC, rowid DESC",
            (room_owner,),
        )
        all_rows = [dict(r) for r in await cur.fetchall()]
        note_ids = [r["id"] for r in all_rows]
        access_map = await _load_access_map(db, note_ids, viewer_id)
        comment_stats = await _load_comment_stats(db, note_ids, viewer_id)

        # 按天计算写过第几篇（正序编号 1..k）
        day_totals: dict[str, int] = {}
        day_seq_by_id: dict[str, int] = {}
        for row in reversed(all_rows):
            dk = _day_key(row["created_at"])
            day_totals[dk] = day_totals.get(dk, 0) + 1
            day_seq_by_id[row["id"]] = day_totals[dk]

        day_lights: dict[str, dict[str, int]] = {}
        opened_map: dict[str, list[dict[str, Any]]] = {}
        if viewer_id == room_owner:
            for nid in note_ids:
                opened_map[nid] = await _load_opened_readers(db, nid, room_owner)

        projected_items: list[dict[str, Any]] = []
        for row in all_rows:
            dk = _day_key(row["created_at"])
            light = day_lights.setdefault(dk, {"count": 0, "open_count": 0, "locked_invited_count": 0})
            light["count"] += 1

            proj = _project_note_list_item(
                row,
                viewer_id=viewer_id,
                access=access_map.get(row["id"]),
                day_seq=day_seq_by_id[row["id"]],
                comment_stat=comment_stats.get(row["id"]),
                opened_readers=opened_map.get(row["id"]),
            )
            if proj["access_state"] == "locked_invited":
                light["locked_invited_count"] += 1
            elif proj["can_read"]:
                light["open_count"] += 1

            if month_filter and not dk.startswith(month_filter):
                continue
            if date_filter and dk != date_filter:
                continue

            if needle:
                # 仅在当前查看者已拥有正文读取权限的笔记内检索，绝不通过搜索探测未公开笔记。
                if not proj["can_read"]:
                    continue
                haystack = "\n".join([
                    str(row.get("title") or ""),
                    str(row.get("content") or ""),
                    str(row.get("mood") or ""),
                ]).casefold()
                if needle not in haystack:
                    continue

            # 未开放页没有 status，按类型筛选时不能用原始行推断它的类型。
            if filter_kind in ("diary", "locked"):
                if proj.get("status") != filter_kind:
                    continue
            elif filter_kind == "private":
                if viewer_id == room_owner:
                    if proj["status"] != "private":
                        continue
                else:
                    if proj["access_state"] != "sealed":
                        continue
            elif filter_kind in ("unread_comments", "commented"):
                if not proj["has_new_comments"]:
                    continue
            elif filter_kind == "unread":
                if not (proj.get("is_unread_for_me") or proj["access_state"] == "locked_invited" or proj["has_new_comments"]):
                    continue

            projected_items.append(proj)

        alerts_summary = (
            await _summarize_unseen_events_for_owner(db, room_owner)
            if viewer_id == room_owner else {"count": 0, "summary_lines": [], "events": []}
        )

    return {
        "room_owner": room_owner,
        "room_title": ROOM_TITLES[room_owner],
        "actor_name": ACTOR_LABELS[room_owner],
        "viewer_id": viewer_id,
        "items": projected_items,
        "day_lights": day_lights,
        "alerts": alerts_summary["events"],
    }


async def get_room_note_detail(
    room_owner: str,
    note_id: str,
    *,
    viewer_id: str = "user",
    mark_opened: bool = True,
) -> dict[str, Any]:
    room_owner = validate_actor(room_owner)
    viewer_id = validate_actor(viewer_id)
    if str(note_id or "").startswith("sealed:"):
        raise RoomError("笔记不存在或暂未向你开放", 404)

    async with get_db() as db:
        await _ensure_db(db)
        note = await _load_note_row(db, note_id)
        if not note or note["owner_id"] != room_owner:
            raise RoomError("笔记不存在", 404)

        access_map = await _load_access_map(db, [note_id], viewer_id)
        access_state, can_read_body = _classify_access(note, viewer_id, access_map.get(note_id))
        if access_state == "sealed":
            raise RoomError("笔记不存在或暂未向你开放", 404)
        if not can_read_body:
            raise RoomError("还没打开", 403)

        now = time.time()
        if viewer_id == room_owner:
            # 记录作者自己查看该笔记/留言板的时间，用于清除 has_new_comments 红点
            cur = await db.execute(
                "SELECT 1 FROM room_note_access WHERE note_id=? AND viewer_id=?",
                (note_id, viewer_id),
            )
            if await cur.fetchone():
                await db.execute(
                    "UPDATE room_note_access SET last_opened_at=? WHERE note_id=? AND viewer_id=?",
                    (now, note_id, viewer_id),
                )
            else:
                await db.execute(
                    "INSERT INTO room_note_access (note_id, viewer_id, unlocked_at, opened_at, last_opened_at) "
                    "VALUES (?,?,NULL,NULL,?)",
                    (note_id, viewer_id, now),
                )
            await db.commit()
        elif mark_opened:
            await _mark_viewer_access(db, note, viewer_id, opened=True)
            await db.commit()
            note = await _load_note_row(db, note_id) or note

        detail = await _project_note_detail(db, note, viewer_id=viewer_id)

    if viewer_id != room_owner and mark_opened:
        await _broadcast_rooms_changed(room_owner, "opened")
    return detail


async def create_room_note(
    owner_id: str,
    *,
    status: str = "private",
    title: str = "",
    content: str = "",
    mood: str = "",
    readers: list[str] | None = None,
    commenters: list[str] | None = None,
    response_expectation: str = "open",
    passphrase: str = "",
    passphrase_hint: str = "",
    referenced_note_id: str | None = None,
    source_type: str = "manual",
    source_ref: str = "",
    source_start_ts: float | None = None,
    source_end_ts: float | None = None,
    created_at: float | None = None,
) -> dict[str, Any]:
    owner_id = validate_actor(owner_id)
    status = str(status or "private").strip().lower()
    if status not in NOTE_STATUSES:
        raise RoomError("不支持的笔记状态", 422)
    clean_content = str(content or "").strip()
    if not clean_content:
        raise RoomError("笔记正文不能为空", 422)
    clean_title = str(title or "").strip()[:160]
    clean_mood = str(mood or "").strip()[:40]
    expect = str(response_expectation or "open").strip().lower()
    if expect not in RESPONSE_EXPECTATIONS:
        expect = "open"

    if status == "private":
        clean_readers: list[str] = []
        clean_commenters: list[str] = []
    else:
        clean_readers = (
            _json_actor_list(readers, owner_id=owner_id)
            if readers is not None else _default_readers(owner_id, status)
        )
        clean_commenters = (
            _json_actor_list(commenters, owner_id=owner_id)
            if commenters is not None else list(clean_readers)
        )

    passphrase_hash = ""
    passphrase_plain = ""
    clean_hint = ""
    passphrase_updated_at = None
    if status == "locked":
        passphrase_hash = hash_passphrase(passphrase)
        passphrase_plain = str(passphrase or "").strip()[:200]
        clean_hint = str(passphrase_hint or "").strip()[:160]
        passphrase_updated_at = time.time()

    now = float(created_at) if created_at is not None else time.time()
    note_id = f"rn_{owner_id}_{int(now * 1000)}_{uuid.uuid4().hex[:6]}"
    ref_id = str(referenced_note_id or "").strip() or None

    async with get_db() as db:
        await _ensure_db(db)
        if ref_id:
            ref_row = await _load_note_row(db, ref_id)
            if not ref_row:
                ref_id = None
            else:
                acc = await _load_access_map(db, [ref_id], owner_id)
                _, can_ref = _classify_access(ref_row, owner_id, acc.get(ref_id))
                if not can_ref:
                    ref_id = None

        await db.execute(
            "INSERT INTO room_notes "
            "(id, owner_id, status, title, content, mood, readers_json, commenters_json, "
            "response_expectation, passphrase_hash, passphrase_plain, passphrase_hint, passphrase_updated_at, "
            "referenced_note_id, source_type, source_ref, source_start_ts, source_end_ts, "
            "first_opened_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
            (
                note_id,
                owner_id,
                status,
                clean_title,
                clean_content,
                clean_mood,
                json.dumps(clean_readers, ensure_ascii=False),
                json.dumps(clean_commenters, ensure_ascii=False),
                expect,
                passphrase_hash,
                passphrase_plain,
                clean_hint,
                passphrase_updated_at,
                ref_id,
                str(source_type or "").strip(),
                str(source_ref or "").strip(),
                source_start_ts,
                source_end_ts,
                now,
                now,
            ),
        )
        await db.commit()
        note = await _load_note_row(db, note_id)
        detail = await _project_note_detail(db, note, viewer_id=owner_id)

    await _broadcast_rooms_changed(owner_id, "created")
    return detail


async def update_room_note(
    owner_id: str,
    note_id: str,
    *,
    status: Optional[str] = None,
    title: Optional[str] = None,
    content: Optional[str] = None,
    mood: Optional[str] = None,
    readers: Optional[list[str]] = None,
    commenters: Optional[list[str]] = None,
    response_expectation: Optional[str] = None,
    passphrase: Optional[str] = None,
    passphrase_hint: Optional[str] = None,
    referenced_note_id: Optional[str] = None,
) -> dict[str, Any]:
    owner_id = validate_actor(owner_id)
    async with get_db() as db:
        await _ensure_db(db)
        note = await _load_note_row(db, note_id)
        if not note or note["owner_id"] != owner_id:
            raise RoomError("笔记不存在", 404)

        opened_readers = await _load_opened_readers(db, note_id, owner_id)
        opened_ids = {item["viewer_id"] for item in opened_readers}
        is_frozen = bool(note.get("first_opened_at") is not None or opened_ids)

        cur_readers = _json_actor_list(note.get("readers_json"), owner_id=owner_id)
        cur_commenters = _json_actor_list(note.get("commenters_json"), owner_id=owner_id)

        if is_frozen:
            if title is not None and title.strip() != (note["title"] or "").strip():
                raise RoomError("已有受邀者实际读过正文，标题已固定，不能修改", 409)
            if content is not None and content.strip() != (note["content"] or "").strip():
                raise RoomError("已有受邀者实际读过正文，正文已固定，请在留言板补充或新建关联笔记", 409)
            if mood is not None and mood.strip() != (note["mood"] or "").strip():
                raise RoomError("已有受邀者实际读过正文，原文心情已固定", 409)
            if passphrase is not None and passphrase.strip() != "":
                raise RoomError("已有受邀者打开过正文，不能修改暗号", 409)
            if passphrase_hint is not None and passphrase_hint.strip() != (note["passphrase_hint"] or "").strip():
                raise RoomError("已有受邀者打开过正文，不能修改暗号提示", 409)
            if referenced_note_id is not None and (referenced_note_id or None) != note.get("referenced_note_id"):
                raise RoomError("已有受邀者打开过正文，不能修改关联笔记", 409)

            next_status = note["status"]
            if status is not None:
                req_status = str(status).strip().lower()
                if req_status not in NOTE_STATUSES:
                    raise RoomError("不支持的笔记状态", 422)
                if req_status == "private":
                    raise RoomError("已有受邀者实际读过正文，不能退回私人页", 409)
                if note["status"] == "diary" and req_status == "locked":
                    raise RoomError("已有受邀者读过这份日记，不能再锁回暗号页", 409)
                next_status = req_status

            next_readers = cur_readers
            if readers is not None:
                candidate_readers = _json_actor_list(readers, owner_id=owner_id)
                if not opened_ids.issubset(set(candidate_readers)):
                    raise RoomError("已实际读过正文的读者拥有永久可见权限，不能撤回", 409)
                next_readers = candidate_readers

            next_commenters = cur_commenters if commenters is None else _json_actor_list(commenters, owner_id=owner_id)
            next_expect = note["response_expectation"]
            if response_expectation is not None:
                req_expect = str(response_expectation).strip().lower()
                if req_expect in RESPONSE_EXPECTATIONS:
                    next_expect = req_expect

            now = time.time()
            await db.execute(
                "UPDATE room_notes SET status=?, readers_json=?, commenters_json=?, "
                "response_expectation=?, updated_at=? WHERE id=?",
                (
                    next_status,
                    json.dumps(next_readers, ensure_ascii=False),
                    json.dumps(next_commenters, ensure_ascii=False),
                    next_expect,
                    now,
                    note_id,
                ),
            )
            await db.commit()
            updated = await _load_note_row(db, note_id)
            detail = await _project_note_detail(db, updated, viewer_id=owner_id)
            await _broadcast_rooms_changed(owner_id, "updated")
            return detail

        # 未被任何受邀者读过：允许自由改写、删改暗号、调整受邀对象或流转三态
        next_status = str(status if status is not None else note["status"]).strip().lower()
        if next_status not in NOTE_STATUSES:
            raise RoomError("不支持的笔记状态", 422)

        next_title = (title if title is not None else note["title"]).strip()[:160]
        next_content = (content if content is not None else note["content"]).strip()
        if not next_content:
            raise RoomError("笔记正文不能为空", 422)
        next_mood = (mood if mood is not None else note["mood"]).strip()[:40]
        next_expect = str(
            response_expectation if response_expectation is not None else note["response_expectation"]
        ).strip().lower()
        if next_expect not in RESPONSE_EXPECTATIONS:
            next_expect = "open"

        if next_status == "private":
            next_readers = []
            next_commenters = []
            next_hash = ""
            next_plain = ""
            next_hint = ""
            next_pw_ts = None
        else:
            if readers is not None:
                next_readers = _json_actor_list(readers, owner_id=owner_id)
            elif cur_readers:
                next_readers = cur_readers
            else:
                next_readers = _default_readers(owner_id, next_status)

            if commenters is not None:
                next_commenters = _json_actor_list(commenters, owner_id=owner_id)
            elif cur_commenters or note["status"] == "private":
                next_commenters = list(next_readers) if note["status"] == "private" else cur_commenters
            else:
                next_commenters = list(next_readers)

            next_hash = note["passphrase_hash"]
            next_plain = str(note.get("passphrase_plain") or "")
            next_hint = (passphrase_hint if passphrase_hint is not None else note["passphrase_hint"]).strip()[:160]
            next_pw_ts = note["passphrase_updated_at"]
            if next_status == "locked":
                if passphrase is not None and passphrase.strip():
                    next_hash = hash_passphrase(passphrase)
                    next_plain = passphrase.strip()[:200]
                    next_pw_ts = time.time()
                elif not next_hash:
                    raise RoomError("暗号页需要设置暗号", 422)
            else:
                next_hash = ""
                next_plain = ""
                next_hint = ""
                next_pw_ts = None

        next_ref_id = note.get("referenced_note_id")
        if referenced_note_id is not None:
            candidate_ref = str(referenced_note_id or "").strip() or None
            if candidate_ref and candidate_ref != note_id:
                ref_row = await _load_note_row(db, candidate_ref)
                if ref_row:
                    acc = await _load_access_map(db, [candidate_ref], owner_id)
                    _, can_ref = _classify_access(ref_row, owner_id, acc.get(candidate_ref))
                    next_ref_id = candidate_ref if can_ref else None
                else:
                    next_ref_id = None
            else:
                next_ref_id = None

        now = time.time()
        await db.execute(
            "UPDATE room_notes SET status=?, title=?, content=?, mood=?, readers_json=?, commenters_json=?, "
            "response_expectation=?, passphrase_hash=?, passphrase_plain=?, passphrase_hint=?, passphrase_updated_at=?, "
            "referenced_note_id=?, updated_at=? WHERE id=?",
            (
                next_status,
                next_title,
                next_content,
                next_mood,
                json.dumps(next_readers, ensure_ascii=False),
                json.dumps(next_commenters, ensure_ascii=False),
                next_expect,
                next_hash,
                next_plain,
                next_hint,
                next_pw_ts,
                next_ref_id,
                now,
                note_id,
            ),
        )
        await db.commit()
        updated = await _load_note_row(db, note_id)
        detail = await _project_note_detail(db, updated, viewer_id=owner_id)

    await _broadcast_rooms_changed(owner_id, "updated")
    return detail


async def delete_room_note(owner_id: str, note_id: str) -> dict[str, Any]:
    owner_id = validate_actor(owner_id)
    async with get_db() as db:
        await _ensure_db(db)
        note = await _load_note_row(db, note_id)
        if not note or note["owner_id"] != owner_id:
            raise RoomError("笔记不存在", 404)
        opened_readers = await _load_opened_readers(db, note_id, owner_id)
        if note.get("first_opened_at") is not None or opened_readers:
            raise RoomError("已有受邀者实际读过正文，这篇笔记已固定，不能删除", 409)
        await db.execute("DELETE FROM room_notes WHERE id=?", (note_id,))
        await db.execute("DELETE FROM room_note_access WHERE note_id=?", (note_id,))
        await db.execute("DELETE FROM room_note_comments WHERE note_id=?", (note_id,))
        await db.execute("DELETE FROM room_events WHERE note_id=?", (note_id,))
        await db.execute("DELETE FROM room_ai_guess_log WHERE note_id=?", (note_id,))
        await db.commit()

    await _broadcast_rooms_changed(owner_id, "deleted")
    return {"ok": True, "id": note_id}


async def unlock_room_note(
    room_owner: str,
    note_id: str,
    passphrase_guess: str,
    *,
    viewer_id: str = "user",
) -> dict[str, Any]:
    room_owner = validate_actor(room_owner)
    viewer_id = validate_actor(viewer_id)
    if viewer_id == room_owner:
        raise RoomError("不需要解锁自己的笔记", 400)
    if str(note_id or "").startswith("sealed:"):
        raise RoomError("笔记不存在或暂未向你开放", 404)

    async with get_db() as db:
        await _ensure_db(db)
        note = await _load_note_row(db, note_id)
        if not note or note["owner_id"] != room_owner:
            raise RoomError("笔记不存在", 404)

        readers = _json_actor_list(note.get("readers_json"), owner_id=room_owner)
        if note["status"] != "locked" or viewer_id not in readers:
            raise RoomError("笔记不存在或暂未向你开放", 404)

        access_map = await _load_access_map(db, [note_id], viewer_id)
        if _access_is_unlocked(note, access_map.get(note_id)):
            await _mark_viewer_access(db, note, viewer_id, unlocked=True, opened=True)
            await db.commit()
            note = await _load_note_row(db, note_id) or note
            detail = await _project_note_detail(db, note, viewer_id=viewer_id)
            return {"ok": True, "unlocked": True, "note": detail}

        if not verify_passphrase(passphrase_guess, note.get("passphrase_hash") or ""):
            if viewer_id in ("aion", "connor"):
                await db.execute(
                    "INSERT INTO room_ai_guess_log (note_id, actor_id, last_attempt_at, attempt_count) "
                    "VALUES (?, ?, ?, 1) "
                    "ON CONFLICT(note_id, actor_id) DO UPDATE SET "
                    "last_attempt_at=excluded.last_attempt_at, "
                    "attempt_count=room_ai_guess_log.attempt_count + 1",
                    (note_id, viewer_id, time.time()),
                )
                await db.commit()
            # 猜错只提示“还没打开”，不透露字数、相似度或差几个字。
            return {"ok": True, "unlocked": False, "message": "还没打开"}

        await _mark_viewer_access(db, note, viewer_id, unlocked=True, opened=True)
        await db.commit()
        note = await _load_note_row(db, note_id) or note
        detail = await _project_note_detail(db, note, viewer_id=viewer_id)

    await _broadcast_rooms_changed(room_owner, "unlocked")
    return {"ok": True, "unlocked": True, "note": detail}


async def add_note_comment(
    room_owner: str,
    note_id: str,
    content: str,
    *,
    author_id: str = "user",
    reply_to_comment_id: str | None = None,
) -> dict[str, Any]:
    room_owner = validate_actor(room_owner)
    author_id = validate_actor(author_id)
    clean_content = str(content or "").strip()
    if not clean_content:
        raise RoomError("留言内容不能为空", 422)
    if len(clean_content) > 4000:
        clean_content = clean_content[:4000]
    if str(note_id or "").startswith("sealed:"):
        raise RoomError("笔记不存在或暂未向你开放", 404)

    async with get_db() as db:
        await _ensure_db(db)
        note = await _load_note_row(db, note_id)
        if not note or note["owner_id"] != room_owner:
            raise RoomError("笔记不存在", 404)

        access_map = await _load_access_map(db, [note_id], author_id)
        access_state, can_read = _classify_access(note, author_id, access_map.get(note_id))
        if access_state == "sealed":
            raise RoomError("笔记不存在或暂未向你开放", 404)
        if not can_read:
            raise RoomError("还没打开，暂时不能留言", 403)
        if not _comment_permission_for_viewer(note, author_id, can_read):
            raise RoomError("这篇笔记暂未开放留言", 403)

        reply_id = str(reply_to_comment_id or "").strip() or None
        if reply_id:
            cur = await db.execute(
                "SELECT id FROM room_note_comments WHERE id=? AND note_id=?",
                (reply_id, note_id),
            )
            if not await cur.fetchone():
                reply_id = None

        now = time.time()
        comment_id = f"rnc_{int(now * 1000)}_{uuid.uuid4().hex[:6]}"
        await db.execute(
            "INSERT INTO room_note_comments "
            "(id, note_id, author_id, reply_to_comment_id, content, edited_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,NULL,?,?)",
            (comment_id, note_id, author_id, reply_id, clean_content, now, now),
        )
        if author_id != room_owner:
            await _mark_viewer_access(db, note, author_id, opened=True)
            await _record_room_event(
                db,
                room_owner=room_owner,
                actor_id=author_id,
                event_type="reply_comment" if reply_id else "comment",
                note_id=note_id,
            )
        else:
            # 主人自己回复时更新主人的 last_opened_at，顺便消掉新留言标记
            await db.execute(
                "INSERT INTO room_note_access (note_id, viewer_id, unlocked_at, opened_at, last_opened_at) "
                "VALUES (?,?,NULL,NULL,?) "
                "ON CONFLICT(note_id, viewer_id) DO UPDATE SET last_opened_at=excluded.last_opened_at",
                (note_id, room_owner, now),
            )
        await db.commit()
        detail = await _project_note_detail(db, note, viewer_id=author_id)

    await _broadcast_rooms_changed(room_owner, "commented")
    return {"ok": True, "comment_id": comment_id, "note": detail}


async def edit_note_comment(
    room_owner: str,
    note_id: str,
    comment_id: str,
    content: str,
    *,
    editor_id: str = "user",
) -> dict[str, Any]:
    room_owner = validate_actor(room_owner)
    editor_id = validate_actor(editor_id)
    clean_content = str(content or "").strip()
    if not clean_content:
        raise RoomError("留言内容不能为空", 422)
    if len(clean_content) > 4000:
        clean_content = clean_content[:4000]

    async with get_db() as db:
        await _ensure_db(db)
        note = await _load_note_row(db, note_id)
        if not note or note["owner_id"] != room_owner:
            raise RoomError("笔记不存在", 404)

        cur = await db.execute(
            "SELECT * FROM room_note_comments WHERE id=? AND note_id=?",
            (comment_id, note_id),
        )
        comment = await cur.fetchone()
        if not comment:
            raise RoomError("留言不存在", 404)
        if str(comment["author_id"]) != editor_id:
            raise RoomError("只能编辑自己的留言", 403)

        access_map = await _load_access_map(db, [note_id], editor_id)
        _, can_read = _classify_access(note, editor_id, access_map.get(note_id))
        if not can_read:
            raise RoomError("当前无权访问这篇笔记", 403)

        now = time.time()
        await db.execute(
            "UPDATE room_note_comments SET content=?, edited_at=?, updated_at=? WHERE id=?",
            (clean_content, now, now, comment_id),
        )
        await db.commit()
        detail = await _project_note_detail(db, note, viewer_id=editor_id)

    await _broadcast_rooms_changed(room_owner, "comment_edited")
    return {"ok": True, "comment_id": comment_id, "note": detail}


async def get_note_for_tts(room_owner: str, note_id: str, *, viewer_id: str = "user") -> dict[str, Any]:
    """仅限已获正文权限查看的 AI 笔记可触发语音朗读，防止 TTS 接口绕过上锁状态。"""
    room_owner = validate_actor(room_owner)
    viewer_id = validate_actor(viewer_id)
    if str(note_id or "").startswith("sealed:"):
        raise RoomError("笔记不存在或暂未向你开放", 404)

    async with get_db() as db:
        await _ensure_db(db)
        note = await _load_note_row(db, note_id)
        if not note or note["owner_id"] != room_owner:
            raise RoomError("笔记不存在", 404)
        access_map = await _load_access_map(db, [note_id], viewer_id)
        access_state, can_read = _classify_access(note, viewer_id, access_map.get(note_id))
        if access_state == "sealed":
            raise RoomError("笔记不存在或暂未向你开放", 404)
        if not can_read:
            raise RoomError("还没打开", 403)
        if room_owner not in ("aion", "connor"):
            raise RoomError("用户笔记不支持 AI 语音朗读", 403)
        return dict(note)


async def list_diary_timeline_events(
    db: aiosqlite.Connection,
    since_ts: float,
    limit: int = 100,
    *,
    viewer_id: str = "user",
) -> list[dict[str, Any]]:
    """家庭动态专用：按 viewer_id 校验阅读权限，仅返回有权阅读的日记标题事件，绝不包含正文或私人页/暗号页。"""
    viewer = validate_actor(viewer_id)
    await _ensure_db(db)
    scan_limit = max(int(limit) * 3, int(limit), 1)
    cur = await db.execute(
        "SELECT id, owner_id, status, title, readers_json, passphrase_updated_at, created_at "
        "FROM room_notes "
        "WHERE status='diary' AND created_at >= ? ORDER BY created_at DESC LIMIT ?",
        (since_ts, scan_limit),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return []
    access_map = await _load_access_map(db, [str(r["id"]) for r in rows], viewer)
    events: list[dict[str, Any]] = []
    for note in rows:
        _, can_read = _classify_access(note, viewer, access_map.get(str(note["id"])))
        if not can_read:
            continue
        events.append(
            {
                "id": str(note["id"]),
                "owner_id": str(note["owner_id"]),
                "actor_name": ACTOR_LABELS.get(str(note["owner_id"]), str(note["owner_id"])),
                "title": str(note.get("title") or "").strip(),
                "created_at": float(note["created_at"]),
            }
        )
        if len(events) >= limit:
            break
    return events


# ── AI 读写辅助（日常聊天 / Digest / 自主回房间） ─────────────────────────

def _parse_single_note_spec(payload: Any, *, owner_id: str, default_status: str = "private") -> dict[str, Any] | None:
    if isinstance(payload, str):
        raw = payload.strip()
        if not raw:
            return None
        if raw.startswith("{") and raw.endswith("}"):
            try:
                payload = json.loads(raw, strict=False)
            except (ValueError, TypeError):
                payload = None
        if isinstance(payload, str):
            parts = [part.strip() for part in raw.split("|")]
            if len(parts) >= 2 and parts[0].lower() in NOTE_STATUSES:
                status = parts[0].lower()
                title = parts[1] if len(parts) >= 3 else ""
                content = parts[2] if len(parts) >= 3 else parts[1]
                mood = parts[3] if len(parts) >= 4 else ""
                passphrase = parts[4] if len(parts) >= 5 else ""
                hint = parts[5] if len(parts) >= 6 else ""
                payload = {
                    "status": status,
                    "title": title,
                    "content": content,
                    "mood": mood,
                    "passphrase": passphrase,
                    "passphrase_hint": hint,
                }
            else:
                payload = {"status": default_status, "title": "", "content": raw}

    if not isinstance(payload, dict):
        return None

    content = str(payload.get("content") or "").strip()
    if not content:
        return None
    status = str(payload.get("status") or default_status).strip().lower()
    if status not in NOTE_STATUSES:
        status = default_status

    passphrase = str(payload.get("passphrase") or payload.get("code") or "").strip()
    passphrase_hint = str(payload.get("passphrase_hint") or payload.get("hint") or "").strip()
    if status == "locked" and not normalize_passphrase(passphrase):
        # 模型选了暗号页但没给有效暗号时，安全降级成私人页，不写空暗号页。
        status = "private"
        passphrase = ""
        passphrase_hint = ""

    raw_readers = payload.get("readers")
    if status == "private":
        readers: list[str] = []
        commenters: list[str] = []
    else:
        readers = (
            _json_actor_list(raw_readers, owner_id=owner_id)
            if raw_readers is not None else _default_readers(owner_id, status)
        )
        raw_commenters = payload.get("commenters")
        commenters = (
            _json_actor_list(raw_commenters, owner_id=owner_id)
            if raw_commenters is not None else list(readers)
        )
        if status == "diary" and not readers:
            readers = _default_readers(owner_id, "diary")
            if raw_commenters is None:
                commenters = list(readers)

    expect = str(payload.get("response_expectation") or payload.get("expect") or "open").strip().lower()
    if expect not in RESPONSE_EXPECTATIONS:
        expect = "open"

    return {
        "status": status,
        "title": str(payload.get("title") or "").strip()[:160],
        "content": content,
        "mood": str(payload.get("mood") or "").strip()[:40],
        "passphrase": passphrase,
        "passphrase_hint": passphrase_hint[:160],
        "readers": readers,
        "commenters": commenters,
        "response_expectation": expect,
        "referenced_note_id": str(payload.get("referenced_note_id") or "").strip() or None,
    }


def strip_room_note_commands(text: str) -> str:
    if not text:
        return ""
    return ROOM_NOTE_CMD_PATTERN.sub("", text).strip()


async def process_chat_room_note_commands(
    text: str,
    *,
    actor: str,
    source_type: str = "chat_command",
    source_ref: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """在日常聊天回复中提取并静默写入 [ROOM_NOTE]...[/ROOM_NOTE]，不在聊天气泡或系统消息里剧透。"""
    if not text:
        return "", []
    matches = ROOM_NOTE_CMD_PATTERN.findall(text)
    if not matches:
        return text, []

    cleaned = ROOM_NOTE_CMD_PATTERN.sub("", text).strip()
    if actor not in ("aion", "connor"):
        return cleaned, []

    from capabilities import is_capability_enabled
    if not is_capability_enabled("room_notes"):
        return cleaned, []

    saved: list[dict[str, Any]] = []
    # 每轮聊天最多写入 1 条，避免回复附带刷屏。
    for raw_block in matches[:1]:
        spec = _parse_single_note_spec(raw_block, owner_id=actor, default_status="private")
        if not spec:
            continue
        try:
            created = await create_room_note(
                actor,
                status=spec["status"],
                title=spec["title"],
                content=spec["content"],
                mood=spec["mood"],
                readers=spec["readers"],
                commenters=spec["commenters"],
                response_expectation=spec["response_expectation"],
                passphrase=spec["passphrase"],
                passphrase_hint=spec["passphrase_hint"],
                referenced_note_id=spec["referenced_note_id"],
                source_type=source_type,
                source_ref=source_ref,
            )
            saved.append(created)
        except Exception as exc:
            print(f"[room_notes] 聊天写入失败 ({actor}): {exc}")
    return cleaned, saved


async def build_today_room_digest_context(actor: str) -> str:
    """为 digest 提示提供今天已有房间笔记的标题与状态目录（防重复，不含正文）。"""
    if actor not in ROOM_ACTORS:
        return ""
    day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    async with get_db() as db:
        await _ensure_db(db)
        cur = await db.execute(
            "SELECT id, status, title, created_at FROM room_notes "
            "WHERE owner_id=? AND created_at >= ? ORDER BY created_at DESC LIMIT 8",
            (actor, day_start),
        )
        rows = await cur.fetchall()
    if not rows:
        return ""
    status_cn = {"private": "私人页", "locked": "暗号页", "diary": "日记"}
    lines = []
    for row in rows:
        ts = time.strftime("%H:%M", time.localtime(float(row["created_at"])))
        label = status_cn.get(row["status"], row["status"])
        title = str(row["title"] or "无题").strip() or "无题"
        lines.append(f"- [{ts}][{label}] 《{title}》")
    return "你今天已经在自己房间里写过的笔记（勿重复写同一件事）：\n" + "\n".join(lines)


async def apply_digest_room_notes(
    actor: str,
    data: dict[str, Any] | None,
    *,
    source_type: str,
    source_ref: str = "",
    source_start_ts: float | None = None,
    source_end_ts: float | None = None,
    max_notes: int = 3,
) -> list[dict[str, Any]]:
    """把 digest 结果写入房间笔记：支持 room_notes 多项数组，也兼容旧版 write_diary/diary 格式。"""
    if not isinstance(data, dict) or actor not in ("aion", "connor"):
        return []

    specs: list[dict[str, Any]] = []
    raw_list = data.get("room_notes")
    if isinstance(raw_list, list) and raw_list:
        for item in raw_list[:max_notes]:
            parsed = _parse_single_note_spec(item, owner_id=actor, default_status="private")
            if parsed:
                specs.append(parsed)
    else:
        from diary import normalize_diary_payload
        diary_entry, _ = normalize_diary_payload(data)
        if data.get("write_diary") is not False and diary_entry.get("content"):
            parsed = _parse_single_note_spec(
                {**diary_entry, "status": "diary", "readers": ["user"], "commenters": ["user"]},
                owner_id=actor,
                default_status="diary",
            )
            if parsed:
                specs.append(parsed)

    created_notes: list[dict[str, Any]] = []
    for spec in specs:
        try:
            note = await create_room_note(
                actor,
                status=spec["status"],
                title=spec["title"],
                content=spec["content"],
                mood=spec["mood"],
                readers=spec["readers"],
                commenters=spec["commenters"],
                response_expectation=spec["response_expectation"],
                passphrase=spec["passphrase"],
                passphrase_hint=spec["passphrase_hint"],
                referenced_note_id=spec["referenced_note_id"],
                source_type=source_type,
                source_ref=source_ref,
                source_start_ts=source_start_ts,
                source_end_ts=source_end_ts,
            )
            created_notes.append(note)
        except Exception as exc:
            print(f"[room_notes] digest 写入失败 ({actor}): {exc}")
    return created_notes


async def build_actor_room_visit_context(actor: str) -> dict[str, Any]:
    """为自主回房间第一步构建最小按需索引：不铺全库正文，且绝不触发已读或剧透他人秘密。"""
    actor = validate_actor(actor)
    other_actors = [a for a in ROOM_ACTORS if a != actor]
    now = time.time()

    async with get_db() as db:
        await _ensure_db(db)
        alerts = await _summarize_unseen_events_for_owner(db, actor)

        # 1. 自己房间目录：有新留言的页 + 最近 8 篇 + 随机 3 篇更早的标题索引
        own_cur = await db.execute(
            "SELECT * FROM room_notes WHERE owner_id=? ORDER BY created_at DESC",
            (actor,),
        )
        own_notes = [dict(r) for r in await own_cur.fetchall()]
        own_ids = [n["id"] for n in own_notes]
        own_stats = await _load_comment_stats(db, own_ids, actor)
        own_access = await _load_access_map(db, own_ids, actor)

        own_index_map: dict[str, dict[str, Any]] = {}
        with_new_comments: list[dict[str, Any]] = []
        recent_list: list[dict[str, Any]] = []
        older_pool: list[dict[str, Any]] = []

        for idx, note in enumerate(own_notes):
            nid = note["id"]
            stat = own_stats.get(nid, {"total": 0, "latest_other_at": 0.0, "other_count": 0})
            last_seen = float((own_access.get(nid) or {}).get("last_opened_at") or 0.0)
            has_new = stat["other_count"] > 0 and stat["latest_other_at"] > last_seen
            stub = {
                "note_id": nid,
                "date": _day_key(note["created_at"]),
                "status": note["status"],
                "title": note.get("title") or "无题",
                "mood": note.get("mood") or "",
                "has_new_comments": has_new,
                "comment_count": stat["total"],
                "is_frozen": note.get("first_opened_at") is not None,
                "readers": _json_actor_list(note.get("readers_json"), owner_id=actor),
            }
            if note["status"] == "locked":
                stub["passphrase"] = note.get("passphrase_plain") or ""
                stub["passphrase_hint"] = note.get("passphrase_hint") or ""
            own_index_map[nid] = stub
            if has_new and len(with_new_comments) < 5:
                with_new_comments.append(stub)
            elif idx < 8:
                recent_list.append(stub)
            else:
                older_pool.append(stub)

        import random
        random_older = random.sample(older_pool, min(3, len(older_pool))) if older_pool else []

        # 2. 其他房间里向我开放的未读日记、待猜暗号页、以及有新留言回复的互动页
        invited_diaries: list[dict[str, Any]] = []
        invited_locked: list[dict[str, Any]] = []
        invited_comment_updates: list[dict[str, Any]] = []
        door_lights: list[str] = []

        for other in other_actors:
            cur = await db.execute(
                "SELECT * FROM room_notes WHERE owner_id=? ORDER BY created_at DESC LIMIT 60",
                (other,),
            )
            other_notes = [dict(r) for r in await cur.fetchall()]
            other_ids = [n["id"] for n in other_notes]
            acc_map = await _load_access_map(db, other_ids, actor)
            cmt_map = await _load_comment_stats(db, other_ids, actor)
            guess_cur = await db.execute(
                "SELECT note_id, last_attempt_at FROM room_ai_guess_log WHERE actor_id=?",
                (actor,),
            )
            guess_map = {str(r["note_id"]): float(r["last_attempt_at"]) for r in await guess_cur.fetchall()}

            lit_days: list[str] = []
            for note in other_notes:
                dk = _day_key(note["created_at"])
                if dk not in lit_days:
                    lit_days.append(dk)
                nid = note["id"]
                access = acc_map.get(nid)
                state, can_read = _classify_access(note, actor, access)
                if state == "locked_invited":
                    last_try = guess_map.get(nid, 0.0)
                    if (now - last_try) >= AI_GUESS_COOLDOWN_SECONDS:
                        invited_locked.append({
                            "note_id": nid,
                            "room_owner": other,
                            "room_title": ROOM_TITLES[other],
                            "date": dk,
                            "hint": note.get("passphrase_hint") or "",
                            "expectation": RESPONSE_EXPECTATION_LABELS.get(
                                note.get("response_expectation") or "open", ""
                            ),
                        })
                elif state == "diary_open" and (not access or access.get("opened_at") is None):
                    invited_diaries.append({
                        "note_id": nid,
                        "room_owner": other,
                        "room_title": ROOM_TITLES[other],
                        "date": dk,
                        "title": note.get("title") or "无题",
                        "mood": note.get("mood") or "",
                        "expectation": RESPONSE_EXPECTATION_LABELS.get(
                            note.get("response_expectation") or "open", ""
                        ),
                    })
                elif can_read:
                    stat = cmt_map.get(nid)
                    last_seen = float((access or {}).get("last_opened_at") or 0.0)
                    if stat and stat["other_count"] > 0 and stat["latest_other_at"] > last_seen:
                        invited_comment_updates.append({
                            "note_id": nid,
                            "room_owner": other,
                            "room_title": ROOM_TITLES[other],
                            "date": dk,
                            "title": note.get("title") or "无题",
                        })

            if lit_days:
                door_lights.append(f"{ROOM_TITLES[other]}最近亮灯日期：{', '.join(lit_days[:4])}")

        # 既已正式“进自己房间”，先将自己房间未读来访提醒标为已阅
        await db.execute(
            "UPDATE room_events SET seen_by_owner=1 WHERE room_owner=? AND seen_by_owner=0",
            (actor,),
        )
        await db.commit()

    return {
        "actor": actor,
        "room_title": ROOM_TITLES[actor],
        "alerts": alerts["events"],
        "own_with_new_comments": with_new_comments,
        "own_recent": recent_list,
        "own_random_older": random_older,
        "invited_diaries": invited_diaries[:6],
        "invited_locked": invited_locked[:6],
        "invited_comment_updates": invited_comment_updates[:4],
        "door_lights": door_lights,
    }


async def load_selected_notes_for_actor(actor: str, note_ids: list[str]) -> list[dict[str, Any]]:
    """Step 2 按需加载被 AI 点名翻开的正文；对于受邀读别人笔记，这里才真正记录 opened_at。"""
    actor = validate_actor(actor)
    loaded: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_id in note_ids[:4]:
        nid = str(raw_id or "").strip()
        if not nid or nid in seen or nid.startswith("sealed:"):
            continue
        seen.add(nid)
        async with get_db() as db:
            await _ensure_db(db)
            note = await _load_note_row(db, nid)
            if not note:
                continue
            access_map = await _load_access_map(db, [nid], actor)
            access_state, can_read = _classify_access(note, actor, access_map.get(nid))
            if access_state == "sealed" or not can_read:
                continue
        detail = await get_room_note_detail(note["owner_id"], nid, viewer_id=actor, mark_opened=True)
        loaded.append(detail)
    return loaded
