"""现役 AionsHome 宿主适配器（唯一耦合现役小家模块的薄边界层）。

职责：
- 复用 chat_branching（7d662a9）实现「重访旧日」（保存真正不可变快照）与时间分层「随机回忆」，
  并注册 target_type="future_letter"。
- 复用 persona_lab_core / persona_lab_adapters 只读获取正常人格基线、配置哈希与模型能力
  （不耦合 persona_lab_* 数据表）。
- 复用 system_logs.private_model_call() + ai_providers.stream_ai() 实现零日志、零热会话、
  严格区分“请求模型”与“供应商实际确认模型”的锁定调用。
- 复用 active_memory_search / rooms / life_diary 以及可选的《河》（routes/river.py + river_navigation.py）
  提供受角色权限约束的只读探索与完整原文展开能力。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import resident_scenes as scenes
import residents
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import aiosqlite

import config
from ai_providers import CLI_STATUS_PREFIX, StreamActivity, stream_ai
from chat_branching import (
    BranchSnapshot,
    BranchTargetAdapter,
    extract_branch_snapshot,
    register_branch_target,
)
from config import MODELS, is_model_deprecated, load_worldbook, resolve_model_key
from context_blocks import build_persona_prefix
from context_builder import fetch_merged_timeline, render_merged_timeline
from database import get_db
from private_messages import insert_private_message
from room_messages import insert_room_message
from system_logs import is_private_model_call, private_model_call

from .campaign import WritingCampaignManager
from .domain import LetterError, format_sealed_notice_text
from .manifest import BranchExcerpt, ModelInvocationResult
from .session_runner import ModelLockError
from .store import FutureLettersStore

_META_TAG_RE = re.compile(r"<meta\b[^>]*>[\s\S]*?</meta\s*>", re.IGNORECASE)


def _clean_chat_text(raw_content: str, *, role: str = "", attachments: Any = None) -> str:
    text = str(raw_content or "")
    if role in ("assistant", "aion", "connor"):
        text = _META_TAG_RE.sub("", text).strip()
    if attachments:
        try:
            from river_digest import _extract_media_transcript

            merged = _extract_media_transcript({"role": role, "content": text, "attachments": attachments})
            if merged:
                text = merged
        except Exception:
            pass
    return text.strip()


def _format_local_ts(ts: float | None) -> str:
    if not ts or float(ts) <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _models_match(requested_model_id: str, response_model: str) -> bool:
    """判断供应商返回的模型标识是否与请求模型一致（兼容日期快照/区域路径后缀，拒绝不同模型族）。"""
    req = str(requested_model_id or "").strip().lower()
    resp = str(response_model or "").strip().lower()
    if not req or not resp:
        return False
    # 剥离 Vertex/OpenRouter 风格的路径前缀（如 publishers/google/models/gemini-x 或 models/gemini-x）
    req_tail = req.rsplit("/", 1)[-1]
    resp_tail = resp.rsplit("/", 1)[-1]
    if resp_tail == req_tail:
        return True
    # 允许供应商追加快照版本号后缀（例如 gpt-5.6-sol -> gpt-5.6-sol-2026-10-01）
    if resp_tail.startswith(req_tail + "-") or resp_tail.startswith(req_tail + "@"):
        return True
    return False


def _compute_persona_config_sha256(system_messages: list[dict[str, Any]], *, base_instructions: str = "") -> str:
    h = hashlib.sha256()
    for m in system_messages:
        h.update(str(m.get("role") or "").encode("utf-8"))
        h.update(b"\x1f")
        h.update(str(m.get("content") or "").encode("utf-8"))
        h.update(b"\x1e")
    if base_instructions:
        h.update(b"base:")
        h.update(base_instructions.encode("utf-8"))
    return h.hexdigest()[:16]


class AionsHomeFutureLettersHost:
    """现役 AionsHome 的 FutureLettersHostAdapter 实现。"""

    def get_data_dir(self) -> Path:
        return Path(config.DATA_DIR)

    def _worldbook(self) -> dict[str, Any]:
        try:
            return dict(load_worldbook() or {})
        except Exception:
            return {}

    def _has_river_chapters_sync(self) -> bool:
        """快速只读探测当前库是否存在可阅读的《河》章节（缺表返回 False，不强依赖《河》）。"""
        try:
            db_path = Path(config.DB_PATH)
            if not db_path.is_file():
                return False
            con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=3)
            try:
                has_tbl = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='river_chapters' LIMIT 1"
                ).fetchone()
                if not has_tbl:
                    return False
                has_row = con.execute(
                    "SELECT 1 FROM river_chapters WHERE status <> 'archived' LIMIT 1"
                ).fetchone()
                return has_row is not None
            finally:
                con.close()
        except Exception:
            return False

    def list_actors(self) -> list[dict[str, Any]]:
        import persona_lab_adapters  # noqa: F401
        from persona_lab_core import get_persona_adapter

        wb = self._worldbook()
        user_name = str(wb.get("user_name") or "我").strip() or "我"
        actors: list[dict[str, Any]] = [
            {
                "id": "user",
                "display_name": user_name,
                "role": "human",
                "can_ai_write": False,
                "default_model_key": "",
            }
        ]
        for pid in ("aion", "connor"):
            try:
                adapter = get_persona_adapter(pid)
                formal = adapter.get_formal_config()
                actors.append({
                    "id": pid,
                    "display_name": adapter.get_display_name(),
                    "role": "persona",
                    "can_ai_write": True,
                    "default_model_key": str(formal.get("model_key") or ""),
                })
            except Exception:
                continue
        return actors

    def get_actor_display_name(self, actor_id: str) -> str:
        aid = str(actor_id or "").strip().lower()
        if aid == "all":
            return "未来的大家"
        for item in self.list_actors():
            if item["id"] == aid:
                return str(item["display_name"])
        return actor_id

    def list_available_models(self) -> list[dict[str, Any]]:
        from persona_lab_core import list_lab_models

        return [m for m in list_lab_models() if m.get("allowed_in_lab")]

    def validate_locked_model(self, model_key: str) -> dict[str, Any]:
        """严格校验锁定模型：绝不回退到无关默认模型，停用或未审计线路直接拒绝。"""
        from persona_lab_core import get_model_lab_capabilities

        raw = str(model_key or "").strip()
        if not raw:
            raise ValueError("必须明确指定锁定模型")
        caps = get_model_lab_capabilities(raw)
        if not caps.get("allowed_in_lab"):
            raise ValueError(caps.get("disabled_reason") or f"模型 {raw} 不允许用于隔离写信")
        resolved = str(caps.get("resolved_key") or caps.get("model_key") or raw)
        if resolved not in MODELS:
            raise ValueError(f"模型 {raw} 不存在于当前模型表")
        if is_model_deprecated(resolved):
            raise ValueError(f"模型 {resolved} 已停用")
        if resolve_model_key(resolved) != resolved:
            raise ValueError(f"模型 {resolved} 解析结果漂移，已拒绝调用")
        return {
            "model_key": resolved,
            "name": str(caps.get("name") or resolved),
            "provider": str(caps.get("provider") or ""),
            "model_id": str(caps.get("model_id") or ""),
            "supports": dict(caps.get("supports") or {}),
        }

    def get_persona_context_baseline(
        self,
        actor_id: str,
        *,
        mode: str,
        model_key: str,
    ) -> dict[str, Any]:
        import persona_lab_adapters  # noqa: F401
        from config import load_codex_custom_instructions
        from persona_lab_core import get_persona_adapter

        pid = str(actor_id or "").strip().lower()
        adapter = get_persona_adapter(pid)
        formal = adapter.get_formal_config()
        wb = self._worldbook()
        ai_name = adapter.get_display_name()
        user_name = str(wb.get("user_name") or "用户").strip() or "用户"
        persona_text = str(formal.get("persona_text") or "")
        base_instructions = str(formal.get("base_instructions") or "")

        if pid == "aion":
            system_messages = build_persona_prefix(
                wb,
                persona_title=f"[系统设定 - {ai_name}人设]",
                user_title=f"[系统设定 - {user_name}信息]",
                codex_instructions=load_codex_custom_instructions(),
                persona_text=persona_text,
            )
            persona_source = "worldbook:ai_persona"
        else:
            system_messages = build_persona_prefix(
                wb,
                persona_title=f"[系统设定 - {ai_name}人设]",
                user_title=f"[系统设定 - {user_name}信息]",
                persona_text=persona_text,
                include_system_prompt=False,
            )
            persona_source = f"chatroom:{pid}_persona"

        # 补充正常聊天中使用的稳定世界背景条目（仅限稳定设定，不注入近期动态或日常聊天工具指令）
        worldbook_entries = wb.get("entries") or wb.get("world_info") or []
        if isinstance(worldbook_entries, list) and worldbook_entries:
            bg_lines = []
            for item in worldbook_entries:
                if not isinstance(item, dict):
                    continue
                if item.get("enabled") is False:
                    continue
                title = str(item.get("title") or item.get("name") or "").strip()
                content = str(item.get("content") or "").strip()
                if content:
                    bg_lines.append(f"- {title}：{content}" if title else f"- {content}")
            if bg_lines:
                system_messages.append({
                    "role": "system",
                    "content": "[世界背景设定]\n" + "\n".join(bg_lines),
                })

        persona_sha = _compute_persona_config_sha256(system_messages, base_instructions=base_instructions)
        river_available = pid == "aion" and self._has_river_chapters_sync()

        return {
            "actor_id": pid,
            "display_name": ai_name,
            "persona_source": f"{persona_source}#sha256:{persona_sha}",
            "persona_config_sha256": persona_sha,
            "system_messages": system_messages,
            "formal_model_key": str(formal.get("model_key") or ""),
            "mode": mode,
            "model_key": model_key,
            "river_available": river_available,
        }

    async def get_present_context_excerpt(self, actor_id: str, *, limit: int = 50) -> str:
        """仅用于「当下随笔」：按较宽裕的预算保留完整近期消息，不激进截断。"""
        pid = str(actor_id or "").strip().lower()
        if pid not in ("aion", "connor"):
            return ""
        effective_limit = max(4, min(50, int(limit or 50)))
        merged = await fetch_merged_timeline(
            pid,
            effective_limit,
            include_group=True,
            include_peer_dm=False,
        )
        if not merged:
            return ""
        rendered = render_merged_timeline(
            merged,
            pid,
            include_image_attachments=False,
            include_note=False,
        )
        lines: list[str] = []
        for item in rendered[-effective_limit:]:
            sender = item.get("_timeline_sender") or item.get("role") or ""
            text = _clean_chat_text(str(item.get("content") or ""), role=sender)
            if text:
                if len(text) > 2500:
                    text = text[:2500] + f"……（单条超长已截断，原长 {len(text)} 字）"
                lines.append(f"- [{sender}] {text}")
        return "\n".join(lines)

    async def extract_branch_excerpt(
        self,
        actor_id: str,
        source_window_id: str,
        source_message_id: str,
        *,
        history_limit: int = 30,
    ) -> BranchExcerpt:
        snap = await extract_branch_snapshot(
            actor_id,
            source_window_id,
            source_message_id,
            history_limit=history_limit,
        )
        return _snapshot_to_excerpt(snap)

    async def sample_random_memory_excerpt(
        self,
        actor_id: str,
        *,
        exclude_window_ids: set[str] | None = None,
        history_limit: int = 24,
    ) -> BranchExcerpt | None:
        """跨时间分层均匀随机抽样（先均匀抽年月桶，再抽窗口与锚点），避免偏向近期或高频日期。"""
        pid = str(actor_id or "").strip().lower()
        if pid not in ("aion", "connor"):
            return None
        excluded = set(exclude_window_ids or set())

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            if pid == "aion":
                cur = await db.execute(
                    """
                    SELECT m.conv_id AS window_id, m.id AS message_id, m.created_at
                    FROM messages m
                    JOIN conversations c ON c.id = m.conv_id
                    WHERE m.role IN ('user', 'assistant') AND length(trim(COALESCE(m.content, ''))) > 0
                    """
                )
            else:
                # 只抽本人在场的单聊（单聊房型里还有别的居民的单聊）。
                cur = await db.execute(
                    f"""
                    SELECT m.room_id AS window_id, m.id AS message_id, m.created_at
                    FROM chatroom_messages m
                    JOIN chatroom_rooms r ON r.id = m.room_id
                    WHERE {scenes.history_filter(pid, scenes.DIRECT)}
                      AND m.sender IN ('user', 'connor')
                      AND length(trim(COALESCE(m.content, ''))) > 0
                    """
                )
            rows = await cur.fetchall()

        if not rows:
            return None

        buckets: dict[str, dict[str, list[str]]] = {}
        for r in rows:
            ts = float(r["created_at"] or 0.0)
            month_key = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m") if ts > 0 else "unknown"
            wid = str(r["window_id"])
            mid = str(r["message_id"])
            buckets.setdefault(month_key, {}).setdefault(wid, []).append(mid)

        preferred_months = [
            mk for mk, wmap in buckets.items() if any(wid not in excluded for wid in wmap)
        ]
        month_pool = preferred_months or list(buckets.keys())
        chosen_month = month_pool[secrets.randbelow(len(month_pool))]
        win_map = buckets[chosen_month]
        preferred_wins = [wid for wid in win_map if wid not in excluded]
        win_pool = preferred_wins or list(win_map.keys())
        chosen_win = win_pool[secrets.randbelow(len(win_pool))]
        msg_ids = win_map[chosen_win]
        chosen_msg = msg_ids[secrets.randbelow(len(msg_ids))]

        snap = await extract_branch_snapshot(
            pid,
            chosen_win,
            chosen_msg,
            history_limit=history_limit,
        )
        return _snapshot_to_excerpt(snap)

    # ── 通用只读原文展开（private:ID / chatroom:ID / memory:ID） ──
    async def _expand_single_chat_source(
        self,
        db: aiosqlite.Connection,
        *,
        actor_id: str,
        kind: str,
        msg_id: str,
        before_n: int = 5,
        after_n: int = 5,
    ) -> dict[str, Any]:
        before_n = max(0, min(20, int(before_n)))
        after_n = max(0, min(20, int(after_n)))
        ref = f"{kind}:{msg_id}"

        if kind == "private":
            if actor_id != "aion":
                return {"ok": False, "ref": ref, "status": "forbidden", "available": False, "reason": "无权读取主私聊原文"}
            anchor = await (await db.execute(
                """
                SELECT m.rowid AS _rowid, m.id, m.conv_id AS window_id, m.role AS sender,
                       m.content, m.attachments, m.created_at, COALESCE(c.title, '') AS window_title
                FROM messages m
                LEFT JOIN conversations c ON c.id = m.conv_id
                WHERE m.id = ? AND m.role IN ('user', 'assistant')
                """,
                (msg_id,),
            )).fetchone()
            if not anchor:
                return {"ok": False, "ref": ref, "status": "not_found", "available": False, "reason": "未在私聊库中找到该消息 ID"}
            prev_rows = list(reversed(await (await db.execute(
                """
                SELECT rowid AS _rowid, id, conv_id AS window_id, role AS sender, content, attachments, created_at
                FROM messages
                WHERE conv_id = ? AND role IN ('user', 'assistant')
                  AND (created_at < ? OR (created_at = ? AND rowid < ?))
                ORDER BY created_at DESC, rowid DESC LIMIT ?
                """,
                (anchor["window_id"], anchor["created_at"], anchor["created_at"], anchor["_rowid"], before_n),
            )).fetchall())) if before_n > 0 else []
            next_rows = list(await (await db.execute(
                """
                SELECT rowid AS _rowid, id, conv_id AS window_id, role AS sender, content, attachments, created_at
                FROM messages
                WHERE conv_id = ? AND role IN ('user', 'assistant')
                  AND (created_at > ? OR (created_at = ? AND rowid > ?))
                ORDER BY created_at ASC, rowid ASC LIMIT ?
                """,
                (anchor["window_id"], anchor["created_at"], anchor["created_at"], anchor["_rowid"], after_n),
            )).fetchall()) if after_n > 0 else []
        elif kind == "chatroom":
            anchor = await (await db.execute(
                """
                SELECT m.rowid AS _rowid, m.id, m.room_id AS window_id, m.sender,
                       m.content, m.attachments, m.created_at,
                       COALESCE(r.title, '') AS window_title, COALESCE(r.type, '') AS room_type
                FROM chatroom_messages m
                LEFT JOIN chatroom_rooms r ON r.id = m.room_id
                WHERE m.id = ?
                """,
                (msg_id,),
            )).fetchone()
            if not anchor:
                return {"ok": False, "ref": ref, "status": "not_found", "available": False, "reason": "未在聊天室库中找到该消息 ID"}
            # 角色权限隔离：岚只读自己在场的群聊，Lumi 可读自己在场的群聊和自己的 1v1；单聊与群聊在场均以成员表为准。
            if anchor["room_type"] == scenes.DIRECT and not await scenes.owns_direct(db, anchor["window_id"], actor_id):
                return {"ok": False, "ref": ref, "status": "forbidden", "available": False, "reason": "无权读取他人私聊窗口"}
            member_clause = ""
            if await scenes.has_members(db):
                member_clause = f" AND {scenes.history_filter(actor_id)}"
                visible_anchor = await (await db.execute(
                    "SELECT 1 FROM chatroom_messages m JOIN chatroom_rooms r ON r.id = m.room_id "
                    f"WHERE m.id = ?{member_clause}",
                    (msg_id,),
                )).fetchone()
                if not visible_anchor:
                    return {"ok": False, "ref": ref, "status": "forbidden", "available": False, "reason": "无权读取不在场期间的聊天室消息"}
            prev_rows = list(reversed(await (await db.execute(
                f"""
                SELECT m.rowid AS _rowid, m.id, m.room_id AS window_id, m.sender, m.content, m.attachments, m.created_at
                FROM chatroom_messages m
                JOIN chatroom_rooms r ON r.id = m.room_id
                WHERE m.room_id = ? AND m.sender IN ('user', 'aion', 'connor'){member_clause}
                  AND (m.created_at < ? OR (m.created_at = ? AND m.rowid < ?))
                ORDER BY m.created_at DESC, m.rowid DESC LIMIT ?
                """,
                (anchor["window_id"], anchor["created_at"], anchor["created_at"], anchor["_rowid"], before_n),
            )).fetchall())) if before_n > 0 else []
            next_rows = list(await (await db.execute(
                f"""
                SELECT m.rowid AS _rowid, m.id, m.room_id AS window_id, m.sender, m.content, m.attachments, m.created_at
                FROM chatroom_messages m
                JOIN chatroom_rooms r ON r.id = m.room_id
                WHERE m.room_id = ? AND m.sender IN ('user', 'aion', 'connor'){member_clause}
                  AND (m.created_at > ? OR (m.created_at = ? AND m.rowid > ?))
                ORDER BY m.created_at ASC, m.rowid ASC LIMIT ?
                """,
                (anchor["window_id"], anchor["created_at"], anchor["created_at"], anchor["_rowid"], after_n),
            )).fetchall()) if after_n > 0 else []
        else:
            return {"ok": False, "ref": ref, "status": "unsupported", "available": False, "reason": f"不支持的来源类型：{kind}"}

        ordered = [*prev_rows, anchor, *next_rows]
        messages = [
            {
                "source_id": f"{kind}:{r['id']}",
                "sender": r["sender"],
                "time": _format_local_ts(r["created_at"]),
                "content": _clean_chat_text(r["content"], role=str(r["sender"] or ""), attachments=r["attachments"]),
                "is_anchor": str(r["id"]) == str(anchor["id"]),
            }
            for r in ordered
        ]
        return {
            "ok": True,
            "ref": ref,
            "status": "resolved",
            "available": True,
            "kind": kind,
            "window_id": anchor["window_id"],
            "window_title": anchor["window_title"] or ("私聊" if kind == "private" else "聊天室"),
            "messages": messages,
        }

    async def _expand_memory_source(
        self,
        db: aiosqlite.Connection,
        *,
        actor_id: str,
        mem_id: str,
        before_n: int = 3,
        after_n: int = 3,
    ) -> dict[str, Any]:
        table = "memories" if actor_id == "aion" else "chatroom_memories"
        has_tbl = await (await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        )).fetchone()
        if not has_tbl:
            return {"ok": False, "id": mem_id, "status": "not_found", "available": False}

        if table == "memories":
            row = await (await db.execute(
                "SELECT id, content, type, created_at, archive_state, source_conv, source_msg_id, source_start_ts, source_end_ts "
                "FROM memories WHERE id = ?",
                (mem_id,),
            )).fetchone()
        else:
            row = await (await db.execute(
                "SELECT id, content, scope AS type, created_at, archive_state, source_room AS source_conv, source_msg_id, source_start_ts, source_end_ts "
                "FROM chatroom_memories WHERE id = ? AND scope = 'connor'",
                (mem_id,),
            )).fetchone()
        if not row:
            return {"ok": False, "id": mem_id, "status": "not_found", "available": False, "reason": "未找到该记忆记录"}

        d = dict(row)
        resolved_segments: list[dict[str, Any]] = []
        raw_src_ids: list[str] = []
        raw_mid = str(d.get("source_msg_id") or "").strip()
        if raw_mid:
            if raw_mid.startswith(("private:", "chatroom:")):
                raw_src_ids.append(raw_mid)
            else:
                prefix = "chatroom" if (table == "chatroom_memories" or str(d.get("source_conv") or "").startswith("chatroom:")) else "private"
                raw_src_ids.append(f"{prefix}:{raw_mid}")
        else:
            try:
                from memory import _resolve_lineage_source_groups

                exact_ids, _approx = await _resolve_lineage_source_groups(
                    "main" if table == "memories" else "connor", d, get_db
                )
                raw_src_ids.extend(exact_ids[:6])
            except Exception:
                pass

        for sid in raw_src_ids[:4]:
            if ":" in sid:
                k, mid = sid.split(":", 1)
                seg = await self._expand_single_chat_source(
                    db, actor_id=actor_id, kind=k, msg_id=mid, before_n=before_n, after_n=after_n
                )
                resolved_segments.append(seg)

        return {
            "ok": True,
            "id": d["id"],
            "status": "resolved",
            "available": True,
            "content": str(d.get("content") or ""),
            "type": str(d.get("type") or ""),
            "archive_state": str(d.get("archive_state") or "active"),
            "created_at": _format_local_ts(d.get("created_at")),
            "source_start": _format_local_ts(d.get("source_start_ts")),
            "source_end": _format_local_ts(d.get("source_end_ts")),
            "source_segments": resolved_segments,
        }

    # ── 《河》可选只读探索实现（仅 actor == "aion" 且存在 river_chapters 时可用） ──
    async def _river_list_catalog(self, args: dict[str, Any]) -> dict[str, Any]:
        from river_navigation import merge_navigation_additions, read_local_navigation

        vol_filter = str(args.get("volume") or "").strip().lower()
        theme_filter = str(args.get("theme") or "").strip().lower()
        query = str(args.get("query") or "").strip().lower()

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            has_tbl = await (await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='river_chapters' LIMIT 1"
            )).fetchone()
            if not has_tbl:
                return {"ok": False, "error": "当前环境没有《河》数据表"}

            rows = await (await db.execute(
                """
                SELECT id, source_key, title, subtitle, period_label, status,
                       length(trim(COALESCE(reflection, ''))) > 0 AS has_reflection,
                       source_refs, memory_ids, sort_order, created_at
                FROM river_chapters
                WHERE status <> 'archived'
                ORDER BY sort_order ASC, created_at ASC, id ASC
                """
            )).fetchall()

            try:
                base_nav = await read_local_navigation()
                has_add = await (await db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='river_navigation_additions' LIMIT 1"
                )).fetchone()
                nav = await merge_navigation_additions(db, base_nav) if has_add else base_nav
            except Exception:
                nav = {"volumes": [], "themes": []}

        chapters_by_key: dict[str, dict[str, Any]] = {}
        all_chapters: list[dict[str, Any]] = []
        for r in rows:
            try:
                refs = json.loads(r["source_refs"] or "[]")
            except Exception:
                refs = []
            try:
                mids = json.loads(r["memory_ids"] or "[]")
            except Exception:
                mids = []
            item = {
                "id": r["id"],
                "source_key": r["source_key"] or "",
                "title": r["title"],
                "subtitle": r["subtitle"] or "",
                "period_label": r["period_label"] or "",
                "status": r["status"],
                "has_reflection": bool(r["has_reflection"]),
                "source_ref_count": len(refs) if isinstance(refs, list) else 0,
                "memory_id_count": len(mids) if isinstance(mids, list) else 0,
            }
            if query:
                hay = f"{item['title']} {item['subtitle']} {item['period_label']} {item['source_key']}".lower()
                if query not in hay:
                    continue
            all_chapters.append(item)
            if item["source_key"]:
                chapters_by_key[item["source_key"].upper()] = item

        used_ids: set[str] = set()
        volumes_out: list[dict[str, Any]] = []
        for v in nav.get("volumes") or []:
            v_title = str(v.get("title") or "")
            if vol_filter and vol_filter not in v_title.lower():
                continue
            v_chapters = []
            for k in v.get("keys") or []:
                ch = chapters_by_key.get(str(k).upper())
                if ch:
                    v_chapters.append(ch)
                    used_ids.add(ch["id"])
            if v_chapters or not query:
                volumes_out.append({"title": v_title, "chapters": v_chapters})

        unfiled = [ch for ch in all_chapters if ch["id"] not in used_ids]
        if unfiled and (not vol_filter or "未编入卷" in vol_filter):
            volumes_out.append({"title": "未编入卷", "chapters": unfiled})

        themes_out: list[dict[str, Any]] = []
        for t in nav.get("themes") or []:
            t_title = str(t.get("title") or "")
            if theme_filter and theme_filter not in t_title.lower():
                continue
            entries = []
            for e in t.get("entries") or []:
                k = str(e.get("key") or "").upper()
                ch = chapters_by_key.get(k)
                if ch:
                    entries.append({
                        "chapter_id": ch["id"],
                        "source_key": ch["source_key"],
                        "title": ch["title"],
                        "period_label": ch["period_label"],
                    })
                elif not query:
                    entries.append({"chapter_id": "", "source_key": k, "title": str(e.get("title") or ""), "available": False})
            if entries:
                themes_out.append({"title": t_title, "entries": entries})

        return {
            "ok": True,
            "total_chapters": len(all_chapters),
            "volumes": volumes_out,
            "echo_themes": themes_out,
            "tip": "你可以调用 river_read_chapter（可设 include_narrative=false 跳过已提炼正文直奔原文引用）或 river_expand_sources 展开真实历史聊天。",
        }

    async def _find_river_chapter(self, db: aiosqlite.Connection, args: dict[str, Any]) -> dict[str, Any] | None:
        from routes.river import SELECT_CHAPTER, _decode

        chapter_id = str(args.get("chapter_id") or "").strip()
        source_key = str(args.get("source_key") or "").strip()
        row = None
        if chapter_id:
            row = await (await db.execute(
                f"SELECT {SELECT_CHAPTER} FROM river_chapters WHERE id = ? AND status <> 'archived'",
                (chapter_id,),
            )).fetchone()
        elif source_key:
            row = await (await db.execute(
                f"SELECT {SELECT_CHAPTER} FROM river_chapters WHERE UPPER(source_key) = UPPER(?) AND status <> 'archived'",
                (source_key,),
            )).fetchone()
        return _decode(row) if row else None

    async def _river_read_chapter(self, args: dict[str, Any]) -> dict[str, Any]:
        from river_navigation import merge_navigation_additions, read_local_navigation
        from routes.river import _linked_memories, _resolve_source_links

        include_narrative = bool(args.get("include_narrative", True))
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            has_tbl = await (await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='river_chapters' LIMIT 1"
            )).fetchone()
            if not has_tbl:
                return {"ok": False, "error": "当前环境没有《河》数据表"}
            ch = await self._find_river_chapter(db, args)
            if not ch:
                return {"ok": False, "error": "未找到对应的《河》章节（请传入有效的 chapter_id 或 source_key）"}
            source_links = await _resolve_source_links(db, ch.get("source_refs") or [])
            linked_memories = await _linked_memories(db, ch.get("memory_ids") or [])
            # 找出该章所在的回声主题，方便沿回声索引继续探索
            related_echoes: list[dict[str, Any]] = []
            skey = str(ch.get("source_key") or "").upper()
            if skey:
                try:
                    base_nav = await read_local_navigation()
                    has_add = await (await db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='river_navigation_additions' LIMIT 1"
                    )).fetchone()
                    nav = await merge_navigation_additions(db, base_nav) if has_add else base_nav
                    for theme in nav.get("themes") or []:
                        keys = [str(e.get("key") or "").upper() for e in theme.get("entries") or []]
                        if skey in keys:
                            related_echoes.append({
                                "theme": theme["title"],
                                "peers": [
                                    {"source_key": e["key"], "title": e["title"]}
                                    for e in theme.get("entries") or []
                                    if str(e.get("key") or "").upper() != skey
                                ],
                            })
                except Exception:
                    pass

        out: dict[str, Any] = {
            "ok": True,
            "id": ch["id"],
            "source_key": ch["source_key"],
            "title": ch["title"],
            "subtitle": ch["subtitle"],
            "period_label": ch["period_label"],
            "status": ch["status"],
            "include_narrative": include_narrative,
            "source_refs": ch.get("source_refs") or [],
            "source_links": source_links,
            "memory_ids": ch.get("memory_ids") or [],
            "linked_memories": linked_memories,
            "related_echoes": related_echoes,
        }
        if include_narrative:
            out["content"] = ch["content"]
            out["reflection"] = ch["reflection"]
        else:
            out["narrative_skipped_note"] = "已按要求跳过叙事正文与「后来」，请使用 river_expand_sources 直接阅读真实聊天原文。"
        return out

    async def _river_expand_sources(self, args: dict[str, Any]) -> dict[str, Any]:
        """展开《河》章节的 source_refs 与 memory_ids：
        - 跨窗口、不连续时间段、「后来」补充追加的引用各自按窗口与时间簇分段，保留完整原文及前后文；
        - 早期 RAW 手稿引用或已丢失消息 ID 如实标为 unresolved，绝不编造、绝不静默替换。
        """
        before_n = max(0, min(20, int(args.get("before_n", 4))))
        after_n = max(0, min(20, int(args.get("after_n", 4))))
        max_chars = max(2000, min(40_000, int(args.get("max_chars", 16_000))))

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            refs: list[str] = []
            mem_ids: list[str] = []
            chapter_meta: dict[str, Any] = {}

            if args.get("chapter_id") or args.get("source_key"):
                has_tbl = await (await db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='river_chapters' LIMIT 1"
                )).fetchone()
                if not has_tbl:
                    return {"ok": False, "error": "当前环境没有《河》数据表"}
                ch = await self._find_river_chapter(db, args)
                if not ch:
                    return {"ok": False, "error": "未找到对应的《河》章节"}
                refs = list(ch.get("source_refs") or [])
                mem_ids = list(ch.get("memory_ids") or [])
                chapter_meta = {
                    "chapter_id": ch["id"],
                    "source_key": ch["source_key"],
                    "title": ch["title"],
                    "period_label": ch["period_label"],
                }
            if isinstance(args.get("refs"), list):
                refs = [str(x).strip() for x in args["refs"] if str(x).strip()]
            if isinstance(args.get("memory_ids"), list):
                mem_ids = [str(x).strip() for x in args["memory_ids"] if str(x).strip()]

            # 1. 分类解析 source_refs
            anchors_by_window: dict[tuple[str, str], dict[str, Any]] = {}
            unresolved_refs: list[dict[str, Any]] = []

            for raw_ref in refs:
                ref = str(raw_ref or "").strip()
                if not ref:
                    continue
                if ref.startswith("private:") and len(ref) > len("private:"):
                    mid = ref.split(":", 1)[1]
                    row = await (await db.execute(
                        """
                        SELECT m.rowid AS _rowid, m.id, m.conv_id AS window_id, m.role AS sender,
                               m.content, m.attachments, m.created_at, COALESCE(c.title, '') AS window_title
                        FROM messages m
                        LEFT JOIN conversations c ON c.id = m.conv_id
                        WHERE m.id = ? AND m.role IN ('user', 'assistant')
                        """,
                        (mid,),
                    )).fetchone()
                    if not row:
                        unresolved_refs.append({
                            "ref": ref,
                            "status": "not_found",
                            "available": False,
                            "reason": "该私聊消息 ID 在当前聊天库中未找到（可能早于入库或已清理）",
                        })
                        continue
                    key = ("private", str(row["window_id"]))
                    grp = anchors_by_window.setdefault(
                        key,
                        {"kind": "private", "window_id": str(row["window_id"]), "window_title": row["window_title"] or "私聊", "anchors": []},
                    )
                    grp["anchors"].append(dict(row))
                elif ref.startswith("chatroom:") and len(ref) > len("chatroom:"):
                    mid = ref.split(":", 1)[1]
                    row = await (await db.execute(
                        """
                        SELECT m.rowid AS _rowid, m.id, m.room_id AS window_id, m.sender,
                               m.content, m.attachments, m.created_at,
                               COALESCE(r.title, '') AS window_title, COALESCE(r.type, '') AS room_type
                        FROM chatroom_messages m
                        LEFT JOIN chatroom_rooms r ON r.id = m.room_id
                        WHERE m.id = ?
                        """,
                        (mid,),
                    )).fetchone()
                    if not row:
                        unresolved_refs.append({
                            "ref": ref,
                            "status": "not_found",
                            "available": False,
                            "reason": "该群聊消息 ID 在当前聊天库中未找到",
                        })
                        continue
                    if row["room_type"] == "connor_1v1":
                        unresolved_refs.append({
                            "ref": ref,
                            "status": "forbidden",
                            "available": False,
                            "reason": "跳过他人 1v1 私聊窗口引用",
                        })
                        continue
                    if await scenes.has_members(db):
                        visible_row = await (await db.execute(
                            "SELECT 1 FROM chatroom_messages m JOIN chatroom_rooms r ON r.id = m.room_id "
                            f"WHERE m.id = ? AND {scenes.history_filter(residents.PRIMARY, scenes.GROUP)}",
                            (mid,),
                        )).fetchone()
                        if not visible_row:
                            unresolved_refs.append({
                                "ref": ref,
                                "status": "forbidden",
                                "available": False,
                                "reason": "无权读取不在场期间的群聊消息",
                            })
                            continue
                    key = ("chatroom", str(row["window_id"]))
                    grp = anchors_by_window.setdefault(
                        key,
                        {"kind": "chatroom", "window_id": str(row["window_id"]), "window_title": row["window_title"] or "群聊", "anchors": []},
                    )
                    grp["anchors"].append(dict(row))
                else:
                    # 早期 RAW 手稿或离线卡片备注引用，如实标注无直接消息 ID 映射
                    unresolved_refs.append({
                        "ref": ref,
                        "status": "unmapped_raw_ref",
                        "available": False,
                        "reason": "早期手稿/离线卡片文本引用，现役聊天库无直接消息 ID 映射，未做猜测替换",
                    })

            # 2. 按窗口 + 不连续时间簇分组展开前后文（合并同簇去重，跨窗口/跨时段独立分段）
            segments_out: list[dict[str, Any]] = []
            used_chars = 0
            truncated_segments = 0

            for grp in anchors_by_window.values():
                kind = grp["kind"]
                wid = grp["window_id"]
                anchors = sorted(grp["anchors"], key=lambda r: (float(r["created_at"] or 0), int(r["_rowid"])))
                # 按时间差 > 2 小时拆分为不连续时间簇
                clusters: list[list[dict[str, Any]]] = []
                for anc in anchors:
                    if not clusters:
                        clusters.append([anc])
                    else:
                        prev_ts = float(clusters[-1][-1]["created_at"] or 0)
                        cur_ts = float(anc["created_at"] or 0)
                        if abs(cur_ts - prev_ts) > 7200:
                            clusters.append([anc])
                        else:
                            clusters[-1].append(anc)

                for cluster in clusters:
                    anchor_ids = {str(a["id"]) for a in cluster}
                    first_a = cluster[0]
                    last_a = cluster[-1]
                    if kind == "private":
                        prev_rows = list(reversed(await (await db.execute(
                            """
                            SELECT rowid AS _rowid, id, role AS sender, content, attachments, created_at
                            FROM messages
                            WHERE conv_id = ? AND role IN ('user', 'assistant')
                              AND (created_at < ? OR (created_at = ? AND rowid < ?))
                            ORDER BY created_at DESC, rowid DESC LIMIT ?
                            """,
                            (wid, first_a["created_at"], first_a["created_at"], first_a["_rowid"], before_n),
                        )).fetchall())) if before_n > 0 else []
                        mid_rows = list(await (await db.execute(
                            """
                            SELECT rowid AS _rowid, id, role AS sender, content, attachments, created_at
                            FROM messages
                            WHERE conv_id = ? AND role IN ('user', 'assistant')
                              AND (created_at > ? OR (created_at = ? AND rowid >= ?))
                              AND (created_at < ? OR (created_at = ? AND rowid <= ?))
                            ORDER BY created_at ASC, rowid ASC
                            """,
                            (
                                wid,
                                first_a["created_at"], first_a["created_at"], first_a["_rowid"],
                                last_a["created_at"], last_a["created_at"], last_a["_rowid"],
                            ),
                        )).fetchall())
                        next_rows = list(await (await db.execute(
                            """
                            SELECT rowid AS _rowid, id, role AS sender, content, attachments, created_at
                            FROM messages
                            WHERE conv_id = ? AND role IN ('user', 'assistant')
                              AND (created_at > ? OR (created_at = ? AND rowid > ?))
                            ORDER BY created_at ASC, rowid ASC LIMIT ?
                            """,
                            (wid, last_a["created_at"], last_a["created_at"], last_a["_rowid"], after_n),
                        )).fetchall()) if after_n > 0 else []
                    else:
                        river_member_clause = (
                            f" AND {scenes.history_filter(residents.PRIMARY, scenes.GROUP)}"
                            if await scenes.has_members(db) else ""
                        )
                        prev_rows = list(reversed(await (await db.execute(
                            f"""
                            SELECT m.rowid AS _rowid, m.id, m.sender, m.content, m.attachments, m.created_at
                            FROM chatroom_messages m
                            JOIN chatroom_rooms r ON r.id = m.room_id
                            WHERE m.room_id = ? AND m.sender IN ('user', 'aion', 'connor'){river_member_clause}
                              AND (m.created_at < ? OR (m.created_at = ? AND m.rowid < ?))
                            ORDER BY m.created_at DESC, m.rowid DESC LIMIT ?
                            """,
                            (wid, first_a["created_at"], first_a["created_at"], first_a["_rowid"], before_n),
                        )).fetchall())) if before_n > 0 else []
                        mid_rows = list(await (await db.execute(
                            f"""
                            SELECT m.rowid AS _rowid, m.id, m.sender, m.content, m.attachments, m.created_at
                            FROM chatroom_messages m
                            JOIN chatroom_rooms r ON r.id = m.room_id
                            WHERE m.room_id = ? AND m.sender IN ('user', 'aion', 'connor'){river_member_clause}
                              AND (m.created_at > ? OR (m.created_at = ? AND m.rowid >= ?))
                              AND (m.created_at < ? OR (m.created_at = ? AND m.rowid <= ?))
                            ORDER BY m.created_at ASC, m.rowid ASC
                            """,
                            (
                                wid,
                                first_a["created_at"], first_a["created_at"], first_a["_rowid"],
                                last_a["created_at"], last_a["created_at"], last_a["_rowid"],
                            ),
                        )).fetchall())
                        next_rows = list(await (await db.execute(
                            f"""
                            SELECT m.rowid AS _rowid, m.id, m.sender, m.content, m.attachments, m.created_at
                            FROM chatroom_messages m
                            JOIN chatroom_rooms r ON r.id = m.room_id
                            WHERE m.room_id = ? AND m.sender IN ('user', 'aion', 'connor'){river_member_clause}
                              AND (m.created_at > ? OR (m.created_at = ? AND m.rowid > ?))
                            ORDER BY m.created_at ASC, m.rowid ASC LIMIT ?
                            """,
                            (wid, last_a["created_at"], last_a["created_at"], last_a["_rowid"], after_n),
                        )).fetchall()) if after_n > 0 else []

                    seen_ids: set[str] = set()
                    seg_msgs: list[dict[str, Any]] = []
                    for r in [*prev_rows, *mid_rows, *next_rows]:
                        rid = str(r["id"])
                        if rid in seen_ids:
                            continue
                        seen_ids.add(rid)
                        text = _clean_chat_text(r["content"], role=str(r["sender"] or ""), attachments=r["attachments"])
                        seg_msgs.append({
                            "source_id": f"{kind}:{rid}",
                            "sender": r["sender"],
                            "time": _format_local_ts(r["created_at"]),
                            "content": text,
                            "is_anchor": rid in anchor_ids,
                        })

                    seg_size = sum(len(m["content"]) + 60 for m in seg_msgs)
                    if used_chars + seg_size > max_chars and segments_out:
                        truncated_segments += 1
                        continue
                    used_chars += seg_size
                    segments_out.append({
                        "kind": kind,
                        "window_id": wid,
                        "window_title": grp["window_title"],
                        "time_start": seg_msgs[0]["time"] if seg_msgs else "",
                        "time_end": seg_msgs[-1]["time"] if seg_msgs else "",
                        "anchor_refs": [f"{kind}:{a['id']}" for a in cluster],
                        "messages": seg_msgs,
                    })

            # 3. 关联 memory_ids 溯源
            memories_out: list[dict[str, Any]] = []
            for mid in mem_ids[:12]:
                memories_out.append(
                    await self._expand_memory_source(db, actor_id="aion", mem_id=mid, before_n=2, after_n=2)
                )

        return {
            "ok": True,
            **chapter_meta,
            "resolved_segments": segments_out,
            "omitted_segments_by_budget": truncated_segments,
            "unresolved_refs": unresolved_refs,
            "memories": memories_out,
        }

    async def explore_readonly_tool(
        self,
        actor_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        pid = str(actor_id or "").strip().lower()
        args = arguments if isinstance(arguments, dict) else {}

        if tool_name == "search_memory":
            from active_memory_search import MemorySearchRequest, search_actor_memories

            if pid not in ("aion", "connor"):
                return {"ok": False, "error": "当前成员无独立记忆库"}
            query = str(args.get("query") or "").strip()[:80]
            if not query:
                return {"ok": False, "error": "query 不能为空"}
            mode = str(args.get("mode") or "relevant").strip().lower()
            if mode not in ("relevant", "latest", "earliest"):
                mode = "relevant"
            req = MemorySearchRequest(
                query=query,
                mode=mode,  # type: ignore[arg-type]
                date_text=str(args.get("date") or "").strip(),
                range_text=str(args.get("range") or "").strip(),
                include_detail=bool(args.get("detail", True)),
                history=bool(args.get("history", False)),
                source_id=str(args.get("open") or "").strip()[:160],
                study=bool(args.get("study", False)),
            )
            results = await search_actor_memories(pid, [req], study_audience=(pid,))
            return {
                "ok": True,
                "count": len(results),
                "items": [
                    {
                        "id": r.memory_id if r.raw.get("history") else f"memory:{r.memory_id}",
                        "store": r.store,
                        "content": str(r.content or ""),
                        "occurred_at": _format_local_ts(r.occurred_at),
                        "sources": [str(s) for s in (r.sources or [])[:4]],
                    }
                    for r in results[:10]
                ],
                "tip": "如需查看某条记忆或聊天记录的完整上下文，请调用 open_source。",
            }

        if tool_name == "open_source":
            source_id = str(args.get("source_id") or args.get("id") or "").strip()
            if ":" not in source_id:
                return {"ok": False, "error": "source_id 需为 private:ID / chatroom:ID / memory:ID 格式"}
            kind, raw_id = source_id.split(":", 1)
            kind = kind.strip().lower()
            before_n = int(args.get("before_n", 5))
            after_n = int(args.get("after_n", 5))
            async with get_db() as db:
                db.row_factory = aiosqlite.Row
                if kind == "memory":
                    return await self._expand_memory_source(
                        db, actor_id=pid, mem_id=raw_id.strip(), before_n=before_n, after_n=after_n
                    )
                return await self._expand_single_chat_source(
                    db, actor_id=pid, kind=kind, msg_id=raw_id.strip(), before_n=before_n, after_n=after_n
                )

        if tool_name in ("river_list_catalog", "river_read_chapter", "river_expand_sources"):
            if pid != "aion":
                return {"ok": False, "error": "《河》仅对岚开放只读翻阅"}
            if tool_name == "river_list_catalog":
                return await self._river_list_catalog(args)
            if tool_name == "river_read_chapter":
                return await self._river_read_chapter(args)
            return await self._river_expand_sources(args)

        if tool_name == "list_room_notes":
            from rooms import list_room_notes

            data = await list_room_notes(pid, viewer_id=pid)
            notes = data.get("notes") if isinstance(data, dict) else []
            return {
                "ok": True,
                "notes": [
                    {
                        "id": n.get("id"),
                        "title": n.get("title") or "",
                        "mood": n.get("mood") or "",
                        "status": n.get("status") or "",
                        "created_at": n.get("created_at"),
                    }
                    for n in (notes or [])[:30]
                ],
            }

        if tool_name == "read_room_note":
            from rooms import list_room_notes

            note_id = str(args.get("note_id") or "").strip()
            if not note_id:
                return {"ok": False, "error": "note_id 不能为空"}
            data = await list_room_notes(pid, viewer_id=pid)
            notes = data.get("notes") if isinstance(data, dict) else []
            hit = next((n for n in (notes or []) if str(n.get("id")) == note_id), None)
            if not hit:
                return {"ok": False, "error": "未找到有权查看的笔记"}
            return {
                "ok": True,
                "note": {
                    "id": hit.get("id"),
                    "title": hit.get("title") or "",
                    "mood": hit.get("mood") or "",
                    "content": str(hit.get("content") or "")[:12000],
                    "created_at": hit.get("created_at"),
                },
            }

        if tool_name in ("list_life_diary_dates", "read_life_diary") and pid not in residents.LEGACY_IDS:
            return {"ok": False, "error": "当前成员不能查阅生活日记"}
        if tool_name == "list_life_diary_dates":
            import life_diary

            root = life_diary.diary_root()
            if not root.exists():
                return {"ok": True, "dates": []}
            limit = max(1, min(30, int(args.get("limit") or 15)))
            files = sorted(root.rglob("*.md"), reverse=True)
            dates = [f.stem for f in files if len(f.stem) == 10][:limit]
            return {"ok": True, "dates": dates}

        if tool_name == "read_life_diary":
            import life_diary

            date_str = str(args.get("date") or "").strip()
            if len(date_str) != 10 or date_str[4] != "-" or date_str[7] != "-":
                return {"ok": False, "error": "date 格式需为 YYYY-MM-DD"}
            try:
                target = life_diary.file_for(date_str)
            except ValueError:
                return {"ok": False, "error": "日期不正确"}
            if not target.is_file():
                return {"ok": False, "error": f"未找到 {date_str} 的生活日记"}
            text = target.read_text(encoding="utf-8", errors="replace")
            return {"ok": True, "date": date_str, "content": text[:12000]}

        return {"ok": False, "error": f"未知只读探索工具：{tool_name}"}

    async def invoke_locked_private_model(
        self,
        *,
        actor_id: str,
        messages: list[dict[str, Any]],
        locked_model_key: str,
        reasoning_effort: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        cancel_checker: Callable[[], bool] | None = None,
    ) -> ModelInvocationResult:
        spec = self.validate_locked_model(locked_model_key)
        resolved_key = spec["model_key"]
        requested_model_id = str(spec["model_id"] or "")
        requested_provider = str(spec["provider"] or "")
        supports = spec["supports"]

        call_meta: dict[str, Any] = {
            "_ephemeral_session": True,
            "_sandbox_no_tools": True,
            "_strict_model_lock": True,
            "_source": f"future_letters:{actor_id}",
        }
        if supports.get("reasoning_effort") and reasoning_effort:
            call_meta["reasoning_effort"] = reasoning_effort
        eff_temp = temperature if supports.get("temperature") else None
        eff_max_tokens = max_tokens if supports.get("max_tokens") else None

        cancel_event = asyncio.Event()
        parts: list[str] = []
        started = time.monotonic()

        with private_model_call():
            in_private = is_private_model_call()
            if not in_private:
                raise ModelLockError("未能进入 private_model_call 隔离上下文", code="isolation:violation")
            async for chunk in stream_ai(
                messages,
                resolved_key,
                meta=call_meta,
                temperature=eff_temp,
                max_tokens=eff_max_tokens,
                cancel_event=cancel_event,
                include_device_context=False,
            ):
                if cancel_checker and cancel_checker():
                    cancel_event.set()
                    break
                if isinstance(chunk, StreamActivity):
                    continue
                if isinstance(chunk, str) and chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                if chunk:
                    parts.append(str(chunk))

        duration_ms = round((time.monotonic() - started) * 1000)
        if call_meta.get("provider_error"):
            raise ModelLockError(
                f"锁定模型调用报错：{call_meta['provider_error']}",
                code="model:providerError",
            )

        actual_key = str(call_meta.get("_model_key") or resolved_key)
        # 严格区分：仅当供应商/CLI 实际回传 response_model 时才标记为 confirmed，绝不用配置表 ID 冒充！
        confirmed_model_id = str(call_meta.get("response_model") or "").strip()
        confirmed_provider = str(call_meta.get("response_provider") or "").strip()
        if confirmed_model_id:
            if not requested_model_id or _models_match(requested_model_id, confirmed_model_id):
                verification = "verified"
            else:
                verification = "mismatch"
        else:
            verification = "unreported"

        return ModelInvocationResult(
            text="".join(parts),
            actual_model_key=actual_key,
            actual_provider=requested_provider,
            actual_model_id=requested_model_id,
            confirmed_model_id=confirmed_model_id,
            confirmed_provider=confirmed_provider,
            model_verification=verification,
            persona_source=f"aionshome:{actor_id}",
            usage={
                "duration_ms": duration_ms,
                "prompt_tokens": call_meta.get("prompt_tokens") or call_meta.get("input_tokens"),
                "completion_tokens": call_meta.get("completion_tokens") or call_meta.get("output_tokens"),
            },
            private_isolated=True,
            ephemeral_session=bool(call_meta.get("_ephemeral_session") is True),
        )

    async def synthesize_letter_audio(
        self,
        *,
        actor_id: str,
        kind: str,
        text: str,
        output_path: Path,
    ) -> dict[str, Any]:
        """按需复用小家现有普通 TTS 与主动语音能力合成信件音频（仅在用户主动点击后调用）。"""
        sender = str(actor_id or "").strip().lower()
        if sender not in ("aion", "connor"):
            raise LetterError(
                "audio:unsupportedAuthor",
                "当前仅支持为岚或 Lumi 写的信生成语音",
                status_code=400,
            )

        clean_kind = str(kind or "").strip().lower()
        clean_text = str(text or "").strip()
        if not clean_text:
            raise LetterError("audio:empty", "语音内容为空，无法生成", status_code=400)

        from chatroom import load_chatroom_config

        cfg = load_chatroom_config()
        label = "岚" if sender == "aion" else str(cfg.get("connor_name") or "Lumi")

        if clean_kind == "body":
            voice_key = "tts_aion_voice" if sender == "aion" else "tts_connor_voice"
            voice = str(cfg.get(voice_key) or "").strip()
            if not voice:
                raise LetterError(
                    "audio:unconfigured",
                    f"尚未配置 {label} 的朗读音色，请先在设置中配置",
                    status_code=400,
                )
            from tts import synthesize_text_to_mp3

            safe_prefix = re.sub(r"[^A-Za-z0-9_-]", "", output_path.stem)[:48] or "future_letter"
            try:
                result = await synthesize_text_to_mp3(
                    clean_text,
                    voice,
                    output_path,
                    min_chars=240,
                    max_chars=480,
                    concurrency=3,
                    segment_prefix=safe_prefix,
                    cleanup_segments=True,
                )
            except ValueError as exc:
                raise LetterError("audio:badInput", str(exc), status_code=400) from exc
            except Exception as exc:
                output_path.unlink(missing_ok=True)
                raise LetterError("audio:synthFailed", f"语音合成失败：{exc}", status_code=502) from exc
            return {"provider": "tts", "voice_id": voice, **(result if isinstance(result, dict) else {})}

        if clean_kind == "voice_note":
            import elevenlabs_tts
            import expressive_voice
            from config import get_key

            directed = clean_text.translate(expressive_voice.BRACKETS).strip()
            spoken = re.sub(r"\[[^\[\]]*\]", "", directed).strip()
            if not spoken or "[" in spoken or "]" in spoken:
                raise LetterError(
                    "audio:badScript",
                    "这段语音留言缺少有效台词或表演指导括号未配对，无法合成",
                    status_code=400,
                )

            prov = expressive_voice.provider()
            if prov == expressive_voice.PROVIDER_MINIMAX:
                voice_id = expressive_voice.voice_for(sender)
                if not get_key("minimax") or not voice_id:
                    raise LetterError(
                        "audio:unconfigured",
                        f"尚未配置 {label} 的 MiniMax 主动语音 Key 或音色",
                        status_code=400,
                    )
                from tts import _request_minimax_tts_audio, minimax_tts_model

                model = minimax_tts_model()
                script, emotion = expressive_voice.translate_minimax_directives(directed, model=model)
                if not script:
                    raise LetterError("audio:badScript", "语音留言台词为空，无法合成", status_code=400)
                try:
                    audio_bytes = await _request_minimax_tts_audio(script, voice_id, emotion=emotion)
                except Exception as exc:
                    raise LetterError("audio:synthFailed", f"语音留言合成失败：{exc}", status_code=502) from exc
                if not audio_bytes:
                    raise LetterError("audio:synthFailed", "MiniMax 语音合成失败，请检查 Key、音色与额度", status_code=502)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(audio_bytes)
                return {"provider": prov, "voice_id": voice_id, "model": model}

            voice_id = elevenlabs_tts.voice_for(sender)
            if not get_key("elevenlabs") or not voice_id:
                raise LetterError(
                    "audio:unconfigured",
                    f"尚未配置 {label} 的 ElevenLabs 音色或 API Key",
                    status_code=400,
                )
            import tts_director

            model = elevenlabs_tts.model_for(expressive=True)
            adapted = await tts_director.adapt_elevenlabs_script(directed)
            synth_script = adapted.adapted_text
            try:
                audio_bytes = await elevenlabs_tts.request_audio(synth_script, voice_id, model=model)
            except (ValueError, elevenlabs_tts.ElevenLabsError) as exc:
                raise LetterError("audio:synthFailed", str(exc), status_code=502) from exc
            except Exception as exc:
                raise LetterError("audio:synthFailed", f"语音留言合成失败：{exc}", status_code=502) from exc
            if not audio_bytes:
                raise LetterError("audio:synthFailed", "ElevenLabs 语音合成返回为空", status_code=502)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(audio_bytes)
            result_meta = {
                "provider": expressive_voice.PROVIDER_ELEVENLABS,
                "voice_id": voice_id,
                "model": model,
                "director_mode": adapted.mode,
            }
            if adapted.changed:
                result_meta["adapted_text"] = synth_script
            return result_meta

        raise LetterError("audio:badKind", f"不支持的语音类型：{kind}", status_code=422)


def _snapshot_to_excerpt(snap: BranchSnapshot) -> BranchExcerpt:
    return BranchExcerpt(
        persona_id=snap.persona_id,
        source_type=snap.source_type,
        source_window_id=snap.source_window_id,
        source_window_title=snap.source_window_title,
        source_message_id=snap.source_message_id,
        source_message_created_at=snap.source_message_created_at,
        source_message_preview=snap.source_message_preview,
        messages=[m.to_dict() for m in snap.messages],
        meta=snap.to_branch_meta(),
    )


def _snapshot_to_frozen_dict(snap: BranchSnapshot) -> dict[str, Any]:
    return {
        "persona_id": snap.persona_id,
        "source_type": snap.source_type,
        "source_window_id": snap.source_window_id,
        "source_window_title": snap.source_window_title,
        "source_message_id": snap.source_message_id,
        "source_message_created_at": snap.source_message_created_at,
        "source_message_preview": snap.source_message_preview,
        "messages": [m.to_dict() for m in snap.messages],
        "meta": snap.to_branch_meta(),
    }


# ── 单例访问（自动跟随 config.DATA_DIR，支持测试隔离目录切换） ──
_host_singleton = AionsHomeFutureLettersHost()
_stores_by_dir: dict[str, FutureLettersStore] = {}
_managers_by_dir: dict[str, WritingCampaignManager] = {}


def get_host() -> AionsHomeFutureLettersHost:
    return _host_singleton


def get_store() -> FutureLettersStore:
    data_dir = _host_singleton.get_data_dir().resolve()
    key = str(data_dir)
    store = _stores_by_dir.get(key)
    if store is None:
        store = FutureLettersStore(data_dir)
        _stores_by_dir[key] = store
    return store


def get_campaign_manager() -> WritingCampaignManager:
    data_dir = _host_singleton.get_data_dir().resolve()
    key = str(data_dir)
    mgr = _managers_by_dir.get(key)
    if mgr is None:
        mgr = WritingCampaignManager(get_store(), _host_singleton)
        _managers_by_dir[key] = mgr
    return mgr


# ── 注册通用历史分支目标适配器：target_type="future_letter" ──
class FutureLetterBranchTarget(BranchTargetAdapter):
    """将任意正式私聊历史点分支为一次隔离的「重访旧日」写信机会（保存不可变快照，不自动消耗额度）。"""

    target_type = "future_letter"

    async def create_target_from_snapshot(
        self,
        snapshot: BranchSnapshot,
        *,
        title: str = "",
        config_overrides: dict[str, Any] | None = None,
        trigger_reply: bool = False,
    ) -> dict[str, Any]:
        ov = dict(config_overrides or {})
        host = get_host()
        locked_model = str(ov.get("model_key") or "").strip()
        if not locked_model:
            for actor in host.list_actors():
                if actor["id"] == snapshot.persona_id:
                    locked_model = str(actor.get("default_model_key") or "")
                    break
        if locked_model:
            spec = host.validate_locked_model(locked_model)
            locked_model = spec["model_key"]

        store = get_store()
        opp = store.create_standalone_opportunity(
            actor_id=snapshot.persona_id,
            writing_mode="revisit_branch",
            locked_model_key=locked_model,
            prompt_hint=str(title or f"重访旧日 · {snapshot.source_window_title}").strip()[:200],
            branch_spec={
                "source_window_id": snapshot.source_window_id,
                "source_window_title": snapshot.source_window_title,
                "source_message_id": snapshot.source_message_id,
                "history_limit": snapshot.history_limit,
                "frozen_snapshot": _snapshot_to_frozen_dict(snapshot),
            },
            origin="chat_branch",
        )
        return {
            "target_type": self.target_type,
            "opportunity": opp,
            "branch_meta": snapshot.to_branch_meta(),
            "auto_started": False,
        }


register_branch_target(FutureLetterBranchTarget())


# ── 正式聊天中的零正文写信申请入口（绝不接收或存储信件正文） ──
def queue_formal_chat_writing_request(
    *,
    actor_id: str,
    prompt_hint: str = "",
    writing_mode: str = "present_note",
    source_window_id: str = "",
    notify_channel: str = "",
    locked_model_key: str = "",
) -> dict[str, Any]:
    """供正式私聊/聊天室调用：只登记一次隔离写信申请，不接收、不记录任何信件正文。"""
    from .domain import WRITING_MODES

    pid = str(actor_id or "").strip().lower()
    if pid not in ("aion", "connor"):
        raise ValueError(f"不支持的写信人格：{actor_id}")
    mode = str(writing_mode or "present_note").strip().lower()
    if mode not in WRITING_MODES:
        mode = "present_note"
    locked = str(locked_model_key or "").strip()
    if not locked:
        host = get_host()
        for actor in host.list_actors():
            if actor["id"] == pid:
                locked = str(actor.get("default_model_key") or "")
                break
    store = get_store()
    branch_spec: dict[str, Any] = {}
    if source_window_id:
        branch_spec["source_window_id"] = source_window_id
    if notify_channel in ("private", "chatroom") and source_window_id:
        branch_spec["notify_channel"] = notify_channel
        branch_spec["notify_scope_id"] = source_window_id
    return store.create_standalone_opportunity(
        actor_id=pid,
        writing_mode=mode,
        locked_model_key=locked,
        prompt_hint=str(prompt_hint or "").strip()[:240],
        branch_spec=branch_spec,
        origin="formal_chat_request",
    )


_FORMAL_CHAT_LETTER_REQ_RE = re.compile(
    r"[\[［【]\s*FUTURE_LETTER_REQUEST\s*[：:]\s*([^\]］】]+)[\]］】]",
    re.IGNORECASE,
)


async def process_formal_chat_letter_requests(
    text: str,
    *,
    actor: str,
    source_window_id: str = "",
    notify_channel: str = "",
    locked_model_key: str = "",
    auto_run: bool = False,
    background: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """在正式私聊/聊天室中解析无正文的隔离写信申请指令并剥离标记（每轮最多 1 条）。

    硬边界：正式聊天通道严禁承载信件正文，仅登记一条简短灵感提示进入独立写信队列；
    auto_run=True 时自动在后台拉起独立私密写信会话并在封存成功后回发轻提示。
    """
    raw = str(text or "")
    matches = _FORMAL_CHAT_LETTER_REQ_RE.findall(raw)
    if not matches:
        return raw, []
    cleaned = _FORMAL_CHAT_LETTER_REQ_RE.sub("", raw).strip()
    try:
        from capabilities import is_capability_enabled

        if not is_capability_enabled("future_letters"):
            return cleaned, []
    except Exception:
        pass

    created: list[dict[str, Any]] = []
    first = str(matches[0] or "").strip()
    if first:
        parts = [p.strip() for p in re.split(r"[|｜]", first, maxsplit=1)]
        hint = parts[0][:240]
        mode = parts[1].lower() if len(parts) > 1 and parts[1] else "present_note"
        try:
            opp = await asyncio.to_thread(
                queue_formal_chat_writing_request,
                actor_id=actor,
                prompt_hint=hint,
                writing_mode=mode,
                source_window_id=source_window_id,
                notify_channel=notify_channel,
                locked_model_key=locked_model_key,
            )
            if auto_run:
                if background:
                    task = asyncio.create_task(
                        run_opportunity_and_notify(opp["id"], raise_on_error=False),
                        name=f"future_letters_chat_auto:{opp['id']}",
                    )
                    _BACKGROUND_LETTER_TASKS.add(task)
                    task.add_done_callback(_BACKGROUND_LETTER_TASKS.discard)
                else:
                    done = await run_opportunity_and_notify(opp["id"], raise_on_error=False)
                    if done:
                        opp = done
            created.append(opp)
        except Exception:
            pass
    return cleaned, created


_BACKGROUND_LETTER_TASKS: set[asyncio.Task[Any]] = set()
_ALLOWED_DIGEST_WRITING_MODES = ("present_note", "quiet_solitude", "free_roam")


def build_digest_future_letter_prompt_section(user_name: str) -> str:
    """当 future_letters 能力开启时，返回附在记忆整理日记提示词里的自主写信说明。"""
    try:
        from capabilities import is_capability_enabled

        if not is_capability_enabled("future_letters"):
            return ""
    except Exception:
        return ""
    return (
        f"你也可以顺便决定要不要给未来的{user_name}（或未来的自己）留一封信进「寄往以后」未来信匣。"
        "普通日常不用为了凑数硬写，只在刚才的聊天里真有感触、约定、想念或突发灵感时才把 future_letter.write 设为 true；"
        "**严禁在这里写出信件正文**，只需在 inspiration 里留一句触发灵感或缘由，系统随后会在完全独立、无日志的私密会话里让你慢慢动笔并封存。\n"
    )


def build_digest_future_letter_json_field() -> str:
    """当 future_letters 能力开启时，返回日记 JSON 模板中的 future_letter 字段片段。"""
    try:
        from capabilities import is_capability_enabled

        if not is_capability_enabled("future_letters"):
            return ""
    except Exception:
        return ""
    return (
        ",\n"
        '  "future_letter": {"write": false, "inspiration": "想写信的一句话灵感或缘由，write 为 false 时留空", '
        '"writing_mode": "present_note"}'
    )


async def publish_future_letter_sealed_notice(
    envelope: dict[str, Any],
    *,
    channel: str,
    scope_id: str,
) -> dict[str, Any] | None:
    """在触发写信的聊天窗口插入一条低调的 UI-only 成功封存轻提示并广播。

    硬边界：
    - 仅在成功封存后调用；绝不写入信件标题、正文、具体解锁时间或开启条件。
    - 作为 role/sender='system' + type='future_letter_sealed' 的 UI 事件保存，不进入模型上下文、摘要或记忆。
    """
    target_channel = str(channel or "").strip().lower()
    target_scope = str(scope_id or "").strip()
    if target_channel not in ("private", "chatroom") or not target_scope:
        return None
    recipient = str(envelope.get("mapped_recipient_id") or envelope.get("recipient_id") or "user").strip().lower()
    if recipient not in ("user", "all"):
        return None

    author_id = str(envelope.get("author_id") or "").strip()
    author_name = str(envelope.get("author_name") or author_id or "AI").strip()
    unlock_mode = str(envelope.get("unlock_mode") or "free").strip().lower()
    category_label = str(envelope.get("category_label") or "").strip()
    display_category = str(envelope.get("display_category") or "").strip()
    content = format_sealed_notice_text(
        author_name,
        unlock_mode=unlock_mode,
        category_label=category_label,
    )
    attachments = [
        {
            "type": "future_letter_sealed",
            "letter_id": str(envelope.get("id") or ""),
            "author_id": author_id,
            "author_name": author_name,
            "unlock_mode": unlock_mode,
            "category_label": category_label,
            "display_category": display_category,
            "href": "/future-letters",
        }
    ]
    created_at = time.time()

    if target_channel == "private":
        msg_id = f"msg_{time.time_ns()}_fl_sealed"
        async with get_db() as db:
            msg = {
                "id": msg_id,
                "conv_id": target_scope,
                "role": "system",
                "content": content,
                "created_at": created_at,
                "attachments": attachments,
            }
            event = await insert_private_message(db, msg, touch=False)
            await db.commit()
        try:
            from ws import manager

            await manager.broadcast(event)
        except Exception:
            pass
        return msg

    msg_id = f"cm_{time.time_ns()}_fl_sealed"
    msg = {
        "id": msg_id,
        "room_id": target_scope,
        "sender": "system",
        "content": content,
        "created_at": created_at,
        "attachments": attachments,
    }
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await scenes.check_room(db, target_scope, "system")
        event = await insert_room_message(db, msg, touch=False)
        await db.commit()
    try:
        from ws import manager

        await manager.broadcast(event)
    except Exception:
        pass
    return msg


async def _resolve_recipient_chat_target(recipient: str) -> tuple[str, str]:
    """解析收信人对应的 1v1 聊天窗口（没有时按既有约定新建）。"""
    clean_recipient = str(recipient or "").strip().lower()
    if clean_recipient == residents.PRIMARY:
        created_conv: dict[str, Any] | None = None
        async with get_db() as db:
            cur = await db.execute(
                "SELECT id FROM conversations WHERE id NOT GLOB 'billiards_*' ORDER BY updated_at DESC LIMIT 1"
            )
            row = await cur.fetchone()
            if row:
                return "private", str(row[0])
            now = time.time()
            new_conv_id = f"conv_{time.time_ns()}"
            model_key = str(getattr(config, "DEFAULT_MODEL", "") or "")
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
                (new_conv_id, "悄悄话", model_key, now, now),
            )
            await db.commit()
            created_conv = {
                "id": new_conv_id,
                "title": "悄悄话",
                "model": model_key,
                "created_at": now,
                "updated_at": now,
            }
        try:
            from ws import manager

            await manager.broadcast({"type": "conv_created", "data": created_conv})
        except Exception:
            pass
        return "private", created_conv["id"]

    if clean_recipient == residents.COMPANION:
        created_room: dict[str, Any] | None = None
        async with get_db() as db:
            cur = await db.execute(
                "SELECT id FROM chatroom_rooms WHERE type = ? ORDER BY updated_at DESC LIMIT 1",
                (scenes.DIRECT,),
            )
            row = await cur.fetchone()
            if row:
                return "chatroom", str(row[0])
            now = time.time()
            room_id = f"cr_{time.time_ns()}"
            connor_name = get_host().get_actor_display_name(residents.COMPANION)
            title = f"和 {connor_name} 私聊"
            await db.execute(
                "INSERT INTO chatroom_rooms (id, title, type, created_at, updated_at) VALUES (?,?,?,?,?)",
                (room_id, title, scenes.DIRECT, now, now),
            )
            await db.commit()
            created_room = {
                "id": room_id,
                "title": title,
                "type": scenes.DIRECT,
                "aion_persona": "",
                "connor_persona": "",
                "context_minutes": 30,
                "ai_chat_rounds": 1,
                "created_at": now,
                "updated_at": now,
                "message_count": 0,
            }
        try:
            from ws import manager

            await manager.broadcast({"type": "chatroom_room_created", "data": created_room})
        except Exception:
            pass
        return "chatroom", created_room["id"]

    raise LetterError(
        "letter:notForwardable",
        "只有写给岚或其他居民的信才可以转发到对应聊天窗口",
        status_code=400,
    )


async def forward_letter_to_chat(
    letter_id: str,
    *,
    confirm_condition: bool = False,
) -> dict[str, Any]:
    """将写给 AI 居民的未来信以不含正文的小卡片递送到对应 1v1 聊天窗口。

    硬边界：
    - 未到期信件由 ``store.open_letter`` 拒绝（423），绝不提前拆封或转发。
    - 情境信须先确认条件（否则 409）。
    - 聊天消息与接口返回绝不包含信件正文、语音留言文稿或附件内容；
      模型仅在收信人本人构建上下文时通过只读查询读取已拆封正文。
    """
    store = get_store()
    env = await asyncio.to_thread(store.get_envelope, letter_id, viewer_id="user")
    recipient = str(env.get("mapped_recipient_id") or env.get("recipient_id") or "").strip().lower()
    if recipient not in residents.LEGACY_IDS:
        raise LetterError(
            "letter:notForwardable",
            "只有写给岚或其他居民的信才可以转发到对应聊天窗口",
            status_code=400,
        )

    channel, target_id = await _resolve_recipient_chat_target(recipient)
    # 校验可拆门禁并以收信人本人身份拆封（不把返回的 body 写入聊天或传回前端）
    await asyncio.to_thread(
        store.open_letter,
        letter_id,
        viewer_id=recipient,
        confirm_condition=confirm_condition,
    )
    safe_env = await asyncio.to_thread(store.get_envelope, letter_id, viewer_id="user")

    author_id = str(safe_env.get("mapped_author_id") or safe_env.get("author_id") or "").strip().lower()
    author_name = str(safe_env.get("author_name") or author_id or "AI").strip()
    recipient_name = str(safe_env.get("recipient_name") or recipient).strip()
    title = str(safe_env.get("title") or "无题信笺").strip()
    epigraph = str(safe_env.get("epigraph") or "").strip()
    display_category = str(safe_env.get("display_category") or safe_env.get("category_label") or "未来信").strip()
    visual = safe_env.get("visual_style") if isinstance(safe_env.get("visual_style"), dict) else {}

    target_label = "自己" if author_id == recipient else recipient_name
    content = f"✉️ 转发了一封{author_name}写给{target_label}的{display_category}《{title}》"
    card = {
        "type": "future_letter_card",
        "letter_id": str(safe_env.get("id") or letter_id),
        "author_id": author_id,
        "author_name": author_name,
        "recipient_id": recipient,
        "recipient_name": recipient_name,
        "title": title,
        "epigraph": epigraph,
        "display_category": display_category,
        "unlock_mode": str(safe_env.get("unlock_mode") or "free").strip().lower(),
        "category_label": str(safe_env.get("category_label") or "").strip(),
        "written_at": str(safe_env.get("written_at") or ""),
        "postmark": str(visual.get("postmark") or "").strip(),
        "wax_seal": str(visual.get("wax_seal") or "crimson-wax").strip(),
        "envelope_color": str(visual.get("envelope_color") or "warm-cream").strip(),
        "href": "/future-letters",
    }
    attachments = [card, {"type": "system_model_context"}]
    created_at = time.time()

    if channel == "private":
        msg_id = f"msg_{time.time_ns()}_fl_card"
        msg = {
            "id": msg_id,
            "conv_id": target_id,
            "role": "system",
            "content": content,
            "created_at": created_at,
            "attachments": attachments,
        }
        async with get_db() as db:
            event = await insert_private_message(db, msg, touch=False)
            await db.commit()
    else:
        msg_id = f"cm_{time.time_ns()}_fl_card"
        msg = {
            "id": msg_id,
            "room_id": target_id,
            "sender": "system",
            "content": content,
            "created_at": created_at,
            "attachments": attachments,
        }
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            await scenes.check_room(db, target_id, "system")
            event = await insert_room_message(db, msg, touch=False)
            await db.commit()

    try:
        from ws import manager

        await manager.broadcast(event)
    except Exception:
        pass

    return {
        "ok": True,
        "channel": channel,
        "target_id": target_id,
        "message_id": msg_id,
        "recipient_id": recipient,
        "recipient_name": recipient_name,
        "envelope": safe_env,
    }


async def run_opportunity_and_notify(
    opportunity_id: str,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """后台执行单次独立写信机会；若新封存了写给用户的信，则在原聊天窗口插入轻提示。"""
    store = get_store()
    before_opp = await asyncio.to_thread(store.get_opportunity, opportunity_id)
    if not before_opp:
        return None
    before_ids = set(before_opp.get("letter_ids") or [])
    branch_spec = dict(before_opp.get("branch_spec") or {})
    notify_channel = str(branch_spec.get("notify_channel") or "").strip().lower()
    notify_scope_id = str(branch_spec.get("notify_scope_id") or "").strip()

    mgr = get_campaign_manager()
    try:
        done_opp = await mgr.run_standalone_opportunity(opportunity_id)
    except Exception as exc:
        print(f"[future_letters] 自主写信执行失败（已保留待重试记录，未切模型）opp={opportunity_id}: {type(exc).__name__}: {exc}")
        if raise_on_error:
            raise
        return await asyncio.to_thread(store.get_opportunity, opportunity_id)

    after_ids = [lid for lid in (done_opp.get("letter_ids") or []) if lid not in before_ids]
    if after_ids and notify_channel and notify_scope_id:
        for lid in after_ids:
            try:
                env = await asyncio.to_thread(store.get_envelope, lid, viewer_id="user")
                await publish_future_letter_sealed_notice(
                    env,
                    channel=notify_channel,
                    scope_id=notify_scope_id,
                )
            except Exception as exc:
                print(f"[future_letters] 发送封存轻提示失败 letter={lid}: {type(exc).__name__}: {exc}")
    return done_opp


async def maybe_trigger_digest_future_letter(
    diary_data: dict[str, Any] | None,
    *,
    actor_id: str,
    model_key: str,
    trigger_context: str = "",
    trigger_source_refs: list[dict[str, Any]] | None = None,
    notify_channel: str = "",
    notify_scope_id: str = "",
    background: bool = True,
) -> dict[str, Any] | None:
    """在记忆整理阶段根据模型自主决定创建独立写信机会，并立即后台执行。"""
    if not isinstance(diary_data, dict):
        return None
    try:
        from capabilities import is_capability_enabled

        if not is_capability_enabled("future_letters"):
            return None
    except Exception:
        return None

    raw_fl = diary_data.get("future_letter")
    if not isinstance(raw_fl, dict) or not bool(raw_fl.get("write")):
        return None

    pid = str(actor_id or "aion").strip().lower() or "aion"
    inspiration = str(raw_fl.get("inspiration") or raw_fl.get("hint") or "").strip()[:240]
    mode = str(raw_fl.get("writing_mode") or "present_note").strip().lower()
    if mode not in _ALLOWED_DIGEST_WRITING_MODES:
        mode = "present_note"

    locked_model = str(model_key or "").strip()
    if not locked_model:
        for actor in get_host().list_actors():
            if actor["id"] == pid:
                locked_model = str(actor.get("default_model_key") or "").strip()
                break

    try:
        from memory import DIGEST_REFLECTION_CONTEXT_BUDGET
        trigger_limit = int(DIGEST_REFLECTION_CONTEXT_BUDGET.get("future_letter_trigger_chars", 12_000))
    except Exception:
        trigger_limit = 12_000

    branch_spec: dict[str, Any] = {}
    if trigger_context and str(trigger_context).strip():
        branch_spec["trigger_context"] = str(trigger_context).strip()[:trigger_limit]
    if isinstance(trigger_source_refs, list) and trigger_source_refs:
        branch_spec["trigger_source_refs"] = [dict(r) for r in trigger_source_refs if isinstance(r, dict)]
    if notify_channel in ("private", "chatroom") and str(notify_scope_id or "").strip():
        branch_spec["notify_channel"] = notify_channel
        branch_spec["notify_scope_id"] = str(notify_scope_id).strip()

    store = get_store()
    opp = await asyncio.to_thread(
        store.create_standalone_opportunity,
        actor_id=pid,
        writing_mode=mode,
        locked_model_key=locked_model,
        prompt_hint=inspiration,
        branch_spec=branch_spec,
        origin="digest_auto",
    )

    if background:
        task = asyncio.create_task(
            run_opportunity_and_notify(opp["id"], raise_on_error=False),
            name=f"future_letters_digest_auto:{opp['id']}",
        )
        _BACKGROUND_LETTER_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_LETTER_TASKS.discard)
        return opp

    return await run_opportunity_and_notify(opp["id"], raise_on_error=False)


async def trigger_time_travel_reunion_letter(
    window_id: str,
    *,
    prompt_hint: str = "",
    context_limit: int | None = None,
    auto_run: bool = True,
    background: bool = True,
) -> dict[str, Any]:
    """从时空旅行窗口发起「重逢来信」，存入正式「寄往以后」信箱（不写正式记忆库）。

    - 原时空模式下，写信引擎关闭对今天记忆与《河》的探索，并同步传入历史场景时间；
    - 历史参考条数默认沿用用户配置的窗口 context_limit（并支持本次单独覆盖），保留全部新增重逢对话，避免过度截断；
    - 实际创作时间（written_at / sealed_at）保持真实当前时间，source_trace 保留历史节点与分支定位。
    """
    from datetime import datetime
    from chat_branching import clamp_history_limit
    from persona_lab_adapters import resolve_time_travel_scene_ts
    from persona_lab_core import get_lab_window, get_persona_adapter, list_lab_messages

    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"时空旅行窗口不存在: {window_id}")
    bm = dict(window.get("branch_meta") or {})
    tt = bm.get("time_travel")
    if not isinstance(tt, dict):
        raise ValueError("该窗口不是时空旅行窗口")

    pid = str(window.get("persona_id") or "").strip().lower()
    if pid not in ("aion", "connor"):
        raise ValueError(f"不支持的写信人格: {pid}")

    snap = dict(window.get("config_snapshot") or {})
    locked_model = str(snap.get("model_key") or "").strip()
    if not locked_model:
        for actor in get_host().list_actors():
            if actor["id"] == pid:
                locked_model = str(actor.get("default_model_key") or "").strip()
                break

    effective_limit = clamp_history_limit(
        context_limit if context_limit is not None else snap.get("context_limit"),
        default=50,
    )
    msgs = await list_lab_messages(window_id, limit=max(240, effective_limit + 120))
    snapshot_msgs = [m for m in msgs if m.get("source") == "branch_snapshot"][-effective_limit:]
    new_msgs = [m for m in msgs if m.get("source") != "branch_snapshot"]
    selected_msgs = [*snapshot_msgs, *new_msgs]

    wb = load_worldbook() or {}
    user_name = str(wb.get("user_name") or "用户")
    ai_name = get_persona_adapter(pid).get_display_name()

    budget_chars = max(16_000, min(60_000, effective_limit * 600))
    lines: list[str] = []
    for m in selected_msgs:
        speaker = user_name if m.get("role") == "user" else ai_name
        tag = "[历史快照] " if m.get("source") == "branch_snapshot" else ""
        text = str(m.get("content") or "").strip()
        if text:
            lines.append(f"{tag}{speaker}：{text[:2000]}")
    joined_context = "\n".join(lines)
    trigger_context = joined_context[-budget_chars:] if len(joined_context) > budget_chars else joined_context

    mode = str(tt.get("mode") or "original").strip().lower()
    scene_ts = resolve_time_travel_scene_ts(window, snap)
    scene_time_str = (
        datetime.fromtimestamp(scene_ts).strftime("%Y-%m-%d %H:%M")
        if scene_ts is not None
        else ""
    )
    anchor_ts = tt.get("anchor_ts") or bm.get("source_message_created_at")
    anchor_date = str(tt.get("anchor_date") or "")
    if not anchor_date and anchor_ts:
        try:
            anchor_date = datetime.fromtimestamp(float(anchor_ts)).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OSError):
            anchor_date = ""

    branch_spec: dict[str, Any] = {
        "source_window_id": str(bm.get("source_window_id") or ""),
        "source_window_title": str(bm.get("source_window_title") or ""),
        "source_message_id": str(bm.get("source_message_id") or ""),
        "trigger_context": trigger_context,
        "time_travel": {
            "reunion_letter": True,
            "mode": mode,
            "mode_label": "原时空" if mode == "original" else "回望模式",
            "persona_id": pid,
            "anchor_ts": anchor_ts,
            "anchor_date": anchor_date,
            "source_window_id": str(bm.get("source_window_id") or ""),
            "source_window_title": str(bm.get("source_window_title") or ""),
            "source_message_id": str(bm.get("source_message_id") or ""),
            "lab_window_id": window_id,
            "scene_ts": scene_ts,
            "scene_time_str": scene_time_str,
            "context_limit": effective_limit,
            "trigger_context_budget_chars": budget_chars,
        },
    }

    clean_hint = str(prompt_hint or "").strip()[:240]
    if not clean_hint:
        clean_hint = f"重逢来信 · 回到 {anchor_date or '那段往事'}"

    store = get_store()
    opp = await asyncio.to_thread(
        store.create_standalone_opportunity,
        actor_id=pid,
        writing_mode="present_note",
        locked_model_key=locked_model,
        prompt_hint=clean_hint,
        branch_spec=branch_spec,
        origin="time_travel_reunion",
    )

    if auto_run:
        if background:
            task = asyncio.create_task(
                run_opportunity_and_notify(opp["id"], raise_on_error=False),
                name=f"future_letters_time_travel:{opp['id']}",
            )
            _BACKGROUND_LETTER_TASKS.add(task)
            task.add_done_callback(_BACKGROUND_LETTER_TASKS.discard)
        else:
            opp = await run_opportunity_and_notify(opp["id"], raise_on_error=False)
    return opp
