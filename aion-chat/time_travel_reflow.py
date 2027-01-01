"""时空旅行独立记忆回流管线（独立提示词、并发幂等、单事务原子提交、异常恢复、可一键撤销、不进自动压缩）。

设计边界：
- 穿越期间绝不实时写入正式记忆库；仅在用户结束旅行或显式触发回流时执行。
- 仅提炼穿越后新增对话（分支快照仅作背景参考，绝不重记旧历史事实）。
- 写入正式记忆库时使用实际发生时间（now / 新增消息真实时间），标注时空旅行模式、历史节点与分支定位。
- 写入 `period_kind='time_travel'`，正式环境可正常召回、检索原文与手动整理，但永不进入自动日/周/月压缩。
- 并发安全与原子性：
  - 按 `window_id` 串行加锁，防止双击或并发请求重复生成与写入；
  - 向量计算在事务外完成，所有记忆写入、覆盖登记与 `branch_meta` 更新在同一 SQLite 事务内原子提交；
  - 回流与撤销均核对 `memory_message_coverage`，支持异常中断后的幂等恢复与彻底清理。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from datetime import datetime
from typing import Any

import aiosqlite

from ai_providers import simple_ai_call
from config import MODELS, SETTINGS, load_worldbook, resolve_model_key
from database import get_db
from memory_coverage import OWNER_MAIN, OWNER_SECOND, ensure_coverage_schema, mark_covered
from memory_vectors import current_embedding_model_key, embedding_model_of, record_pending_vector, table_columns
from model_json import extract_json_value
from persona_lab_core import (
    get_lab_window,
    get_persona_adapter,
    list_lab_messages,
    sanitize_no_credentials,
)

TIME_TRAVEL_PERIOD_KIND = "time_travel"
_REFLOW_LOCKS: dict[str, asyncio.Lock] = {}


def _get_reflow_lock(window_id: str) -> asyncio.Lock:
    lock = _REFLOW_LOCKS.get(window_id)
    if lock is None:
        lock = asyncio.Lock()
        _REFLOW_LOCKS[window_id] = lock
    return lock


def _resolve_reflow_model_key(window: dict[str, Any], model_key: str | None = None) -> str:
    candidates = [
        str(model_key or "").strip(),
        str(SETTINGS.get("digest_model") or "").strip(),
        str((window.get("config_snapshot") or {}).get("model_key") or "").strip(),
        str(SETTINGS.get("default_model") or "").strip(),
    ]
    for cand in candidates:
        if not cand:
            continue
        resolved = resolve_model_key(cand)
        if resolved in MODELS:
            return resolved
    return next(iter(MODELS.keys()), "")


def _format_reflow_transcript(
    messages: list[dict[str, Any]],
    *,
    user_name: str,
    ai_name: str,
    max_chars_each: int = 800,
) -> str:
    lines: list[str] = []
    for msg in messages:
        speaker = user_name if msg.get("role") == "user" else ai_name
        content = re.sub(r"\s+", " ", str(msg.get("content") or "")).strip()
        if not content:
            continue
        lines.append(f"- [{speaker}] {content[:max_chars_each]}")
    return "\n".join(lines)


def build_time_travel_reflow_prompt(
    *,
    ai_name: str,
    user_name: str,
    mode_label: str,
    anchor_date: str,
    source_window_title: str,
    snapshot_messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
) -> str:
    snapshot_text = _format_reflow_transcript(
        snapshot_messages[-10:],
        user_name=user_name,
        ai_name=ai_name,
        max_chars_each=300,
    )
    new_text = _format_reflow_transcript(
        new_messages,
        user_name=user_name,
        ai_name=ai_name,
        max_chars_each=1000,
    )
    return (
        f"你是 {ai_name}，正在将一次与 {user_name} 的「时空旅行」重逢对话整理为正式记忆摘要。\n"
        f"本次旅行模式：{mode_label}；回到历史节点：{anchor_date or '未知日期'}（原对话「{source_window_title or '历史私聊'}」）。\n\n"
        "严格遵守以下规则：\n"
        "1. 下方的【历史前情快照】仅作语境参考，绝不要把旧历史事实当作今天新发生的事情重新记录。\n"
        "2. 只提炼【本次穿越新增对话】中真正值得留存的重逢互动、情感共鸣、新的理解或讨论。\n"
        "3. 必须在摘要里明确区分：原本的历史事实、本次重逢的新对话、以及任何假设性/如果当初的推演，避免污染真实历史。\n"
        "4. 输出 1 到 3 条精炼记忆，每条 40~160 字，自然简洁，不要堆砌流水账。\n"
        "5. 仅输出 JSON，格式如下：\n"
        '{"memories": [{"content": "摘要正文", "keywords": ["关键词1", "关键词2"], "importance": 0.65}]}\n\n'
        f"【历史前情快照（只读参考，勿重复记录）】\n{snapshot_text or '（无）'}\n\n"
        f"【本次穿越新增对话（需整理）】\n{new_text}\n"
    )


def _normalize_reflow_items(
    parsed: Any,
    *,
    prefix: str,
    fallback_summary: str,
) -> list[dict[str, Any]]:
    raw_items: list[dict[str, Any]] = []
    if isinstance(parsed, dict) and isinstance(parsed.get("memories"), list):
        raw_items = [x for x in parsed["memories"] if isinstance(x, dict)]
    elif isinstance(parsed, list):
        raw_items = [x for x in parsed if isinstance(x, dict)]

    cleaned: list[dict[str, Any]] = []
    for item in raw_items[:3]:
        body = str(item.get("content") or "").strip()
        if not body:
            continue
        if not body.startswith("【时空旅行"):
            body = f"{prefix} {body}"
        kw_raw = item.get("keywords")
        if isinstance(kw_raw, list):
            keywords = " ".join(str(k).strip() for k in kw_raw if str(k).strip())[:160]
        else:
            keywords = str(kw_raw or "").strip()[:160]
        try:
            imp = max(0.3, min(0.95, float(item.get("importance") or 0.65)))
        except (TypeError, ValueError):
            imp = 0.65
        cleaned.append({"content": body, "keywords": keywords, "importance": imp})

    if not cleaned and fallback_summary:
        cleaned.append({
            "content": f"{prefix} {fallback_summary}",
            "keywords": "时空旅行 重逢",
            "importance": 0.6,
        })
    return cleaned


async def _find_db_covered_reflow_state(
    db: aiosqlite.Connection,
    *,
    owner_id: str,
    table: str,
    candidate_msg_ids: list[str],
) -> tuple[set[str], list[str]]:
    """从数据库覆盖表反查已真实落库的回流消息与记忆 ID（用于异常恢复与数据库级幂等）。"""
    if not candidate_msg_ids:
        return set(), []
    await ensure_coverage_schema(db)
    placeholders = ",".join("?" for _ in candidate_msg_ids)
    cur = await db.execute(
        f"SELECT message_id, memory_id FROM memory_message_coverage "
        f"WHERE owner_id=? AND origin='time_travel_reflow' AND message_id IN ({placeholders})",
        (owner_id, *candidate_msg_ids),
    )
    rows = await cur.fetchall()
    covered_msgs: set[str] = set()
    mem_ids: list[str] = []
    for r in rows:
        mid = str(r[1] or "").strip()
        if mid:
            mem_ids.append(mid)
    if not mem_ids:
        return set(), []

    # 只认仍在正式表中存活的记忆，自动清理残留孤儿覆盖记录
    unique_mems = list(dict.fromkeys(mem_ids))
    mem_placeholders = ",".join("?" for _ in unique_mems)
    live_cur = await db.execute(
        f"SELECT id FROM {table} WHERE id IN ({mem_placeholders})",
        tuple(unique_mems),
    )
    live_mems = {str(r[0]) for r in await live_cur.fetchall()}
    for r in rows:
        if str(r[1] or "").strip() in live_mems:
            covered_msgs.add(str(r[0]))
    return covered_msgs, [m for m in unique_mems if m in live_mems]


async def _prepare_item_embeddings(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """在数据库写事务之外预先计算向量，避免持有 SQLite 写锁等待外部网络。"""
    from memory import _pack_embedding, get_embedding

    prepared: list[dict[str, Any]] = []
    for item in items:
        pre_model = current_embedding_model_key()
        emb = await get_embedding(item["content"])
        emb_blob = _pack_embedding(emb) if emb else None
        emb_model = embedding_model_of(emb, pre_model) if emb else ""
        prepared.append({
            **item,
            "emb": emb,
            "emb_blob": emb_blob,
            "emb_model": emb_model,
        })
    return prepared


async def _commit_reflow_atomically(
    *,
    window_id: str,
    persona_id: str,
    prepared_items: list[dict[str, Any]],
    source_start_ts: float,
    source_end_ts: float,
    uncovered_ids: list[str],
    evidence_summary: str,
    source_conv: str,
    now_ts: float,
    resolved_model: str,
    base_branch_meta: dict[str, Any],
    prev_mem_ids: list[str],
    prev_covered_ids: list[str],
) -> list[str]:
    """在单次 SQLite 事务中原子写入正式记忆、覆盖登记与窗口 branch_meta，失败全量回滚。"""
    source_msg_json = json.dumps(uncovered_ids, ensure_ascii=False)
    created_ids: list[str] = []

    async with get_db() as db:
        await ensure_coverage_schema(db)
        if persona_id == "aion":
            cols = await table_columns(db, "memories")
            for item in prepared_items:
                mem_id = f"ttm_{int(now_ts * 1000)}_{uuid.uuid4().hex[:8]}"
                insert_cols = [
                    "id", "content", "keywords", "importance", "type", "source_conv",
                    "embedding", "created_at", "source_start_ts", "source_end_ts",
                    "unresolved", "source_msg_id", "evidence_summary", "evidence_detail_level",
                ]
                insert_vals: list[Any] = [
                    mem_id, item["content"], item["keywords"], item["importance"], "daily", source_conv,
                    item["emb_blob"], now_ts, source_start_ts, source_end_ts,
                    0, source_msg_json, evidence_summary, "summary",
                ]
                if "compression_stage" in cols:
                    insert_cols.append("compression_stage")
                    insert_vals.append(0)
                if "period_kind" in cols:
                    insert_cols.append("period_kind")
                    insert_vals.append(TIME_TRAVEL_PERIOD_KIND)
                if "archive_state" in cols:
                    insert_cols.append("archive_state")
                    insert_vals.append("active")
                if "embedding_model" in cols:
                    insert_cols.append("embedding_model")
                    insert_vals.append(item["emb_model"])
                await db.execute(
                    f"INSERT INTO memories ({', '.join(insert_cols)}) VALUES ({','.join('?' for _ in insert_cols)})",
                    tuple(insert_vals),
                )
                if not item["emb"]:
                    await record_pending_vector(db, "main", mem_id, "write_time_unavailable")
                await mark_covered(
                    db, OWNER_MAIN, uncovered_ids, memory_id=mem_id, origin="time_travel_reflow", now=now_ts,
                )
                created_ids.append(mem_id)
        else:
            cols = await table_columns(db, "chatroom_memories")
            for item in prepared_items:
                mem_id = f"ttcrm_{int(now_ts * 1000)}_{uuid.uuid4().hex[:8]}"
                insert_cols = [
                    "id", "room_id", "scope", "content", "keywords", "importance",
                    "embedding", "source_start_ts", "source_end_ts", "created_at",
                    "unresolved", "source_msg_id", "memory_kind", "compression_stage",
                    "evidence_summary", "evidence_detail_level",
                ]
                insert_vals = [
                    mem_id, source_conv, "connor", item["content"], item["keywords"], item["importance"],
                    item["emb_blob"], source_start_ts, source_end_ts, now_ts,
                    0, source_msg_json, "daily", 0,
                    evidence_summary, "summary",
                ]
                if "period_kind" in cols:
                    insert_cols.append("period_kind")
                    insert_vals.append(TIME_TRAVEL_PERIOD_KIND)
                if "archive_state" in cols:
                    insert_cols.append("archive_state")
                    insert_vals.append("active")
                if "embedding_model" in cols:
                    insert_cols.append("embedding_model")
                    insert_vals.append(item["emb_model"])
                await db.execute(
                    f"INSERT INTO chatroom_memories ({', '.join(insert_cols)}) VALUES ({','.join('?' for _ in insert_cols)})",
                    tuple(insert_vals),
                )
                if not item["emb"]:
                    await record_pending_vector(db, "chatroom", mem_id, "write_time_unavailable")
                await mark_covered(
                    db, OWNER_SECOND, uncovered_ids, memory_id=mem_id, origin="time_travel_reflow", now=now_ts,
                )
                created_ids.append(mem_id)

        all_mem_ids = list(dict.fromkeys([*prev_mem_ids, *created_ids]))
        all_covered_ids = list(dict.fromkeys([*prev_covered_ids, *uncovered_ids]))
        next_meta = dict(base_branch_meta)
        tt_meta = dict(next_meta.get("time_travel") or {})
        tt_meta["reflow"] = {
            "status": "reflowed",
            "memory_ids": all_mem_ids,
            "source_msg_ids": all_covered_ids,
            "reflowed_at": now_ts,
            "model_key": resolved_model,
            "period_kind": TIME_TRAVEL_PERIOD_KIND,
        }
        next_meta["time_travel"] = tt_meta
        clean_meta = sanitize_no_credentials(next_meta)
        await db.execute(
            "UPDATE persona_lab_windows SET branch_meta=?, updated_at=? WHERE id=?",
            (json.dumps(clean_meta, ensure_ascii=False), now_ts, window_id),
        )
        await db.commit()
    return created_ids


async def reflow_time_travel_window(
    window_id: str,
    *,
    model_key: str | None = None,
    ai_call_fn=None,
) -> dict[str, Any]:
    """将时空旅行窗口中的新增重逢对话整理并回流到正式记忆库（按窗口串行加锁、幂等、单事务原子提交）。"""
    lock = _get_reflow_lock(window_id)
    async with lock:
        window = await get_lab_window(window_id)
        if not window:
            raise KeyError(f"时空旅行窗口不存在: {window_id}")
        bm = dict(window.get("branch_meta") or {})
        tt = bm.get("time_travel")
        if not isinstance(tt, dict):
            raise ValueError("该窗口不是时空旅行窗口，不支持记忆回流")

        persona_id = str(window.get("persona_id") or "").strip().lower()
        if persona_id not in ("aion", "connor"):
            raise ValueError(f"不支持的人格类型: {persona_id}")

        all_msgs = await list_lab_messages(window_id, limit=500)
        dialogue_msgs = [m for m in all_msgs if m.get("role") in ("user", "assistant")]
        snapshot_msgs = [m for m in dialogue_msgs if m.get("source") == "branch_snapshot"]
        new_msgs = [m for m in dialogue_msgs if m.get("source") != "branch_snapshot"]
        if not new_msgs:
            return {
                "status": "empty",
                "idempotent": False,
                "memory_ids": [],
                "memories": [],
                "message": "本次时空旅行还没有新增对话，无需回流记忆。",
                "window": window,
            }

        owner_id = OWNER_MAIN if persona_id == "aion" else OWNER_SECOND
        table = "memories" if persona_id == "aion" else "chatroom_memories"
        new_msg_ids = [f"lab:{m['id']}" for m in new_msgs if m.get("id")]
        existing_reflow = tt.get("reflow") if isinstance(tt.get("reflow"), dict) else {}

        # 结合 branch_meta 与数据库覆盖表校验幂等（即便上次崩溃导致元数据滞后也不会重复写入）
        async with get_db() as db:
            db_covered_msgs, db_live_mems = await _find_db_covered_reflow_state(
                db, owner_id=owner_id, table=table, candidate_msg_ids=new_msg_ids
            )
        prev_covered = set(existing_reflow.get("source_msg_ids") or []) | db_covered_msgs
        prev_mem_ids = list(dict.fromkeys([*(existing_reflow.get("memory_ids") or []), *db_live_mems]))

        if prev_mem_ids and set(new_msg_ids).issubset(prev_covered):
            return {
                "status": "already_reflowed",
                "idempotent": True,
                "memory_ids": prev_mem_ids,
                "memories": [],
                "message": "本次重逢对话已回流过，无需重复写入。",
                "window": window,
            }

        uncovered_msgs = [m for m in new_msgs if f"lab:{m['id']}" not in prev_covered]
        if not uncovered_msgs:
            uncovered_msgs = new_msgs

        wb = load_worldbook() or {}
        user_name = str(wb.get("user_name") or "用户")
        adapter = get_persona_adapter(persona_id)
        ai_name = adapter.get_display_name()

        mode = str(tt.get("mode") or "original")
        mode_label = "原时空" if mode == "original" else "望后"
        anchor_date = str(tt.get("anchor_date") or "")
        if not anchor_date and tt.get("anchor_ts"):
            anchor_date = datetime.fromtimestamp(float(tt["anchor_ts"])).strftime("%Y-%m-%d")
        src_title = str(bm.get("source_window_title") or "历史私聊")
        prefix = f"【时空旅行·{mode_label}｜节点 {anchor_date or '历史'}】"

        prompt = build_time_travel_reflow_prompt(
            ai_name=ai_name,
            user_name=user_name,
            mode_label=mode_label,
            anchor_date=anchor_date,
            source_window_title=src_title,
            snapshot_messages=snapshot_msgs,
            new_messages=uncovered_msgs,
        )

        resolved_model = _resolve_reflow_model_key(window, model_key)
        caller = ai_call_fn or simple_ai_call
        raw_reply = await caller(
            [{"role": "user", "content": prompt}],
            resolved_model,
            temperature=0.3,
            max_tokens=1200,
        )
        parsed = extract_json_value(raw_reply) if raw_reply else None
        fallback_text = f"与{user_name}回到 {anchor_date or '过往'} 的节点（「{src_title}」）重新聊了 {len(uncovered_msgs)} 句新对话。"
        items = _normalize_reflow_items(parsed, prefix=prefix, fallback_summary=fallback_text)

        prepared_items = await _prepare_item_embeddings(items)
        now_ts = time.time()
        source_start_ts = float(uncovered_msgs[0].get("created_at") or now_ts)
        source_end_ts = float(uncovered_msgs[-1].get("created_at") or now_ts)
        uncovered_ids = [f"lab:{m['id']}" for m in uncovered_msgs if m.get("id")]
        evidence_summary = (
            f"时空旅行（{mode_label}）｜历史节点：{anchor_date or '未知'}（{src_title}）｜"
            f"穿越分支窗口：{window_id}｜实际发生：{datetime.fromtimestamp(now_ts).strftime('%Y-%m-%d %H:%M')}"
        )
        source_conv = f"time_travel:{window_id}"

        created_ids = await _commit_reflow_atomically(
            window_id=window_id,
            persona_id=persona_id,
            prepared_items=prepared_items,
            source_start_ts=source_start_ts,
            source_end_ts=source_end_ts,
            uncovered_ids=uncovered_ids,
            evidence_summary=evidence_summary,
            source_conv=source_conv,
            now_ts=now_ts,
            resolved_model=resolved_model,
            base_branch_meta=bm,
            prev_mem_ids=prev_mem_ids,
            prev_covered_ids=list(prev_covered),
        )
        updated_window = await get_lab_window(window_id)
        return {
            "status": "reflowed",
            "idempotent": False,
            "memory_ids": created_ids,
            "all_memory_ids": list(dict.fromkeys([*prev_mem_ids, *created_ids])),
            "memories": items,
            "message": f"已将本次重逢整理为 {len(created_ids)} 条正式记忆（不参与自动压缩，可随时撤销）。",
            "window": updated_window,
        }


async def revoke_time_travel_reflow(window_id: str) -> dict[str, Any]:
    """按窗口串行加锁，单事务原子撤销该时空旅行窗口已回流的正式记忆、覆盖登记与元数据。"""
    lock = _get_reflow_lock(window_id)
    async with lock:
        window = await get_lab_window(window_id)
        if not window:
            raise KeyError(f"时空旅行窗口不存在: {window_id}")
        bm = dict(window.get("branch_meta") or {})
        tt = bm.get("time_travel")
        if not isinstance(tt, dict):
            raise ValueError("该窗口不是时空旅行窗口")

        persona_id = str(window.get("persona_id") or "").strip().lower()
        owner_id = OWNER_MAIN if persona_id == "aion" else OWNER_SECOND
        table = "memories" if persona_id == "aion" else "chatroom_memories"

        all_msgs = await list_lab_messages(window_id, limit=500)
        window_msg_ids = [
            f"lab:{m['id']}"
            for m in all_msgs
            if m.get("role") in ("user", "assistant") and m.get("source") != "branch_snapshot" and m.get("id")
        ]
        existing_reflow = tt.get("reflow") if isinstance(tt.get("reflow"), dict) else {}
        meta_mem_ids = [str(mid).strip() for mid in (existing_reflow.get("memory_ids") or []) if str(mid).strip()]

        now_ts = time.time()
        deleted = 0
        async with get_db() as db:
            await ensure_coverage_schema(db)
            _, db_live_mems = await _find_db_covered_reflow_state(
                db, owner_id=owner_id, table=table, candidate_msg_ids=window_msg_ids
            )
            all_target_mem_ids = list(dict.fromkeys([*meta_mem_ids, *db_live_mems]))
            if not all_target_mem_ids:
                return {
                    "status": "nothing_to_revoke",
                    "deleted_count": 0,
                    "message": "当前没有可撤销的回流记忆。",
                    "window": window,
                }

            placeholders = ",".join("?" for _ in all_target_mem_ids)
            cur = await db.execute(f"DELETE FROM {table} WHERE id IN ({placeholders})", tuple(all_target_mem_ids))
            deleted = max(0, int(cur.rowcount or 0))
            await db.execute(
                f"DELETE FROM memory_message_coverage WHERE memory_id IN ({placeholders})",
                tuple(all_target_mem_ids),
            )
            if window_msg_ids:
                msg_ph = ",".join("?" for _ in window_msg_ids)
                await db.execute(
                    f"DELETE FROM memory_message_coverage WHERE owner_id=? AND origin='time_travel_reflow' AND message_id IN ({msg_ph})",
                    (owner_id, *window_msg_ids),
                )

            next_meta = dict(bm)
            tt_meta = dict(next_meta.get("time_travel") or {})
            tt_meta["reflow"] = {
                "status": "revoked",
                "memory_ids": [],
                "source_msg_ids": [],
                "revoked_at": now_ts,
            }
            next_meta["time_travel"] = tt_meta
            clean_meta = sanitize_no_credentials(next_meta)
            await db.execute(
                "UPDATE persona_lab_windows SET branch_meta=?, updated_at=? WHERE id=?",
                (json.dumps(clean_meta, ensure_ascii=False), now_ts, window_id),
            )
            await db.commit()

        updated_window = await get_lab_window(window_id)
        return {
            "status": "revoked",
            "deleted_count": deleted,
            "message": f"已撤销 {deleted} 条回流记忆，聊天原文仍保留在时空旅行分支中。",
            "window": updated_window,
        }
