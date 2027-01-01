"""通用历史聊天分支核心（岚与 Lumi 正式私聊共用，与具体目标窗口解耦）。

职责边界：
- 仅负责：正式私聊来源查询、按分支消息 ID 精确截断历史前情、生成不可变快照与来源追溯元数据，
  以及按 target_type 分发给已注册的目标窗口适配器。
- 严格只读正式聊天表，绝不修改原始聊天记录，也不直接操作正式记忆库。
- 目标窗口的落库、隔离、会话管理与记忆策略由各自目标适配器负责（当前内置 `persona_lab`，
  后续可扩展 `formal` 等目标而不改动核心抽取逻辑）。
"""
from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import aiosqlite

import resident_scenes as scenes
import residents
from database import get_db

SUPPORTED_SOURCE_PERSONAS = ("aion", "connor")
MIN_HISTORY_LIMIT = 4
MAX_HISTORY_LIMIT = 120
DEFAULT_HISTORY_LIMIT = 30

_META_TAG_RE = re.compile(r"<meta>[\s\S]*?</meta>", re.IGNORECASE)

BRANCH_MEMORY_NOTE = (
    "分支前情为固定快照，不随原窗口后续聊天变化；"
    "但当前长期记忆库可能包含分支时间点之后的记忆，不等同于完全还原历史记忆状态。"
)


@dataclass
class BranchSnapshotMessage:
    source_message_id: str
    role: str  # "user" | "assistant"
    content: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_message_id": self.source_message_id,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at,
        }


@dataclass
class BranchSnapshot:
    persona_id: str
    source_type: str  # "formal_private"
    source_window_id: str
    source_window_title: str
    source_message_id: str
    source_message_role: str  # "user" | "assistant"
    source_message_created_at: float
    source_message_preview: str
    branched_at: float
    history_limit: int
    messages: list[BranchSnapshotMessage] = field(default_factory=list)

    def to_branch_meta(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type,
            "persona_id": self.persona_id,
            "source_window_id": self.source_window_id,
            "source_window_title": self.source_window_title,
            "source_message_id": self.source_message_id,
            "source_message_role": self.source_message_role,
            "source_message_created_at": self.source_message_created_at,
            "source_message_preview": self.source_message_preview,
            "branched_at": self.branched_at,
            "history_limit": self.history_limit,
            "snapshot_count": len(self.messages),
            "memory_note": BRANCH_MEMORY_NOTE,
        }


def _normalize_persona_id(persona_id: str) -> str:
    pid = str(persona_id or "").strip().lower()
    if pid not in SUPPORTED_SOURCE_PERSONAS:
        raise ValueError(f"不支持的人格标识: {persona_id}（仅支持 aion / connor）")
    return pid


def clamp_history_limit(value: int | None, *, default: int = DEFAULT_HISTORY_LIMIT) -> int:
    if value is None:
        return max(MIN_HISTORY_LIMIT, min(MAX_HISTORY_LIMIT, int(default)))
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("history_limit 必须为整数") from exc
    return max(MIN_HISTORY_LIMIT, min(MAX_HISTORY_LIMIT, parsed))


def _clean_snapshot_content(role: str, content: str) -> str:
    text = str(content or "")
    if role == "assistant":
        text = _META_TAG_RE.sub("", text).strip()
    return text


def _preview_text(content: str, limit: int = 80) -> str:
    compact = re.sub(r"\s+", " ", str(content or "")).strip()
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)] + "…"


# ── 正式私聊来源查询（只读，岚与 Lumi 统一出口） ──
async def list_formal_private_windows(
    persona_id: str,
    *,
    query: str = "",
    limit: int = 20,
) -> list[dict[str, Any]]:
    pid = _normalize_persona_id(persona_id)
    limit = max(1, min(50, int(limit or 20)))
    q = str(query or "").strip()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if pid == "aion":
            if q:
                cur = await db.execute(
                    """
                    SELECT c.id, c.title, c.updated_at,
                           (SELECT COUNT(*) FROM messages m WHERE m.conv_id = c.id AND m.role IN ('user', 'assistant')) AS message_count
                    FROM conversations c
                    WHERE c.title LIKE ?
                    ORDER BY c.updated_at DESC
                    LIMIT ?
                    """,
                    (f"%{q}%", limit),
                )
            else:
                cur = await db.execute(
                    """
                    SELECT c.id, c.title, c.updated_at,
                           (SELECT COUNT(*) FROM messages m WHERE m.conv_id = c.id AND m.role IN ('user', 'assistant')) AS message_count
                    FROM conversations c
                    ORDER BY c.updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
        else:
            # Lumi 的正式私聊只认她自己的单聊房（单聊房型里还有别的居民的单聊）。
            mine = await scenes.direct_room_filter(db, residents.COMPANION)
            if q:
                cur = await db.execute(
                    f"""
                    SELECT r.id, r.title, r.updated_at,
                           (SELECT COUNT(*) FROM chatroom_messages m WHERE m.room_id = r.id AND m.sender IN ('user', 'connor')) AS message_count
                    FROM chatroom_rooms r
                    WHERE {mine} AND r.title LIKE ?
                    ORDER BY r.updated_at DESC
                    LIMIT ?
                    """,
                    (f"%{q}%", limit),
                )
            else:
                cur = await db.execute(
                    f"""
                    SELECT r.id, r.title, r.updated_at,
                           (SELECT COUNT(*) FROM chatroom_messages m WHERE m.room_id = r.id AND m.sender IN ('user', 'connor')) AS message_count
                    FROM chatroom_rooms r
                    WHERE {mine}
                    ORDER BY r.updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
        rows = await cur.fetchall()

    return [
        {
            "window_id": row["id"],
            "title": row["title"],
            "persona_id": pid,
            "source_type": "formal_private",
            "updated_at": row["updated_at"],
            "message_count": int(row["message_count"] or 0),
        }
        for row in rows
    ]


async def list_formal_private_messages(
    persona_id: str,
    window_id: str,
    *,
    query: str = "",
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    pid = _normalize_persona_id(persona_id)
    wid = str(window_id or "").strip()
    if not wid:
        raise ValueError("source_window_id 不能为空")
    offset = max(0, int(offset or 0))
    limit = max(1, min(200, int(limit or 50)))
    q = str(query or "").strip()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if pid == "aion":
            cur = await db.execute("SELECT id, title FROM conversations WHERE id = ?", (wid,))
            win = await cur.fetchone()
            if not win:
                raise KeyError(f"正式私聊窗口不存在: {wid}")
            if q:
                cur = await db.execute(
                    """
                    SELECT id, role, content, created_at
                    FROM messages
                    WHERE conv_id = ? AND role IN ('user', 'assistant') AND content LIKE ?
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT ? OFFSET ?
                    """,
                    (wid, f"%{q}%", limit, offset),
                )
            else:
                cur = await db.execute(
                    """
                    SELECT id, role, content, created_at
                    FROM messages
                    WHERE conv_id = ? AND role IN ('user', 'assistant')
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT ? OFFSET ?
                    """,
                    (wid, limit, offset),
                )
            rows = await cur.fetchall()
            messages = [
                {
                    "id": r["id"],
                    "role": "assistant" if r["role"] == "assistant" else "user",
                    "content": _clean_snapshot_content("assistant" if r["role"] == "assistant" else "user", r["content"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        else:
            cur = await db.execute(
                "SELECT id, title, type FROM chatroom_rooms WHERE id = ?",
                (wid,),
            )
            win = await cur.fetchone()
            if not win:
                raise KeyError(f"正式私聊窗口不存在: {wid}")
            # 单聊房型里还有别的居民的单聊：只认 Lumi 自己的单聊。
            if not await scenes.owns_direct(db, wid, residents.COMPANION):
                raise ValueError("仅支持从正式私聊窗口分支（不支持群聊房间）")
            if q:
                cur = await db.execute(
                    """
                    SELECT id, sender, content, created_at
                    FROM chatroom_messages
                    WHERE room_id = ? AND sender IN ('user', 'connor') AND content LIKE ?
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT ? OFFSET ?
                    """,
                    (wid, f"%{q}%", limit, offset),
                )
            else:
                cur = await db.execute(
                    """
                    SELECT id, sender, content, created_at
                    FROM chatroom_messages
                    WHERE room_id = ? AND sender IN ('user', 'connor')
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT ? OFFSET ?
                    """,
                    (wid, limit, offset),
                )
            rows = await cur.fetchall()
            messages = [
                {
                    "id": r["id"],
                    "role": "assistant" if r["sender"] == "connor" else "user",
                    "content": _clean_snapshot_content("assistant" if r["sender"] == "connor" else "user", r["content"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    return {
        "persona_id": pid,
        "window_id": wid,
        "window_title": win["title"],
        "source_type": "formal_private",
        "messages": messages,
    }


async def extract_branch_snapshot(
    persona_id: str,
    source_window_id: str,
    source_message_id: str,
    *,
    history_limit: int = DEFAULT_HISTORY_LIMIT,
) -> BranchSnapshot:
    """从正式私聊精确截断截至 source_message_id（含）的历史前情快照。

    - 严格按 `(created_at, rowid)` 截断，绝不携带分支点之后的任何消息。
    - 从用户消息分支时，快照以该用户消息结尾，不携带原 AI 回复。
    - 从 AI 回复分支时，快照以该 AI 回复结尾。
    """
    pid = _normalize_persona_id(persona_id)
    wid = str(source_window_id or "").strip()
    mid = str(source_message_id or "").strip()
    if not wid:
        raise ValueError("source_window_id 不能为空")
    if not mid:
        raise ValueError("source_message_id 不能为空")
    limit = clamp_history_limit(history_limit)

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if pid == "aion":
            cur = await db.execute("SELECT id, title FROM conversations WHERE id = ?", (wid,))
            win = await cur.fetchone()
            if not win:
                raise KeyError(f"正式私聊窗口不存在: {wid}")
            cur = await db.execute(
                "SELECT rowid, id, role, content, created_at FROM messages WHERE conv_id = ? AND id = ?",
                (wid, mid),
            )
            anchor = await cur.fetchone()
            if not anchor:
                raise KeyError(f"分支消息不存在: {mid}")
            if anchor["role"] not in ("user", "assistant"):
                raise ValueError("仅支持从用户消息或 AI 回复发起分支")
            anchor_role = "assistant" if anchor["role"] == "assistant" else "user"
            anchor_ts = float(anchor["created_at"])
            anchor_rowid = int(anchor["rowid"])

            cur = await db.execute(
                """
                SELECT id, role, content, created_at, rowid
                FROM messages
                WHERE conv_id = ?
                  AND role IN ('user', 'assistant')
                  AND (created_at < ? OR (created_at = ? AND rowid <= ?))
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (wid, anchor_ts, anchor_ts, anchor_rowid, limit),
            )
            rows = list(reversed(await cur.fetchall()))
            snap_messages = [
                BranchSnapshotMessage(
                    source_message_id=r["id"],
                    role="assistant" if r["role"] == "assistant" else "user",
                    content=_clean_snapshot_content("assistant" if r["role"] == "assistant" else "user", r["content"]),
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]
        else:
            cur = await db.execute("SELECT id, title, type FROM chatroom_rooms WHERE id = ?", (wid,))
            win = await cur.fetchone()
            if not win:
                raise KeyError(f"正式私聊窗口不存在: {wid}")
            # 单聊房型里还有别的居民的单聊：只认 Lumi 自己的单聊。
            if not await scenes.owns_direct(db, wid, residents.COMPANION):
                raise ValueError("仅支持从正式私聊窗口分支（不支持群聊房间）")
            cur = await db.execute(
                "SELECT rowid, id, sender, content, created_at FROM chatroom_messages WHERE room_id = ? AND id = ?",
                (wid, mid),
            )
            anchor = await cur.fetchone()
            if not anchor:
                raise KeyError(f"分支消息不存在: {mid}")
            if anchor["sender"] not in ("user", "connor"):
                raise ValueError("仅支持从用户消息或 AI 回复发起分支")
            anchor_role = "assistant" if anchor["sender"] == "connor" else "user"
            anchor_ts = float(anchor["created_at"])
            anchor_rowid = int(anchor["rowid"])

            cur = await db.execute(
                """
                SELECT id, sender, content, created_at, rowid
                FROM chatroom_messages
                WHERE room_id = ?
                  AND sender IN ('user', 'connor')
                  AND (created_at < ? OR (created_at = ? AND rowid <= ?))
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (wid, anchor_ts, anchor_ts, anchor_rowid, limit),
            )
            rows = list(reversed(await cur.fetchall()))
            snap_messages = [
                BranchSnapshotMessage(
                    source_message_id=r["id"],
                    role="assistant" if r["sender"] == "connor" else "user",
                    content=_clean_snapshot_content("assistant" if r["sender"] == "connor" else "user", r["content"]),
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]

    anchor_content = _clean_snapshot_content(anchor_role, anchor["content"])
    return BranchSnapshot(
        persona_id=pid,
        source_type="formal_private",
        source_window_id=wid,
        source_window_title=str(win["title"] or ""),
        source_message_id=mid,
        source_message_role=anchor_role,
        source_message_created_at=anchor_ts,
        source_message_preview=_preview_text(anchor_content),
        branched_at=time.time(),
        history_limit=limit,
        messages=snap_messages,
    )


# ── 目标窗口适配器注册机制（解耦测试窗口 / 未来正式窗口） ──
class BranchTargetAdapter(ABC):
    target_type: str

    def resolve_history_limit(
        self,
        persona_id: str,
        *,
        history_limit: int | None,
        config_overrides: dict[str, Any],
    ) -> int:
        return clamp_history_limit(history_limit)

    @abstractmethod
    async def create_target_from_snapshot(
        self,
        snapshot: BranchSnapshot,
        *,
        title: str = "",
        config_overrides: dict[str, Any] | None = None,
        trigger_reply: bool = False,
    ) -> dict[str, Any]:
        """将分支快照落盘到对应目标窗口，返回统一结果字典。"""


_TARGET_ADAPTERS: dict[str, BranchTargetAdapter] = {}


def register_branch_target(adapter: BranchTargetAdapter) -> None:
    key = str(adapter.target_type or "").strip().lower()
    if not key:
        raise ValueError("BranchTargetAdapter.target_type 不能为空")
    _TARGET_ADAPTERS[key] = adapter


def list_branch_targets() -> list[str]:
    return sorted(_TARGET_ADAPTERS.keys())


def get_branch_target(target_type: str) -> BranchTargetAdapter:
    key = str(target_type or "").strip().lower()
    if key not in _TARGET_ADAPTERS:
        supported = ", ".join(list_branch_targets()) or "无"
        raise ValueError(f"不支持的分支目标类型: {target_type}（当前支持: {supported}）")
    return _TARGET_ADAPTERS[key]


class PersonaLabBranchTarget(BranchTargetAdapter):
    """分支到人格测试窗口（复用 persona_lab 独立实验表、热会话、滚动工作记忆与只读主动搜索）。"""

    target_type = "persona_lab"

    def resolve_history_limit(
        self,
        persona_id: str,
        *,
        history_limit: int | None,
        config_overrides: dict[str, Any],
    ) -> int:
        if history_limit is not None:
            return clamp_history_limit(history_limit)
        ov_limit = (config_overrides or {}).get("context_limit")
        if ov_limit is not None:
            return clamp_history_limit(ov_limit)
        import persona_lab_adapters  # noqa: F401
        from persona_lab_core import get_persona_adapter

        formal = get_persona_adapter(persona_id).get_formal_config()
        return clamp_history_limit(formal.get("context_limit"), default=DEFAULT_HISTORY_LIMIT)

    async def create_target_from_snapshot(
        self,
        snapshot: BranchSnapshot,
        *,
        title: str = "",
        config_overrides: dict[str, Any] | None = None,
        trigger_reply: bool = False,
    ) -> dict[str, Any]:
        import persona_lab_adapters  # noqa: F401
        from persona_lab_core import (
            create_lab_window,
            get_lab_window,
            is_lab_generating,
            seed_lab_branch_snapshot_messages,
            trigger_lab_pending_reply_background,
        )

        overrides = dict(config_overrides or {})
        entered_at = time.time()
        # 历史分支测试窗默认对齐分支历史时间线：仅召回分支节点前的记忆、使用节点历史时间、关闭当下实时近况与系统能力（均允许后续手动修改）
        overrides.setdefault("scene_anchor_ts", float(snapshot.source_message_created_at))
        overrides.setdefault("scene_entered_at", entered_at)
        overrides.setdefault("scene_time_mode", "branch_anchor")
        if "memory_recall_mode" not in overrides and "include_memory_recall" not in overrides:
            overrides["memory_recall_mode"] = "branch_cutoff"
        overrides.setdefault("include_live_context", False)
        overrides.setdefault("include_cross_messages", False)
        overrides.setdefault("include_system_capabilities", False)
        overrides["context_limit"] = snapshot.history_limit

        branch_meta = snapshot.to_branch_meta()
        default_title = (title or "").strip()
        if not default_title:
            src_title = snapshot.source_window_title.strip() or "原对话"
            default_title = f"分支 · {src_title}"[:90]

        window = await create_lab_window(
            snapshot.persona_id,
            title=default_title,
            config_overrides=overrides,
            branch_meta=branch_meta,
        )
        await seed_lab_branch_snapshot_messages(
            window["id"],
            [m.to_dict() for m in snapshot.messages],
        )

        needs_initial_reply = snapshot.source_message_role == "user"
        reply_started = False
        if needs_initial_reply and trigger_reply:
            reply_started = trigger_lab_pending_reply_background(window["id"])

        refreshed = await get_lab_window(window["id"]) or window
        refreshed["is_generating"] = is_lab_generating(refreshed["id"]) or reply_started
        return {
            "target_type": self.target_type,
            "window": refreshed,
            "branch_meta": branch_meta,
            "needs_initial_reply": needs_initial_reply,
            "reply_started": reply_started,
            "supported_targets": list_branch_targets(),
        }


register_branch_target(PersonaLabBranchTarget())


TIME_TRAVEL_MODES = ("original", "lookback")
DEFAULT_TIME_TRAVEL_ORIGINAL_LIMIT = 50


def normalize_time_travel_mode(value: Any) -> str:
    mode = str(value or "original").strip().lower()
    if mode not in TIME_TRAVEL_MODES:
        raise ValueError(f"不支持的时空旅行模式: {value}（仅支持 original / lookback）")
    return mode


class TimeTravelBranchTarget(BranchTargetAdapter):
    """时空旅行分支目标（复用 persona_lab 独立隔离表、热会话与滚动工作记忆）。

    - original（原时空模式）：默认仅召回分支节点前的记忆、关闭当下实时近况/画像、使用节点历史时间，
      支持后续在实验配置中手动调整。
    - lookback（望后模式）：从历史节点展开新对话，默认保留当前人格与完整只读记忆。
    """

    target_type = "time_travel"

    def resolve_history_limit(
        self,
        persona_id: str,
        *,
        history_limit: int | None,
        config_overrides: dict[str, Any],
    ) -> int:
        if history_limit is not None:
            return clamp_history_limit(history_limit)
        ov = config_overrides or {}
        if ov.get("context_limit") is not None:
            return clamp_history_limit(ov.get("context_limit"))
        mode = normalize_time_travel_mode(ov.get("time_travel_mode"))
        if mode == "original":
            return clamp_history_limit(DEFAULT_TIME_TRAVEL_ORIGINAL_LIMIT)
        import persona_lab_adapters  # noqa: F401
        from persona_lab_core import get_persona_adapter

        formal = get_persona_adapter(persona_id).get_formal_config()
        return clamp_history_limit(formal.get("context_limit"), default=DEFAULT_HISTORY_LIMIT)

    async def create_target_from_snapshot(
        self,
        snapshot: BranchSnapshot,
        *,
        title: str = "",
        config_overrides: dict[str, Any] | None = None,
        trigger_reply: bool = False,
    ) -> dict[str, Any]:
        from datetime import datetime
        import persona_lab_adapters  # noqa: F401
        from persona_lab_core import (
            create_lab_window,
            get_lab_window,
            is_lab_generating,
            seed_lab_branch_snapshot_messages,
            trigger_lab_pending_reply_background,
        )

        overrides = dict(config_overrides or {})
        mode = normalize_time_travel_mode(overrides.get("time_travel_mode"))
        entered_at = time.time()
        overrides["time_travel_mode"] = mode
        overrides["scene_anchor_ts"] = float(snapshot.source_message_created_at)
        overrides["scene_entered_at"] = entered_at
        overrides["context_limit"] = snapshot.history_limit

        if mode == "original":
            overrides.setdefault("scene_time_mode", "branch_anchor")
            if "memory_recall_mode" not in overrides and "include_memory_recall" not in overrides:
                overrides["memory_recall_mode"] = "branch_cutoff"
            overrides.setdefault("include_live_context", False)
            overrides.setdefault("include_cross_messages", False)
            overrides.setdefault("include_system_capabilities", False)
            overrides.setdefault("disable_active_memory_search", False)
        else:
            overrides.setdefault("scene_time_mode", "current")
            if "memory_recall_mode" not in overrides and "include_memory_recall" not in overrides:
                overrides["memory_recall_mode"] = "all"
            overrides.setdefault("include_live_context", True)
            overrides.setdefault("include_cross_messages", False)
            overrides.setdefault("include_system_capabilities", False)
            overrides.setdefault("disable_active_memory_search", False)

        mode_label = "原时空" if mode == "original" else "望后模式"
        anchor_date = datetime.fromtimestamp(float(snapshot.source_message_created_at)).strftime("%Y-%m-%d")

        branch_meta = snapshot.to_branch_meta()
        branch_meta["memory_note"] = (
            "原时空模式：默认仅召回分支节点前的记忆并关闭当下实时近况，使用节点历史时间（可在实验配置中手动调整）。"
            if mode == "original"
            else "望后模式：从历史节点展开新对话，保留当前人格与完整只读记忆；本窗口聊天与正式记忆库隔离。"
        )
        branch_meta["time_travel"] = {
            "mode": mode,
            "mode_label": mode_label,
            "anchor_ts": float(snapshot.source_message_created_at),
            "anchor_date": anchor_date,
            "entered_at": entered_at,
            "persona_inherited_current": str(overrides.get("persona_mode") or "inherit").strip().lower() == "inherit",
            "reflow": {
                "status": "none",
                "memory_ids": [],
                "reflowed_at": None,
            },
        }

        default_title = (title or "").strip()
        if not default_title:
            default_title = f"时空 · {mode_label} · {anchor_date}"[:90]

        window = await create_lab_window(
            snapshot.persona_id,
            title=default_title,
            config_overrides=overrides,
            branch_meta=branch_meta,
        )
        await seed_lab_branch_snapshot_messages(
            window["id"],
            [m.to_dict() for m in snapshot.messages],
        )

        needs_initial_reply = snapshot.source_message_role == "user"
        reply_started = False
        if needs_initial_reply and trigger_reply:
            reply_started = trigger_lab_pending_reply_background(window["id"])

        refreshed = await get_lab_window(window["id"]) or window
        refreshed["is_generating"] = is_lab_generating(refreshed["id"]) or reply_started
        return {
            "target_type": self.target_type,
            "time_travel_mode": mode,
            "window": refreshed,
            "branch_meta": branch_meta,
            "needs_initial_reply": needs_initial_reply,
            "reply_started": reply_started,
            "supported_targets": list_branch_targets(),
        }


register_branch_target(TimeTravelBranchTarget())


async def create_chat_branch(
    persona_id: str,
    source_window_id: str,
    source_message_id: str,
    *,
    target_type: str = "persona_lab",
    title: str = "",
    history_limit: int | None = None,
    config_overrides: dict[str, Any] | None = None,
    trigger_reply: bool = False,
) -> dict[str, Any]:
    """统一分支创建入口：抽取正式私聊截断快照并交由目标适配器建窗。"""
    pid = _normalize_persona_id(persona_id)
    target = get_branch_target(target_type)
    overrides = dict(config_overrides or {})
    effective_limit = target.resolve_history_limit(
        pid,
        history_limit=history_limit,
        config_overrides=overrides,
    )
    snapshot = await extract_branch_snapshot(
        pid,
        source_window_id,
        source_message_id,
        history_limit=effective_limit,
    )
    return await target.create_target_from_snapshot(
        snapshot,
        title=title,
        config_overrides=overrides,
        trigger_reply=trigger_reply,
    )
