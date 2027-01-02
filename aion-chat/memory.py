"""
向量记忆库：embedding、recall、手动总结、本地前置路由
"""

import memory_store
import residents
import resident_scenes as scenes
from reply_timing import timed
from collections import OrderedDict
import contextlib
import hashlib
import weakref
from uuid import uuid4
import json, time, struct, math, asyncio, re, os
from datetime import datetime, timedelta

import aiosqlite, httpx

try:
    import numpy as _np
except ImportError:
    _np = None

from http_pool import acquire_http_client

from config import get_key, get_sentinel_config, get_embedding_config, load_worldbook, load_digest_anchor, save_digest_anchor, DEFAULT_MODEL
from database import get_db
from model_json import extract_digest_json_object, extract_json_object
from memory_coverage import (
    OWNER_MAIN,
    filter_uncovered_messages,
    mark_covered,
)
from memory_fts import _is_locked_error, _temporary_busy_timeout, search_records_fts, search_records_fts_readonly
from memory_recall_budget import RecallBudget, run_recall
from memory_ranking import (
    DEFAULT_MEMORY_OVERLAP_THRESHOLD,
    DEFAULT_RECALL_THRESHOLD,
    _CHATROOM_SELF_EN_TOKENS,
    _DATE_KEYWORD_RE,
    _DEDUPE_BOILERPLATE_RE,
    _DEDUPE_DATE_PREFIX_RE,
    _ENGLISH_STOPWORDS,
    _GENERIC_KEYWORDS,
    _IMAGE_PLACEHOLDER_RE,
    _KEYWORD_WRAP_RE,
    _MAIN_SELF_EN_TOKENS,
    _PARTICIPANT_SELF_EN_TOKENS,
    _TIMELINE_META_TAG_RE,
    _TIMELINE_SCENE_PREFIX_RE,
    _TIMELINE_SPEAKER_PREFIX_RE,
    _build_keyword_df,
    _filter_salient_recall,
    _is_user_timeline_entry,
    _keyword_match_score,
    _memory_char_ngrams,
    _parse_memory_keywords,
    _reverse_keyword_match_score,
    any_memory_overlap,
    clean_timeline_query_text,
    dedupe_memories,
    memories_content_overlap,
    sanitize_fts_query_for_recall,
    score_and_rank_memories,
    select_recalled_memories,
)
from memory_vectors import (
    _EMBEDDING_CACHE_MAX,
    _EMBEDDING_CACHE_TTL_SECONDS,
    _embedding_cache,
    _embedding_cache_key,
    _embedding_clients,
    _embedding_inflight,
    _fetch_embedding_once,
    _get_embedding_client,
    _native_gemini_proxy,
    _pack_embedding,
    _unpack_embedding,
    _valid_float32_blobs,
    backfill_missing_vectors,
    batch_cosine_matrix as _mv_batch_cosine_matrix,
    batch_cosine_similarities as _mv_batch_cosine_similarities,
    clear_embedding_cache,
    clear_pending_vector,
    clear_vector_index_cache,
    close_embedding_client,
    cosine_similarity as _mv_cosine_similarity,
    current_embedding_model_key,
    embedding_model_compatible,
    embedding_model_of,
    find_missing_vector_rows,
    _row_is_active_for_store,
    get_embedding as _mv_get_embedding,
    get_vector_index,
    record_pending_vector,
    table_columns as _mv_table_columns,
    update_memory_embedding,
)
from memory_write_policy import LONG_TERM_MEMORY_VOICE
from ws import manager
from system_logs import (
    logged_ai_call,
    record_generation_params,
    record_runtime_info,
    record_sent_messages,
    update_runtime_info,
)

# ── 向量工具 ──────────────────────────────────────
EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMS = 3072


def _connor_display_name() -> str:
    try:
        from chatroom import load_chatroom_config
        return load_chatroom_config().get("connor_name") or "第二AI"
    except Exception:
        return "第二AI"


def _json_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        return []
    text = value.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return [text]


def _source_ids_for_memory(mem: dict) -> list[str]:
    ids = []
    source_conv = mem.get("source_conv") or ""
    for raw in _json_list(mem.get("source_msg_id")):
        source_id = str(raw).strip()
        if not source_id:
            continue
        if ":" not in source_id:
            prefix = "chatroom" if str(source_conv).startswith("chatroom:") else "private"
            source_id = f"{prefix}:{source_id}"
        ids.append(source_id)
    return ids


SUMMARY_MEMORY_TYPES = {"digest", "seeky_digest", "seeky_compressed", "daily"}
LONG_TERM_MEMORY_TYPE = "important"


async def insert_private_memory_records(
    db, conv_id, user_msg_id, ai_msg_id, reply_ts, records,
    *, cover: bool = True, source_label: str | None = None,
):
    memory_store.coverage_actor(OWNER_MAIN)
    if not records:
        return []

    sources = [source_label or f"private:{ai_msg_id}"]
    start_ts = reply_ts
    if user_msg_id:
        cursor = await db.execute(
            "SELECT created_at FROM messages WHERE id=? AND conv_id=? AND role='user'",
            (user_msg_id, conv_id),
        )
        user_row = await cursor.fetchone()
        if user_row:
            sources.insert(0, f"private:{user_msg_id}")
            start_ts = min(user_row[0], reply_ts)

    source_json = json.dumps(sources)
    saved = []
    for kind, content, vector in records:
        mem_id = f"mem_{uuid4().hex}"
        # 主库用 type 表示分类；显式录入不再一律当「长期重要」。
        mem_type = {"daily": "daily", "long_term": "important", "friend": "friend"}.get(
            kind, "daily",
        )
        await db.execute(
            "INSERT INTO memories (id, content, type, created_at, source_conv, embedding, keywords, "
            "importance, source_start_ts, source_end_ts, unresolved, source_msg_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (mem_id, content, mem_type, reply_ts, conv_id, _pack_embedding(vector) if vector else None,
             "", 0.5, start_ts, reply_ts, 0, source_json),
        )
        saved.append({
            "id": mem_id, "content": content, "type": mem_type, "created_at": reply_ts,
            "keywords": "", "importance": 0.5, "source_start_ts": start_ts,
            "source_end_ts": reply_ts, "source_msg_id": source_json,
            "memory_kind": memory_kind_for_type(mem_type),
            "memory_kind_label": memory_kind_label(mem_type),
        })
        # 登记这轮消息已被覆盖，digest 再次取数时跳过，避免同一段对话被记两遍。
        # 听歌在场记忆是额外一层，不把整轮对话标成已覆盖。
        if not cover:
            continue
        await mark_covered(
            db, OWNER_MAIN, sources, memory_id=mem_id, origin="explicit", now=reply_ts,
        )
    return saved


def memory_kind_for_type(memory_type: str) -> str:
    """Keep social memories separate from daily summaries and important memories."""
    if str(memory_type or '').strip().lower() == 'friend':
        return 'friend'
    if str(memory_type or '').strip().lower() == 'lan_thought':
        return 'lan_thought'
    return "daily" if str(memory_type or "").strip().lower() in SUMMARY_MEMORY_TYPES else "long_term"


def memory_kind_label(memory_type: str) -> str:
    return {'daily':'日常', 'long_term':'长期重要', 'friend':'朋友记忆', 'lan_thought':'岚的想法'}[memory_kind_for_type(memory_type)]


def _clean_evidence_summary(value, limit: int = 900) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit]


def _coerce_ts(value) -> float | None:
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    return ts if ts > 0 else None


def _format_ts_label(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _thought_kind(mem: dict | None) -> str:
    if not isinstance(mem, dict):
        return ""
    for key in ("memory_kind", "type"):
        val = str(mem.get(key) or "").strip().lower()
        if val in ("lan_thought", "lumi_thought"):
            return val
    return ""


def thought_actor_label(thought_kind: str) -> str:
    kind = str(thought_kind or "").strip().lower()
    if kind not in ("lan_thought", "lumi_thought"):
        return ""
    ai_name = ""
    companion_name = ""
    try:
        from chatroom import get_chatroom_names
        _, ai_name, companion_name = get_chatroom_names()
    except Exception:
        pass
    ai_clean = str(ai_name or "").strip()
    if not ai_clean or ai_clean == "AI":
        ai_clean = "岚"
    comp_clean = str(companion_name or "").strip()
    if not comp_clean or comp_clean == "第二AI":
        comp_clean = "Lumi"
    return ai_clean if kind == "lan_thought" else comp_clean


def strip_thought_content_prefix(content: str, thought_kind: str) -> str:
    text = str(content or "").strip()
    kind = str(thought_kind or "").strip().lower()
    prefixes: list[str] = []
    if kind == "lan_thought":
        for p in (f"{thought_actor_label('lan_thought')}的想法：", "岚的想法："):
            if p and p not in prefixes:
                prefixes.append(p)
    elif kind == "lumi_thought":
        for p in (f"{thought_actor_label('lumi_thought')}的想法：", "Lumi的想法：", "Lumi 的想法："):
            if p and p not in prefixes:
                prefixes.append(p)
    else:
        return text
    for p in prefixes:
        if text.startswith(p):
            stripped = text[len(p):].strip()
            return stripped or text
    return text


def _parse_thought_edit_times(raw) -> list[float]:
    if raw is None:
        return []
    vals = []
    if isinstance(raw, list):
        vals = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
            vals = parsed if isinstance(parsed, list) else [parsed]
        except Exception:
            vals = [text]
    else:
        vals = [raw]
    out: list[float] = []
    for item in vals:
        ts = _coerce_ts(item)
        if ts is not None:
            out.append(ts)
    return out


def _extract_thought_edit_times(mem: dict, base_ts: float | None = None) -> list[float]:
    if not isinstance(mem, dict):
        return []
    base = base_ts if base_ts is not None else (_coerce_ts(mem.get("source_start_ts")) or _coerce_ts(mem.get("created_at")))
    edits = _parse_thought_edit_times(mem.get("thought_edit_times"))
    if not edits:
        end = _coerce_ts(mem.get("source_end_ts"))
        if end is not None and (base is None or end >= base + 60):
            edits = [end]
    return sorted(edits)


def _format_thought_time_label(base_ts: float | None, edits: list[float]) -> str:
    parts: list[str] = []
    if base_ts:
        parts.append(f"建于 {_format_ts_label(base_ts)}")
    total_edits = len(edits)
    unique_edit_labels: list[str] = []
    seen_labels: set[str] = set()
    for ts in edits:
        lbl = _format_ts_label(ts)
        if lbl in seen_labels:
            continue
        seen_labels.add(lbl)
        unique_edit_labels.append(lbl)
    if total_edits > 0 and unique_edit_labels:
        if total_edits <= 5:
            parts.append("改于 " + "、".join(unique_edit_labels))
        else:
            parts.append(f"共改{total_edits}次，近期改于 " + "、".join(unique_edit_labels[-4:]))
    return "，".join(parts)


async def _table_columns(db: aiosqlite.Connection, table_name: str) -> set[str]:
    if table_name not in ("memories", "chatroom_memories"):
        raise ValueError(f"Unsupported table: {table_name}")
    return await _mv_table_columns(db, table_name)


def _memory_time_payload(mem: dict) -> dict:
    start = _coerce_ts(mem.get("source_start_ts"))
    end = _coerce_ts(mem.get("source_end_ts"))
    created = _coerce_ts(mem.get("created_at"))
    if _thought_kind(mem):
        base_ts = start or created
        edits = _extract_thought_edit_times(mem, base_ts)
        label = _format_thought_time_label(base_ts, edits)
        candidates = [t for t in ([base_ts] + edits) if t]
        latest = max(candidates) if candidates else None
        return {
            "memory_time": latest,
            "memory_time_end": latest,
            "memory_time_label": label,
            "thought_edit_times": edits,
        }
    if start:
        if end and abs(end - start) >= 60:
            if datetime.fromtimestamp(start).date() == datetime.fromtimestamp(end).date():
                label = (
                    f"发生：{_format_ts_label(start)}-"
                    f"{datetime.fromtimestamp(end).strftime('%H:%M')}"
                )
            else:
                label = f"发生：{_format_ts_label(start)} 至 {_format_ts_label(end)}"
        else:
            label = f"发生：{_format_ts_label(start)}"
        return {"memory_time": start, "memory_time_end": end or start, "memory_time_label": label}
    if created:
        return {"memory_time": created, "memory_time_end": created, "memory_time_label": f"记录：{_format_ts_label(created)}"}
    return {"memory_time": None, "memory_time_end": None, "memory_time_label": ""}


def memory_within_cutoff(mem: dict, max_ts: float | None) -> bool:
    """严格防剧透过滤：记忆卡结束时间（含想法卡最后编辑时间）必须 <= max_ts。"""
    if max_ts is None:
        return True
    try:
        cutoff = float(max_ts)
    except (TypeError, ValueError):
        return True
    tinfo = _memory_time_payload(mem)
    candidates = [
        ts
        for ts in (
            _coerce_ts(mem.get("source_end_ts")),
            _coerce_ts(tinfo.get("memory_time_end")),
            _coerce_ts(tinfo.get("memory_time")),
            _coerce_ts(mem.get("source_start_ts")),
        )
        if ts is not None
    ]
    # 压缩引用可能只覆盖周期的前几天，周/月卡还必须等整个周期结束。
    if mem.get("period_kind") in ("week", "month"):
        period_end = _coerce_ts(mem.get("period_end_ts"))
        if period_end is None or period_end > cutoff:
            return False
    if candidates:
        return max(candidates) <= cutoff
    created = _coerce_ts(mem.get("created_at"))
    if created is not None:
        return created <= cutoff
    return True


def format_thought_card_line(
    mem: dict,
    *,
    limit: int | None = None,
    unresolved: bool = False,
) -> tuple[str, dict]:
    tkind = _thought_kind(mem)
    speaker = thought_actor_label(tkind)
    body = strip_thought_content_prefix(mem.get("content") or "", tkind)
    if limit is not None and len(body) > limit:
        body = body[:limit].rstrip() + "..."
    tinfo = _memory_time_payload(mem)
    tlabel = mem.get("memory_time_label") or tinfo.get("memory_time_label") or ""
    head = f"来自{speaker}的长期想法（{tlabel}）：{body}" if tlabel else f"来自{speaker}的长期想法：{body}"
    line = f"📌 {head}（还没做/还没去）" if unresolved else f"- {head}"
    return line, tinfo


def _memory_line_with_evidence(mem: dict, limit: int | None = None) -> str:
    if _thought_kind(mem):
        return format_thought_card_line(mem, limit=limit, unresolved=False)[0]
    content = str(mem.get("content") or "").strip()
    if limit is not None and len(content) > limit:
        content = content[:limit].rstrip() + "..."
    time_label = mem.get("memory_time_label") or _memory_time_payload(mem).get("memory_time_label")
    if time_label:
        content = _LEADING_DATE_RE.sub("", content, count=1).strip()
    return f"- 记忆（{time_label}）：{content}" if time_label else f"- 记忆：{content}"


def format_recalled_memories_for_prompt(memories: list[dict], limit: int | None = None) -> str:
    return "\n".join(_memory_line_with_evidence(mem, limit) for mem in memories)


async def _fetch_source_rows_by_ids(source_ids: list[str], user_name: str, ai_name: str) -> list[dict]:
    rows = []
    try:
        from chatroom import get_chatroom_names
        chat_user_name, chat_ai_name, companion_name = get_chatroom_names()
    except Exception:
        chat_user_name, chat_ai_name, companion_name = user_name, ai_name, "第二AI"
    chat_name_map = {"user": chat_user_name, "aion": chat_ai_name, "connor": companion_name}
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        for source_id in source_ids:
            if ":" not in source_id:
                continue
            prefix, raw_id = source_id.split(":", 1)
            if prefix == "private":
                cur = await db.execute(
                    "SELECT id, role, content, created_at FROM messages WHERE id=? "
                    "AND role IN ('user','assistant','system')",
                    (raw_id,),
                )
                row = await cur.fetchone()
                if row and (row["role"] != "system" or source_id in await memory_store.cellar_event_source_ids(db, [source_id])):
                    rows.append({
                        "id": f"private:{row['id']}",
                        "name": (
                            memory_store.CELLAR_EVENT_SOURCE_NAME if row["role"] == "system"
                            else user_name if row["role"] == "user" else ai_name
                        ),
                        "content": row["content"],
                        "created_at": row["created_at"],
                    })
            elif prefix == "chatroom":
                cur = await db.execute(
                    "SELECT id, sender, content, created_at FROM chatroom_messages m WHERE id=? "
                    f"AND {scenes.source_filter(residents.PRIMARY)}",
                    (raw_id,),
                )
                row = await cur.fetchone()
                if row and (row["sender"] != "system" or source_id in await memory_store.cellar_event_source_ids(db, [source_id])):
                    rows.append({
                        "id": f"chatroom:{row['id']}",
                        "name": (
                            memory_store.CELLAR_EVENT_SOURCE_NAME if row["sender"] == "system"
                            else residents.display_name(row["sender"], chat_name_map)
                        ),
                        "content": row["content"],
                        "created_at": row["created_at"],
                    })
            elif prefix == "lab":
                cur = await db.execute(
                    "SELECT id, role, content, created_at FROM persona_lab_messages WHERE id=?",
                    (raw_id,),
                )
                row = await cur.fetchone()
                if row:
                    rows.append({
                        "id": f"lab:{row['id']}",
                        "name": user_name if row["role"] == "user" else ai_name,
                        "content": row["content"],
                        "created_at": row["created_at"],
                    })
    order = {source_id: i for i, source_id in enumerate(source_ids)}
    rows.sort(key=lambda r: (order.get(r["id"], 9999), r["created_at"]))
    return rows


def _format_raw_evidence_block(
    mem: dict, rows: list[dict], limit: int = 700, *, label: str = "来源原文："
) -> str:
    head = _memory_line_with_evidence(mem)
    lines = [head, f"  {label}"]
    for row in rows:
        ts = datetime.fromtimestamp(float(row["created_at"])).strftime("%m-%d %H:%M")
        text = re.sub(r"\s+", " ", str(row.get("content") or "")).strip()
        lines.append(f"  - [{ts}] {row.get('name', '')}: {text[:limit]}")
    return "\n".join(lines)


def _pack_embedding(values: list[float]) -> bytes:
    return struct.pack(f'{len(values)}f', *values)


def _unpack_embedding(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f'{n}f', blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    return _mv_cosine_similarity(a, b, np_mod=_np)


def batch_cosine_similarities(query_vec, blobs) -> list[float]:
    """批量计算单个查询向量与一组打包 float32 embedding blob 的余弦相似度。"""
    return _mv_batch_cosine_similarities(query_vec, blobs, np_mod=_np)


def batch_cosine_matrix(query_vecs, blobs) -> dict[tuple[int, int], float]:
    """批量计算多个查询向量与一组打包 embedding blob 的余弦相似度映射 {(row_idx, query_idx): score}。"""
    return _mv_batch_cosine_matrix(query_vecs, blobs, np_mod=_np)


async def get_embedding(text: str, *, timeout: float | None = None) -> list[float] | None:
    """聊天召回可指定总等待上限；后台写入沿用客户端的 30 秒超时。"""
    return await _mv_get_embedding(
        text,
        timeout=timeout,
        get_config=get_embedding_config,
        httpx_module=httpx,
    )


# ── 关键词匹配、RRF 排序与去重逻辑已抽离至 memory_ranking.py（顶部保留向后兼容导出） ──


# ── 记忆召回（向量 + 词法/FTS + RRF + 时间意图 综合评分）────
def worldbook_anchor_memory_ids(persona: str | None) -> set[str]:
    """只识别人设中正式列出的 Anchor，跳过正文里随口提到的编号。"""
    numbers = re.findall(r"(?m)^[ \t]*NA-([0-9]{2})[ \t]*[｜|]", persona or "")
    return {f"mem_lan_na{number}" for number in numbers}


def _main_fetch_rows_builder(current_model: str):
    async def _fetch_rows(db) -> list[dict]:
        db.row_factory = aiosqlite.Row
        mem_cols = await _table_columns(db, "memories")
        opt_cols = [
            c for c in (
                "embedding_model",
                "compression_stage",
                "period_kind",
                "period_end_ts",
                "compression_batch_id",
                "thought_edit_times",
            )
            if c in mem_cols
        ]
        opt_sql = (", " + ", ".join(opt_cols)) if opt_cols else ""
        cur = await db.execute(
            f"SELECT id, content, type, created_at, source_conv, embedding, keywords, importance, "
            f"source_start_ts, source_end_ts, source_msg_id, evidence_summary{opt_sql} "
            "FROM memories WHERE COALESCE(archive_state,'active')='active'"
        )
        raw_rows = await cur.fetchall()
        rows: list[dict] = []
        for row in raw_rows:
            d = dict(row)
            blob = d.get("embedding")
            stored_model = d.get("embedding_model")
            d["_has_vector"] = bool(
                isinstance(blob, (bytes, bytearray, memoryview))
                and len(blob) > 0
                and len(blob) % 4 == 0
                and embedding_model_compatible(stored_model, current_model)
            )
            rows.append(d)
        return rows

    return _fetch_rows


@timed("main_recall")
async def recall_memories(query_text: str, query_keywords: list[str] = None,
                          top_k: int = 5, threshold: float = DEFAULT_RECALL_THRESHOLD, *,
                          worldbook_persona: str | None = None,
                          exclude_ids: set[str] | None = None,
                          recall_trace=None,
                          max_ts: float | None = None, extra_matches: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """
    综合评分 = 向量相似度 + 词法/FTS 命中 + RRF 融合 + 时间意图 + 重要度。
    当 query embedding 超时/失败时自动降级为关键词/FTS 词法召回，避免完全失忆。
    返回 (matched, debug_top6): matched 为达标且去重后的结果, debug_top6 为得分最高的前6条（含未达标）
    """
    return await run_recall(
        lambda budget: _recall_memories(
            query_text, query_keywords, top_k, threshold,
            worldbook_persona=worldbook_persona, exclude_ids=exclude_ids,
            recall_trace=recall_trace, budget=budget, max_ts=max_ts, extra_matches=extra_matches,
        ),
        empty_result=([], []),
    )


async def _recall_memories(
    query_text: str, query_keywords: list[str] | None, top_k: int, threshold: float, *,
    worldbook_persona: str | None, exclude_ids: set[str] | None, recall_trace,
    budget: RecallBudget, max_ts: float | None = None, extra_matches: list[dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    if recall_trace is not None:
        if recall_trace.store == "main":
            recall_trace.attempted = True
        else:
            recall_trace = None
    clean_query = clean_timeline_query_text(query_text) or str(query_text or "").strip()
    anchor_excluded = worldbook_anchor_memory_ids(worldbook_persona)
    if query_keywords is None:
        query_keywords = []
    model_key = current_embedding_model_key()
    query_vec = await budget.embedding(get_embedding, clean_query)
    if query_vec:
        model_key = embedding_model_of(query_vec, model_key)
    fts_query = sanitize_fts_query_for_recall(
        clean_query, query_keywords, exclude_en_tokens=_MAIN_SELF_EN_TOKENS
    )

    fts_scores: dict[str, float] = {}
    dirty_ids: set[str] = set()
    fts_ready = False
    read_timeout_ms = budget.sqlite_timeout_ms(120 if not query_vec else 250)
    try:
        async with get_db() as db:
            async with _temporary_busy_timeout(db, read_timeout_ms), budget.guard_sqlite(db):
                all_rows, all_sims, _missing_count = await get_vector_index().load_and_score(
                    db,
                    store_key="main",
                    current_model=model_key,
                    query_vec=query_vec,
                    fetch_rows_fn=_main_fetch_rows_builder(model_key),
                    np_mod=_np,
                )
                if anchor_excluded or max_ts is not None:
                    filtered_rows: list[dict] = []
                    filtered_sims: list[float] = []
                    for row, sim in zip(all_rows, all_sims):
                        if anchor_excluded and row.get("id") in anchor_excluded:
                            continue
                        if not memory_within_cutoff(row, max_ts):
                            continue
                        filtered_rows.append(row)
                        filtered_sims.append(sim)
                else:
                    filtered_rows, filtered_sims = all_rows, all_sims

                if not filtered_rows:
                    return [], []

                if fts_query:
                    fts_timeout_ms = budget.sqlite_timeout_ms(read_timeout_ms)
                    try:
                        fts_scores, dirty_ids, fts_ready = await search_records_fts_readonly(
                            db,
                            "main",
                            fts_query,
                            archive_state="active",
                            limit=50,
                            timeout_ms=fts_timeout_ms,
                        )
                    except Exception:
                        fts_scores, dirty_ids, fts_ready = {}, set(), False
    except aiosqlite.OperationalError as e:
        low = str(e).lower()
        if "no such table" in low or _is_locked_error(e):
            return [], []
        raise

    all_scored, passed = score_and_rank_memories(
        filtered_rows,
        clean_query=clean_query,
        query_keywords=query_keywords,
        query_vec=query_vec,
        vec_sims=filtered_sims,
        fts_scores=fts_scores,
        fts_query=fts_query,
        fts_unavailable=bool(fts_query and not fts_ready),
        dirty_ids=dirty_ids,
        exclude_en_tokens=_MAIN_SELF_EN_TOKENS,
        threshold=threshold,
        time_payload_fn=_memory_time_payload,
        recall_trace=recall_trace,
        check_deadline=budget.check,
    )
    debug_top6 = all_scored[:6]
    matched = dedupe_memories(
        passed, exclude_ids=exclude_ids, recall_trace=recall_trace, check_deadline=budget.check,
    )
    if extra_matches is not None:
        extra_matches.extend(matched[top_k:2 * top_k])
    return matched[:top_k], debug_top6


def _select_lineage_source_rows(
    rows: list[dict],
    keywords: list[str] | None,
    limit: int = 8,
    *,
    allow_unmatched: bool = True,
) -> list[dict]:
    """压缩血缘跨越多条对话时，优先筛选命中关键词的原文；近似来源严禁无匹配回退。"""
    kw_lower = [str(k).strip().lower() for k in (keywords or []) if str(k).strip()]
    if allow_unmatched and len(rows) <= limit:
        return rows
    if kw_lower:
        matched = [
            row for row in rows
            if any(kw in str(row.get("content") or "").lower() for kw in kw_lower)
        ]
        if matched:
            return matched[:limit]
    return rows[:limit] if allow_unmatched else []


def _normalize_lineage_msg_id(target: str, mem: dict, value) -> str:
    source_id = str(value or "").strip()
    if not source_id:
        return ""
    if ":" not in source_id:
        prefix = (
            "chatroom"
            if target == "chatroom" or str(mem.get("source_conv") or "").startswith("chatroom:")
            else "private"
        )
        return f"{prefix}:{source_id}"
    return source_id


async def _resolve_lineage_source_groups(
    target: str, mem: dict, local_get_db
) -> tuple[list[str], list[str]]:
    """分别收集精确血缘与旧批次近似血缘的消息 ID，避免混同为精确原文。"""
    mem_id = str(mem.get("id") or "").strip()
    if not mem_id:
        return [], []
    try:
        import database as _database_mod
        from memory_compression import resolve_source_memories

        db_override = local_get_db if local_get_db is not _database_mod.get_db else None
        originals = await resolve_source_memories(target, mem_id, db_getter=db_override)
    except Exception:
        return [], []

    exact_ids: list[str] = []
    approx_ids: list[str] = []
    for item in originals:
        bucket = exact_ids if item.get("lineage_exact", True) else approx_ids
        for value in _json_list(item.get("source_msg_id")):
            norm_id = _normalize_lineage_msg_id(target, item, value)
            if norm_id and norm_id not in bucket:
                bucket.append(norm_id)
    approx_ids = [sid for sid in approx_ids if sid not in set(exact_ids)]
    return exact_ids, approx_ids


def _evidence_filter_keywords(mem: dict, keywords: list[str] | None) -> list[str]:
    cleaned = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if cleaned:
        return cleaned
    return [k for k in _parse_memory_keywords(mem.get("keywords")) if k]


async def _resolve_lineage_source_ids(target: str, mem: dict, local_get_db) -> list[str]:
    """当压缩卡片自身未直挂 source_msg_id 时，沿冷档案血缘找回底层消息 ID。"""
    exact_ids, approx_ids = await _resolve_lineage_source_groups(target, mem, local_get_db)
    return list(dict.fromkeys([*exact_ids, *approx_ids]))


# ── 记忆证据：优先精确原文，旧数据回退范围筛选 ─────────────
@timed("memory_sources")
async def fetch_source_details(
    memories: list[dict],
    keywords: list[str],
    *,
    max_ts: float | None = None,
) -> str:
    """
    优先按 source_msg_id 返回这条记忆真正挂载的来源原文。
    旧记忆没有精确 source id 时，再按 source 时间范围和关键词回退追溯原文。
    """
    if not memories:
        return ""

    cutoff = float(max_ts) if max_ts is not None else None

    def _filter_rows_by_cutoff(rows_list: list[dict]) -> list[dict]:
        if cutoff is None:
            return rows_list
        return [
            r for r in rows_list
            if r.get("created_at") is None or float(r["created_at"]) <= cutoff
        ]

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    evidence_blocks = []
    fallback_memories = []
    for mem in memories:
        if cutoff is not None and not memory_within_cutoff(mem, cutoff):
            continue
        if str(mem.get('id','')).startswith('extmem_'):
            evidence_blocks.append('[外出回忆来源]\n' + str(mem.get('evidence_summary') or '来源原文未保留'))
            continue
        source_ids = _source_ids_for_memory(mem)
        if source_ids:
            rows = _filter_rows_by_cutoff(await _fetch_source_rows_by_ids(source_ids, user_name, ai_name))
            if rows:
                evidence_blocks.append(_format_raw_evidence_block(mem, rows))
                continue
        exact_ids, approx_ids = await _resolve_lineage_source_groups("main", mem, get_db)
        if exact_ids or approx_ids:
            filter_kws = _evidence_filter_keywords(mem, keywords)
            if exact_ids:
                exact_rows = _filter_rows_by_cutoff(await _fetch_source_rows_by_ids(exact_ids, user_name, ai_name))
                exact_rows = _select_lineage_source_rows(exact_rows, filter_kws, allow_unmatched=True)
                if exact_rows:
                    evidence_blocks.append(_format_raw_evidence_block(mem, exact_rows))
            if approx_ids:
                approx_rows = _filter_rows_by_cutoff(await _fetch_source_rows_by_ids(approx_ids, user_name, ai_name))
                approx_rows = _select_lineage_source_rows(approx_rows, filter_kws, allow_unmatched=False)
                if approx_rows:
                    evidence_blocks.append(
                        _format_raw_evidence_block(
                            mem, approx_rows, label="旧批次中按主题找到的原文（非精确关联）："
                        )
                    )
            continue
        fallback_memories.append(mem)

    if not fallback_memories or not keywords:
        return "\n\n".join(evidence_blocks)

    kw_lower = [k.lower() for k in keywords if k.strip()]
    if not kw_lower:
        return "\n\n".join(evidence_blocks)

    for mem in fallback_memories:
        start_ts = mem.get("source_start_ts")
        end_ts = mem.get("source_end_ts")
        if not start_ts or not end_ts:
            print(f"[source_detail] 跳过无时间范围的记忆: {mem.get('id','?')}")
            continue
        if cutoff is not None:
            end_ts = min(float(end_ts), cutoff)
            if float(start_ts) > end_ts:
                continue
        seen = set()
        matched_rows = []
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            # 私聊消息
            cur = await db.execute(
                "SELECT role, content, created_at FROM messages "
                "WHERE role IN ('user','assistant') AND created_at >= ? AND created_at <= ? "
                "ORDER BY created_at ASC",
                (start_ts, end_ts)
            )
            rows = list(await cur.fetchall())
            # 群聊消息
            cur = await db.execute(
                "SELECT id FROM chatroom_rooms WHERE type = 'group' ORDER BY updated_at DESC LIMIT 1"
            )
            group_room = await cur.fetchone()
            if group_room:
                cur = await db.execute(
                    "SELECT sender, content, created_at FROM chatroom_messages m "
                    f"WHERE {scenes.source_filter(residents.PRIMARY)} AND room_id = ? "
                    "AND created_at >= ? AND created_at <= ? AND sender != 'system' "
                    "ORDER BY created_at ASC",
                    (group_room["id"], start_ts, end_ts),
                )
                for gr in await cur.fetchall():
                    rows.append({"role": "assistant" if gr["sender"] == "aion" else "user",
                                 "content": gr["content"], "created_at": gr["created_at"],
                                 "_sender": gr["sender"]})
        print(f"[source_detail] 记忆 {mem.get('id','?')[:12]} 范围 {start_ts}-{end_ts}: 取到 {len(rows)} 条消息")
        hit_count = 0
        for row in rows:
            content_lower = row["content"].lower()
            if any(kw in content_lower for kw in kw_lower):
                key = (row["created_at"], row["content"][:80])
                if key not in seen:
                    seen.add(key)
                    sender = row["_sender"] if isinstance(row, dict) and "_sender" in row else ""
                    if sender:
                        connor_name = _connor_display_name()
                        name = residents.display_name(sender, {"user": user_name, "aion": ai_name, "connor": connor_name})
                    else:
                        name = user_name if row["role"] == "user" else ai_name
                    matched_rows.append({
                        "name": name,
                        "content": row["content"],
                        "created_at": row["created_at"],
                    })
                    hit_count += 1
        print(f"[source_detail] → 关键词 {kw_lower} 命中 {hit_count} 条")
        if matched_rows:
            matched_rows.sort(key=lambda r: r["created_at"])
            evidence_blocks.append(
                _format_raw_evidence_block(
                    mem, matched_rows[:8], label="时间范围内按关键词找到的原文（非精确关联）："
                )
            )

    print(f"[source_detail] 最终返回 {len(evidence_blocks)} 个来源原文块")
    return "\n\n".join(evidence_blocks)


# ── 背景记忆浮现：unresolved + 话题相关 + 近期补充 ───
@timed("main_surfacing")
async def build_surfacing_memories(topic: str = "", keywords: list[str] = None,
                                    max_total: int = 8, *,
                                    worldbook_persona: str | None = None,
                                    max_ts: float | None = None) -> tuple[list[dict], set]:
    """
    构建 [背景记忆] 注入内容。
    策略：
      1. unresolved 优先（最多 2 条）
      2. 话题相关浮现（topic embedding 匹配，最多 3 条）
      3. 近期补充（最近 3 天；传入 max_ts 时锚定到 max_ts 前 3 天，补满 max_total）
    返回 (memories_list, surfaced_ids) 供后续 RAG 去重。
    """
    cutoff = float(max_ts) if max_ts is not None else None
    excluded = json.dumps(sorted(worldbook_anchor_memory_ids(worldbook_persona)))
    surfaced_ids = set()
    result = []

    # 1. unresolved 优先
    import memory_store as _memory_store

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        mem_cols = await _table_columns(db, "memories")
        opt_cols = [c for c in ("source_msg_id", "compression_stage", "period_kind", "period_end_ts", "compression_batch_id", "thought_edit_times") if c in mem_cols]
        unresolved_rows = await _memory_store.fetch_surfacing_unresolved(
            db, "main", opt_cols=opt_cols, max_ts=cutoff, excluded_json=excluded,
        )
    for row in unresolved_rows:
        if len(result) >= 2:
            break
        row_keys = set(row.keys())
        item = {
            "id": row["id"], "content": row["content"], "type": row["type"], "created_at": row["created_at"],
            "source_start_ts": row["source_start_ts"], "source_end_ts": row["source_end_ts"],
            "source_conv": row["source_conv"] or "",
            "source_msg_id": row["source_msg_id"] if "source_msg_id" in row_keys else "[]",
            "unresolved": True, "evidence_summary": row["evidence_summary"] or "",
            "compression_stage": row["compression_stage"] if "compression_stage" in row_keys else 0,
            "period_kind": row["period_kind"] if "period_kind" in row_keys else "",
            "period_end_ts": row["period_end_ts"] if "period_end_ts" in row_keys else None,
            "compression_batch_id": row["compression_batch_id"] if "compression_batch_id" in row_keys else "",
            "thought_edit_times": row["thought_edit_times"] if "thought_edit_times" in row_keys else "[]",
        }
        if not memory_within_cutoff(item, cutoff):
            continue
        item.update(_memory_time_payload(item))
        result.append(item)
        surfaced_ids.add(row["id"])

    # 2. 话题相关浮现
    if topic and topic.strip() and len(result) < max_total:
        pre_topic_model = current_embedding_model_key()
        topic_vec = await get_embedding(topic, timeout=4)
        if topic_vec:
            async with get_db() as db:
                db.row_factory = aiosqlite.Row
                mem_cols = await _table_columns(db, "memories")
                opt_cols = [c for c in ("embedding_model", "source_msg_id", "compression_stage", "period_kind", "period_end_ts", "compression_batch_id", "thought_edit_times") if c in mem_cols]
                opt_sql = (", " + ", ".join(opt_cols)) if opt_cols else ""
                cur = await db.execute(
                    f"SELECT id, content, type, created_at, embedding, keywords, importance, "
                    f"source_start_ts, source_end_ts, source_conv, evidence_summary{opt_sql} "
                    "FROM memories WHERE embedding IS NOT NULL "
                    "AND COALESCE(archive_state,'active')='active' "
                    "AND id NOT IN (SELECT value FROM json_each(?))",
                    (excluded,),
                )
                rows = await cur.fetchall()
            scored = []
            candidate_rows = [
                row for row in rows
                if row["id"] not in surfaced_ids and memory_within_cutoff(dict(row), cutoff)
            ]
            model_key = embedding_model_of(topic_vec, pre_topic_model)
            compat_blobs = [
                row["embedding"]
                if ("embedding_model" not in set(row.keys()) or embedding_model_compatible(row["embedding_model"], model_key))
                else None
                for row in candidate_rows
            ]
            sims = batch_cosine_similarities(topic_vec, compat_blobs)
            for row_idx, row in enumerate(candidate_rows):
                row_keys = set(row.keys())
                sim = sims[row_idx]
                if sim >= 0.50:
                    scored.append({
                        "id": row["id"],
                        "content": row["content"],
                        "type": row["type"],
                        "created_at": row["created_at"],
                        "source_start_ts": row["source_start_ts"],
                        "source_end_ts": row["source_end_ts"],
                        "source_conv": row["source_conv"] or "",
                        "source_msg_id": row["source_msg_id"] if "source_msg_id" in row_keys else "[]",
                        "evidence_summary": row["evidence_summary"] or "",
                        "compression_stage": row["compression_stage"] if "compression_stage" in row_keys else 0,
                        "period_kind": row["period_kind"] if "period_kind" in row_keys else "",
                        "period_end_ts": row["period_end_ts"] if "period_end_ts" in row_keys else None,
                        "compression_batch_id": row["compression_batch_id"] if "compression_batch_id" in row_keys else "",
                        "thought_edit_times": row["thought_edit_times"] if "thought_edit_times" in row_keys else "[]",
                        "sim": sim,
                        "unresolved": False,
                    })
            scored.sort(key=lambda x: x["sim"], reverse=True)
            stage2_count = 0
            for item in scored:
                if len(result) >= max_total or stage2_count >= 3:
                    break
                if any_memory_overlap(item["content"], result):
                    continue
                item.update(_memory_time_payload(item))
                result.append(item)
                surfaced_ids.add(item["id"])
                stage2_count += 1

    # 3. 近期补充（最近 3 天；传入 max_ts 时锚定到 max_ts 前 3 天）
    if len(result) < max_total:
        anchor_now = cutoff if cutoff is not None else time.time()
        three_days_ago = anchor_now - 3 * 86400
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            mem_cols = await _table_columns(db, "memories")
            opt_cols = [c for c in ("source_msg_id", "compression_stage", "period_kind", "period_end_ts", "compression_batch_id", "thought_edit_times") if c in mem_cols]
            recent_rows = await _memory_store.fetch_surfacing_recent(
                db,
                "main",
                opt_cols=opt_cols,
                lower_ts=three_days_ago,
                max_ts=cutoff,
                excluded_json=excluded,
                limit=max_total * 2,
            )
        for row in recent_rows:
            if len(result) >= max_total:
                break
            if row["id"] in surfaced_ids:
                continue
            if any_memory_overlap(row["content"], result):
                continue
            row_keys = set(row.keys())
            item = {
                "id": row["id"],
                "content": row["content"],
                "type": row["type"],
                "created_at": row["created_at"],
                "source_start_ts": row["source_start_ts"],
                "source_end_ts": row["source_end_ts"],
                "source_conv": row["source_conv"] or "",
                "source_msg_id": row["source_msg_id"] if "source_msg_id" in row_keys else "[]",
                "evidence_summary": row["evidence_summary"] or "",
                "compression_stage": row["compression_stage"] if "compression_stage" in row_keys else 0,
                "period_kind": row["period_kind"] if "period_kind" in row_keys else "",
                "period_end_ts": row["period_end_ts"] if "period_end_ts" in row_keys else None,
                "compression_batch_id": row["compression_batch_id"] if "compression_batch_id" in row_keys else "",
                "thought_edit_times": row["thought_edit_times"] if "thought_edit_times" in row_keys else "[]",
                "unresolved": False,
            }
            if not memory_within_cutoff(item, cutoff):
                continue
            item.update(_memory_time_payload(item))
            result.append(item)
            surfaced_ids.add(row["id"])

    return result, surfaced_ids


# ── 哨兵/前置模型统一调用 ────────────────────────
def _extract_gemini_final_text(data: dict) -> str:
    """Return visible Gemini output while skipping Gemma thinking parts."""
    parts = data["candidates"][0]["content"].get("parts", [])
    visible = [
        part.get("text", "")
        for part in parts
        if part.get("text") and not part.get("thought")
    ]
    if not visible:
        visible = [part.get("text", "") for part in parts if part.get("text")]
    return "\n".join(text.strip() for text in visible if text.strip()).strip()


async def _record_sentinel_request_log(scfg: dict, *, url: str, model: str, payload: dict, use_openai: bool, has_image: bool) -> None:
    if use_openai:
        record_runtime_info(
            provider="sentinel_openai",
            model_id=model,
            endpoint=url,
            api_interface="openai_chat_completions",
            environment={"has_image": has_image},
        )
        record_generation_params(
            actual_sent={
                "temperature": payload.get("temperature"),
                "max_tokens": payload.get("max_tokens"),
                "enable_thinking": payload.get("enable_thinking"),
                "stream": False,
            },
            unsupported=("reasoning_effort",),
        )
    else:
        record_runtime_info(
            provider="sentinel_gemini",
            model_id=model,
            endpoint=url,
            api_interface="gemini_generateContent",
            environment={"has_image": has_image},
        )
        record_generation_params(
            actual_sent={},
            unsupported=("reasoning_effort",),
        )
    if isinstance(payload.get("messages"), list):
        await record_sent_messages(payload["messages"], payload=payload)
    elif isinstance(payload.get("contents"), list):
        await record_sent_messages(payload["contents"], payload=payload, theater_only=True)


def _record_sentinel_response_log(data: dict, *, use_openai: bool) -> None:
    if use_openai:
        update_runtime_info({
            "response_model": data.get("model"),
            "system_fingerprint": data.get("system_fingerprint"),
            "response_id": data.get("id"),
        })
    else:
        update_runtime_info({
            "model_version": data.get("modelVersion"),
            "response_id": data.get("responseId"),
        })


def _sentinel_openai_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    return f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"


def _apply_sentinel_reasoning_payload(payload: dict, scfg: dict) -> None:
    effort = str(scfg.get("reasoning_effort") or "").strip().lower()
    if effort in ("low", "medium", "high"):
        payload["reasoning_effort"] = effort
    else:
        payload["enable_thinking"] = False


@logged_ai_call("sentinel_text")
async def _call_sentinel_text(scfg: dict, prompt: str, timeout: int = 60) -> str | None:
    """统一调用哨兵模型（纯文本），支持 Gemini 原生和 OpenAI 兼容格式"""
    if scfg.get("provider") == "codex":
        from ai_providers import call_codex_sentinel
        return await call_codex_sentinel(
            prompt,
            model=scfg.get("model") or "gpt-5.6-luna",
            timeout=timeout,
        )
    if scfg.get("use_openai"):
        url = _sentinel_openai_url(scfg["base_url"])
        headers = {"Authorization": f"Bearer {scfg['api_key']}", "Content-Type": "application/json"}
        payload = {
            "model": scfg["model"],
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": 4096,
        }
        _apply_sentinel_reasoning_payload(payload, scfg)
        await _record_sentinel_request_log(scfg, url=url, model=scfg["model"], payload=payload, use_openai=True, has_image=False)
        async with acquire_http_client(httpx, timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code != 200:
                print(f"[Sentinel] OpenAI 兼容调用失败 {resp.status_code}: {resp.text[:500]}")
                raise Exception(f"Sentinel API {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            _record_sentinel_response_log(data, use_openai=True)
            return data["choices"][0]["message"]["content"].strip()
    else:
        model = scfg["model"]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={scfg['api_key']}"
        contents = [{"role": "user", "parts": [{"text": prompt}]}]
        safety_settings = [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
        ]
        payload = {"contents": contents, "safetySettings": safety_settings}
        await _record_sentinel_request_log(scfg, url=url, model=model, payload=payload, use_openai=False, has_image=False)
        async with acquire_http_client(httpx, timeout=timeout, proxy=_native_gemini_proxy()) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            _record_sentinel_response_log(data, use_openai=False)
            return _extract_gemini_final_text(data)


@logged_ai_call("sentinel_vision")
async def _call_sentinel_vision(scfg: dict, prompt: str, img_b64: str, mime_type: str = "image/jpeg", timeout: int = 60) -> str | None:
    """统一调用哨兵模型（带图片），支持 Gemini 原生和 OpenAI 兼容格式"""
    if scfg.get("provider") == "codex":
        from ai_providers import call_codex_sentinel
        return await call_codex_sentinel(
            prompt,
            model=scfg.get("model") or "gpt-5.6-luna",
            image_b64=img_b64,
            mime_type=mime_type,
            timeout=timeout,
        )
    if scfg.get("use_openai"):
        url = _sentinel_openai_url(scfg["base_url"])
        headers = {"Authorization": f"Bearer {scfg['api_key']}", "Content-Type": "application/json"}
        payload = {
            "model": scfg["model"],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{img_b64}"}}
            ]}],
            "temperature": 0.3,
            "max_tokens": 4096,
        }
        _apply_sentinel_reasoning_payload(payload, scfg)
        await _record_sentinel_request_log(scfg, url=url, model=scfg["model"], payload=payload, use_openai=True, has_image=True)
        async with acquire_http_client(httpx, timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code != 200:
                print(f"[Sentinel] OpenAI 兼容 Vision 调用失败 {resp.status_code}: {resp.text[:500]}")
                raise Exception(f"Sentinel Vision API {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            _record_sentinel_response_log(data, use_openai=True)
            return data["choices"][0]["message"]["content"].strip()
    else:
        model = scfg["model"]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={scfg['api_key']}"
        contents = [{"role": "user", "parts": [
            {"text": prompt},
            {"inline_data": {"mime_type": mime_type, "data": img_b64}}
        ]}]
        safety_settings = [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
        ]
        payload = {"contents": contents, "safetySettings": safety_settings}
        await _record_sentinel_request_log(scfg, url=url, model=model, payload=payload, use_openai=False, has_image=True)
        async with acquire_http_client(httpx, timeout=timeout, proxy=_native_gemini_proxy()) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            _record_sentinel_response_log(data, use_openai=False)
            return _extract_gemini_final_text(data)


# ── 本地前置路由：每次用户发消息后触发（不调用模型） ────
_MEMORY_REFERENCE_RE = re.compile(
    r"(昨天|前天|上次|之前|以前|刚才|那天|前几天|还记得|记不记得|"
    r"看过|听过|说过|聊过|讲过|做过|吃过|买过|去过)"
)
_DETAIL_REQUEST_RE = re.compile(
    # 只认明确要原文／细节的说法。像「大概」「具体」「怎么」「什么」「哪」这类泛化词
    # 在日常闲聊里太常见，误触发一次就会把召回的全部记忆原文挂进 prompt
    # （实测一次误触发多花 12000+ tokens，且挂进来的原文与用户所问无关）。
    r"(讲的啥|讲什么|说了啥|说的啥|具体说的|具体讲|原话|逐字|原文怎么|"
    r"细节|细节是|叫什么|叫啥|啥名字|什么名字|哪个名字|"
    r"当时怎么|当时说的|当时讲|怎么说的|内容是)"
)
_FRONT_ROUTE_NEGATIONS = (
    "不是", "不要", "别让", "不让", "别叫", "别问", "不用", "不必",
)
_FRONT_ROUTE_SPEAK_ACTION = r"(?:先|优先)(?:来)?(?:说|回答|回复|讲|答)"


def _latest_user_text(recent_messages: list[dict]) -> str:
    for msg in reversed(recent_messages or []):
        if _is_user_timeline_entry(msg):
            return clean_timeline_query_text(msg.get("content") or "")
    for msg in reversed(recent_messages or []):
        if msg.get("role") == "user":
            return clean_timeline_query_text(msg.get("content") or "")
    if recent_messages:
        return clean_timeline_query_text(recent_messages[-1].get("content") or "")
    return ""


def _local_front_topic(text: str, recent_messages: list[dict] | None = None) -> str:
    """使用清洗后的最新用户话语作召回查询；仅极短追问时补 1 条上一条用户发言，避免拼接 AI 回复污染召回。"""
    cleaned = clean_timeline_query_text(text)
    if recent_messages and len(recent_messages) > 1 and 0 < len(cleaned) < 14:
        skipped_latest = False
        for msg in reversed(recent_messages):
            if not _is_user_timeline_entry(msg):
                continue
            msg_clean = clean_timeline_query_text(msg.get("content") or "")
            if not msg_clean:
                continue
            if not skipped_latest and msg_clean == cleaned:
                skipped_latest = True
                continue
            cleaned = f"{cleaned} {msg_clean[:80]}".strip()
            break
    return cleaned[:200] or "当前对话"


def _front_route_is_negated(text: str, start: int) -> bool:
    prefix = text[max(0, start - 8):start]
    return any(marker in prefix for marker in _FRONT_ROUTE_NEGATIONS)


def _front_route_mentions(text: str, name: str) -> list[int]:
    if not name:
        return []
    return [
        match.start()
        for match in re.finditer(re.escape(name), text, flags=re.IGNORECASE)
        if not _front_route_is_negated(text, match.start())
    ]


def _front_route_explicit_orders(text: str, name: str) -> list[int]:
    if not name:
        return []
    escaped = re.escape(name)
    patterns = (
        rf"{escaped}(?:老公)?\s*{_FRONT_ROUTE_SPEAK_ACTION}",
        rf"(?:先|优先)\s*(?:让|请|叫)?\s*{escaped}(?:老公)?(?:来)?(?:说|回答|回复|讲|答)?",
    )
    starts = []
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            name_match = re.search(escaped, match.group(0), flags=re.IGNORECASE)
            name_start = match.start() + (name_match.start() if name_match else 0)
            if not _front_route_is_negated(text, name_start):
                starts.append(match.start())
    return starts


def _resolve_local_first_responder(
    latest_user: str,
    participant_names: dict[str, str] | None,
) -> str:
    """Resolve explicit group-chat addressing without waiting for an LLM."""
    if not participant_names:
        return "random"

    names = {key: str(participant_names.get(key) or "").strip() for key in residents.LEGACY_IDS}
    labels = [name.casefold() for name in names.values()]
    if len(set(labels)) != len(labels) or str(participant_names.get("user") or "").strip().casefold() in labels:
        return "random"
    ordered = []
    for actor, name in names.items():
        ordered.extend(
            (start, actor)
            for start in _front_route_explicit_orders(latest_user, name)
        )
    if ordered:
        actors = {actor for _, actor in ordered}
        if len(actors) == 1:
            return next(iter(actors))
        return min(ordered)[1]

    mentioned = [
        actor
        for actor, name in names.items()
        if _front_route_mentions(latest_user, name)
    ]
    return mentioned[0] if len(mentioned) == 1 else "random"


@timed("local_routing")
async def instant_digest(
    recent_messages: list[dict],
    group_participants: dict[str, str] | None = None,
) -> dict:
    """Build the per-message recall and reply route locally, without an LLM call."""
    if not recent_messages:
        return {
            "is_search_needed": False, "keywords": [], "require_detail": False,
            "status": "", "topic": "", "first_responder": "random",
        }

    latest_user = _latest_user_text(recent_messages)
    return {
        "is_search_needed": bool(_MEMORY_REFERENCE_RE.search(latest_user)),
        "keywords": [],
        "require_detail": bool(_DETAIL_REQUEST_RE.search(latest_user)),
        "status": "",
        "topic": _local_front_topic(latest_user, recent_messages),
        "first_responder": _resolve_local_first_responder(
            latest_user,
            group_participants,
        ),
    }


# ── 手动总结：分组提取记忆 ─────────────────────────

def _split_into_groups(msgs: list, group_size: int = 50, min_group_size: int = 20) -> list[list]:
    """按 20-50 条均匀分组，保证任何一批都不突破 group_size 上限。"""
    total = len(msgs)
    if total <= group_size:
        return [msgs]

    group_count = math.ceil(total / group_size)
    base_size, larger_groups = divmod(total, group_count)
    if base_size < min_group_size:
        raise ValueError("消息数量无法同时满足分组上下限")
    groups = []
    offset = 0
    for index in range(group_count):
        size = base_size + (1 if index < larger_groups else 0)
        groups.append(msgs[offset:offset + size])
        offset += size
    return groups


def _parse_json_response(raw: str) -> dict | None:
    """从模型输出中提取 JSON 对象（多段 JSON 时优先命中含 memories/discard_summary 的总结果并合并孤立 thought_reviews）。"""
    return extract_digest_json_object(raw)


def _normalize_digest_keywords(value, limit: int = 8) -> list[str]:
    if isinstance(value, str):
        raw_items = value.replace("、", ",").replace("，", ",").split(",")
    else:
        raw_items = _json_list(value)
    result = []
    seen = set()
    for raw in raw_items:
        text = str(raw).strip()
        if len(text) < 2 or text in seen:
            continue
        result.append(text)
        seen.add(text)
        if len(result) >= limit:
            break
    return result


def _source_map_for_digest_group(group: list[dict]) -> dict[str, dict]:
    source_by_id = {}
    for m in group:
        source_id = str(m.get("_source_id") or "").strip()
        if not source_id:
            continue
        source_by_id[source_id] = m
        raw_id = source_id.split(":", 1)[-1].strip()
        if raw_id and raw_id not in source_by_id:
            source_by_id[raw_id] = m
    return source_by_id


def _valid_digest_source_ids(value, source_by_id: dict[str, dict], limit: int = 6) -> list[str]:
    ids = []
    seen = set()
    for raw in _json_list(value):
        source_id = str(raw).strip()
        source_row = source_by_id.get(source_id)
        canonical_id = str((source_row or {}).get("_source_id") or source_id).strip()
        if source_row and canonical_id and canonical_id not in seen:
            ids.append(canonical_id)
            seen.add(canonical_id)
        if len(ids) >= limit:
            break
    return ids


_LEADING_DATE_RE = re.compile(
    r"^\s*(?:"
    r"\d{4}[-/年.]\d{1,2}[-/月.]\d{1,2}(?:日|号)?"
    r"|\d{1,2}月\d{1,2}(?:日|号)"
    r")(?:\s*(?:上午|下午|晚上|凌晨|中午|早上|傍晚|深夜)?\s*\d{1,2}[:：]\d{2})?"
    r"[，,。:：、\s]*"
)
_STRICT_DATE_PREFIX_RE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}")


def _date_prefix_for_ts(ts: float | int | str | None) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d")


def _prefix_memory_content_date(content: str, ts: float | int | str | None) -> str:
    text = re.sub(r"\s+", " ", str(content or "")).strip()
    if not text:
        return ""
    date_prefix = _date_prefix_for_ts(ts)
    if _STRICT_DATE_PREFIX_RE.match(text):
        return text
    text = _LEADING_DATE_RE.sub("", text, count=1).strip()
    return f"{date_prefix}，{text}"


def _replace_relative_time_terms(content: str, ts: float | int | str | None) -> str:
    """Make common relative time words safe once the memory has a source date."""
    text = str(content or "")
    try:
        base_dt = datetime.fromtimestamp(float(ts))
    except Exception:
        base_dt = datetime.now()

    def day(offset: int) -> str:
        return (base_dt + timedelta(days=offset)).strftime("%Y-%m-%d")

    prev_month = base_dt.replace(day=1) - timedelta(days=1)
    prev_week_start = base_dt - timedelta(days=base_dt.weekday() + 7)
    prev_week_end = prev_week_start + timedelta(days=6)
    recent_window = f"{day(0)}前后这段时间"
    replacements = {
        "大前天": day(-3),
        "前天": day(-2),
        "昨天": day(-1),
        "今天": day(0),
        "当天": day(0),
        "明天": day(1),
        "最近": recent_window,
        "近期": recent_window,
        "这几天": recent_window,
        "前几天": f"{day(0)}前几日",
        "上周": f"{prev_week_start.strftime('%Y-%m-%d')}至{prev_week_end.strftime('%Y-%m-%d')}",
        "上个月": prev_month.strftime("%Y-%m"),
        "刚才": "此前不久",
        "当时": "当时",
        "那天": day(0),
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


_DIGEST_ITEM_RE = re.compile(
    r'\{\s*"content"\s*:\s*"(?P<content>[\s\S]*?)"\s*,\s*'
    r'"(?:type|memory_type)"\s*:\s*"(?P<type>[^"]*)"\s*,\s*'
    r'"keywords"\s*:\s*\[(?P<keywords>[\s\S]*?)\]\s*,\s*'
    r'"importance"\s*:\s*(?P<importance>-?\d+(?:\.\d+)?)\s*,\s*'
    r'"unresolved"\s*:\s*(?P<unresolved>true|false|0|1)\s*,\s*'
    r'"source_message_ids"\s*:\s*\[(?P<source_ids>[\s\S]*?)\]\s*'
    r'\}',
    re.IGNORECASE,
)


def _recover_digest_memory_items_from_text(text: str) -> list[dict]:
    """Recover memory items from model output that is JSON-shaped but invalid."""
    recovered = []
    raw = str(text or "")
    for match in _DIGEST_ITEM_RE.finditer(raw):
        keywords = re.findall(r'"([^"]+)"', match.group("keywords") or "")
        source_ids = re.findall(r'"([^"]+)"', match.group("source_ids") or "")
        content = match.group("content") or ""
        content = content.replace('\\"', '"').replace("\\n", "\n").strip()
        try:
            importance = float(match.group("importance"))
        except Exception:
            importance = 0.5
        unresolved_raw = (match.group("unresolved") or "").lower()
        recovered.append({
            "content": content,
            "type": match.group("type") or "daily",
            "keywords": keywords,
            "importance": importance,
            "unresolved": unresolved_raw in {"true", "1"},
            "source_message_ids": source_ids,
        })
    return recovered


def _normalize_digest_memory_items(result: dict, group: list[dict]) -> list[dict]:
    """
    Normalize atomic digest output. Legacy single-summary output is accepted as a fallback.
    """
    if not isinstance(result, dict):
        return []
    for nested_key in ("content", "text", "output", "response"):
        nested = _parse_json_response(str(result.get(nested_key) or ""))
        if isinstance(nested, dict) and isinstance(nested.get("memories"), list):
            result = nested
            break
    source_by_id = _source_map_for_digest_group(group)
    raw_items = result.get("memories")
    if not isinstance(raw_items, list):
        raw_items = []
        legacy_summary = str(result.get("summary") or "").strip()
        nested_summary = _parse_json_response(legacy_summary)
        if isinstance(nested_summary, dict) and isinstance(nested_summary.get("memories"), list):
            raw_items = nested_summary["memories"]
        elif recovered_summary := _recover_digest_memory_items_from_text(legacy_summary):
            raw_items = recovered_summary
        elif legacy_summary:
            raw_items.append({
                "content": legacy_summary,
                "type": "daily",
                "keywords": result.get("keywords", []),
                "importance": result.get("importance", 0.5),
                "unresolved": result.get("unresolved", False),
                "source_message_ids": [],
            })
        legacy_important = result.get("important_memory")
        if isinstance(legacy_important, dict):
            raw_items.append({**legacy_important, "type": "important"})
    else:
        expanded_items = []
        for item in raw_items:
            if isinstance(item, dict):
                item_content = str(item.get("content") or "")
                nested = _parse_json_response(item_content)
                if isinstance(nested, dict) and isinstance(nested.get("memories"), list):
                    expanded_items.extend(nested["memories"])
                    continue
                if recovered_nested := _recover_digest_memory_items_from_text(item_content):
                    expanded_items.extend(recovered_nested)
                    continue
            expanded_items.append(item)
        raw_items = expanded_items

    normalized = []
    seen_content = set()
    group_start = group[0]["created_at"]
    group_end = group[-1]["created_at"]
    for item in raw_items[:16]:
        if not isinstance(item, dict):
            continue
        content = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()
        if len(content) < 4:
            continue
        content_key = content[:120]
        if content_key in seen_content:
            continue
        seen_content.add(content_key)

        raw_type = str(item.get("type") or item.get("memory_type") or "daily").strip().lower()
        memory_type = LONG_TERM_MEMORY_TYPE if raw_type in {"important", "long_term", "长期重要"} else "daily"
        try:
            raw_importance = float(item.get("importance", 0.5 if memory_type == "daily" else 0.0))
        except Exception:
            raw_importance = 0.5 if memory_type == "daily" else 0.0
        if memory_type == LONG_TERM_MEMORY_TYPE:
            if raw_importance < 0.75:
                continue
            importance = max(0.75, min(1.0, raw_importance))
        else:
            importance = max(0.1, min(0.7, raw_importance))

        source_ids = _valid_digest_source_ids(item.get("source_message_ids"), source_by_id, limit=8)
        if source_ids:
            source_rows = [source_by_id[source_id] for source_id in source_ids]
            source_start = min((m["created_at"] for m in source_rows), default=group_start)
            source_end = max((m["created_at"] for m in source_rows), default=group_end)
        else:
            source_start = group_start
            source_end = group_end
        date_keyword = _date_prefix_for_ts(source_start)
        content = _prefix_memory_content_date(content, source_start)
        content = _replace_relative_time_terms(content, source_start)
        keywords = _normalize_digest_keywords(item.get("keywords"), limit=8)
        if date_keyword not in keywords:
            keywords = [date_keyword] + keywords

        normalized.append({
            "content": content,
            "memory_type": memory_type,
            "keywords": keywords[:8],
            "importance": importance,
            "unresolved": 0,
            "evidence_summary": "",
            "source_message_ids": source_ids,
            "source_start_ts": source_start,
            "source_end_ts": source_end,
        })
    return normalized


def _atomic_digest_prompt(
    *,
    actor_name: str,
    user_name: str,
    persona_block: str,
    messages_text: str,
    ai_name: str = "",
    companion_name: str = "",
) -> str:
    ignored_names = [name for name in {actor_name, user_name, ai_name, companion_name} if name]
    ignored_text = "、".join(ignored_names) if ignored_names else "高频对话称呼"
    return (
        f"{persona_block}"
        f"你是{actor_name}，请以自己的视角整理和{user_name}相关的对话记忆。从对话里抽取多条【原子记忆】。\n\n"
        "原子记忆规则：\n"
        "1. content 的第一个字符必须是绝对日期，格式固定为“YYYY-MM-DD，……”。日期来自 source_message_ids 对应原文的发生时间，用公历数字写入正文，作为 embedding 的一部分。\n"
        "2. content 开头必须使用绝对日期。尽量不要在正文里使用“今天、昨天、前天、最近、近期、这几天、前几天、那天、当天、当时、刚才、上周、上个月”等相对时间；如果原文用了相对时间，优先按原文时间换算成绝对日期，换算不清也不要因此丢弃有价值的记忆。\n"
        "3. 一条记忆只记录同一天、同一个可独立召回的事：事实、偏好、计划、关系变化、项目状态、健康/安全信息、阶段性目标，或一次具体生活/互动场景。\n"
        "4. 如果一段对话同时讲了事业、饮食、睡前习惯、关系设定、功能测试、电影评价、某个好玩的梗或小插曲，尽量按日期和事情拆成多条；但不要因为拆分不完美而放弃输出有来源的记忆。\n"
        "5. 保留有信息增量的内容：明确的测试反馈、用户的判断标准、项目推进结论、可复述的有趣场景、重要情绪原因、关系氛围变化、会影响以后陪伴的生活线索。\n"
        "6. 丢掉普通流水账：常规吃喝睡、一次性操作状态、无结论的过程、泛泛的“做了很多事”、无聊的抱怨等等。除非它和健康/金钱/项目/长期习惯/特别有记忆点的场景直接相关。\n"
        "7. content 写成自然记忆，尽量具体，不要只写“用户讨论了某事”；要写出对象、动作、结论或场景。\n"
        f"日常卡（daily）的人物称谓：content 使用第三人称姓名叙述，记忆所属角色写作{actor_name}，用户写作{user_name}，其他人物沿用原文姓名。"
        "不使用“我、我们、你、你们、他、她、他们、她们”等人称代词代替人物姓名；每条须独立写清人物，不依赖其他条目补足指代。"
        "原文引语若含人称代词，改为姓名明确的转述，不冒充逐字引用；仍可保留有依据的个人感受。\n"
        "8. 不要输出解释型来源说明，不要写“这说明了什么”。来源原文由后端按 source_message_ids 读取真实消息。\n"
        "9. source_message_ids 能引用真实支撑消息时就填 1-6 个；找不到或拿不准时可以留空数组，不要为了凑来源而编造 id。\n"
        "10. 每 50 条消息通常产出 1-3 条 daily。宁可少写，也不要把普通流水账塞进记忆库。\n\n"
        "11. unresolved 必须固定输出 false。不要自行标记未完成。\n\n"
        "type 规则：\n"
        "- daily：有明确日期和对象的普通事件、短期目标、项目进展、具体测试反馈、有趣小事、关系氛围、可帮助自然陪伴的生活线索。普通流水账不要写。\n"
        "- important：非常重要，值得长期记录的记忆。这条当严格使用，严禁滥用。只能记录发生过的事实，例如宠物死了，分手，以及恋人明确要求你记住的事情。否则不能随意输出。"
        f"{LONG_TERM_MEMORY_VOICE}\n\n"
        f"keywords：提取 1-5 个稀缺关键词，必须包含这条记忆的 YYYY-MM-DD 日期关键词；过滤高频人名/称呼（如 {ignored_text}）和泛词（AI、聊天、回复、知道、好的）。\n"
        "importance：daily 通常 0.25-0.65；important 必须 >=0.75。这个打分是当前记忆值得记多久，永久记住则为1.分数越小尝试着这条记忆可随着时间逐渐淡忘。不要因为情绪强烈就给高分，除非它揭示稳定事实。\n\n"
        "输出的每条 content 也必须以“YYYY-MM-DD，”开头，keywords 必须包含对应的 YYYY-MM-DD 日期关键词；正文里尽量少用今天/昨天/前天/近期/最近等相对时间。\n"
        "严格只输出 JSON，不要解释，不要说话，不要 Markdown。格式：\n"
        "{\n"
        "  \"memories\": [\n"
        "    {\"content\":\"2026-06-16，一条只描述一件事且带具体对象/场景的记忆\", \"type\":\"daily\", \"keywords\":[\"词\"], \"importance\":0.45, \"unresolved\":false, \"source_message_ids\":[\"private:...或chatroom:...\"]}\n"
        "  ],\n"
        "  \"discard_summary\":\"本组中哪些内容没有写入记忆，简单说明即可\"\n"
        "}\n\n"
        f"【对话记录】\n{messages_text}"
    )


async def _get_active_model_and_conv() -> tuple[str, str | None]:
    """获取最近活跃对话的模型和 conv_id"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT c.id, c.model FROM conversations c "
            "ORDER BY c.updated_at DESC LIMIT 1"
        )
        row = await cur.fetchone()
    if row:
        return row["model"] or DEFAULT_MODEL, row["id"]
    return DEFAULT_MODEL, None


async def _generate_digest_diary(
    diary_messages: list[dict],
    primary_model: str,
) -> tuple[dict | None, dict]:
    """生成一次日记 JSON；失败即熔断，不重试、不切换线路。"""
    from ai_providers import simple_ai_call
    from diary import diary_response_error, normalize_diary_payload, parse_diary_payload

    raw = ""
    reason = ""
    try:
        raw = await simple_ai_call(
            diary_messages,
            primary_model,
            trace_label="memory_digest_diary",
        )
        reason = diary_response_error(raw)
        data = None if reason else parse_diary_payload(raw)
        if not reason and data is None:
            reason = "返回内容不是可解析的 JSON 对象"
        if data is not None:
            has_room_notes = isinstance(data.get("room_notes"), list)
            diary_entry, _ = normalize_diary_payload(data)
            if has_room_notes:
                return data, {
                    "ok": True,
                    "attempts": [{"model": primary_model, "ok": True, "reason": ""}],
                    "model": primary_model,
                    "fallback_used": False,
                }
            if not diary_entry.get("content") and data.get("write_diary") is not False:
                reason = "日记正文为空"
            else:
                return data, {
                    "ok": True,
                    "attempts": [{"model": primary_model, "ok": True, "reason": ""}],
                    "model": primary_model,
                    "fallback_used": False,
                }
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"

    print(f"[digest] 日记生成失败，已熔断后续模型调用 ({primary_model}): {reason}")
    return None, {
        "ok": False,
        "attempts": [{"model": primary_model, "ok": False, "reason": reason[:300]}],
        "model": primary_model,
        "fallback_used": False,
        "message": "日记生成失败，本轮已熔断，不再调用模型",
    }


DIGEST_REFLECTION_CONTEXT_BUDGET: dict[str, int] = {
    "total_chars": 12_000,
    "single_message_chars": 800,
    "future_letter_trigger_chars": 12_000,
}


def _format_reflection_line(
    msg: dict,
    *,
    user_name: str,
    ai_name: str,
    connor_name: str,
    single_message_chars: int,
) -> tuple[str, bool]:
    content = str(msg.get("content") or "").strip()
    if not content:
        return "", False
    orig_len = len(content)
    was_truncated = orig_len > single_message_chars
    if was_truncated:
        content = content[:single_message_chars] + f"……（原长{orig_len}字已截断，可用open_source读全文）"
    ts_val = msg.get("created_at") or 0
    try:
        ts = datetime.fromtimestamp(float(ts_val)).strftime("%m-%d %H:%M") if ts_val else ""
    except Exception:
        ts = ""
    src = msg.get("_source", "private")
    sender = msg.get("sender")
    if sender:
        name = residents.display_name(sender, {"user": user_name, "aion": ai_name, "connor": connor_name})
    else:
        name = user_name if msg.get("role") == "user" else ai_name
    source_label = "群聊" if src == "group" else "私聊"
    source_id = str(msg.get("_source_id") or "").strip()
    id_part = f"[id={source_id}]" if source_id else ""
    ts_part = f"[{ts}]" if ts else ""
    return f"{ts_part}{id_part}[{source_label}] {name}: {content}", was_truncated


def _format_time_range(msgs: list[dict]) -> str:
    if not msgs:
        return ""
    start_ts = msgs[0].get("created_at") or 0
    end_ts = msgs[-1].get("created_at") or start_ts
    try:
        start_s = datetime.fromtimestamp(float(start_ts)).strftime("%m-%d %H:%M") if start_ts else ""
        end_s = datetime.fromtimestamp(float(end_ts)).strftime("%m-%d %H:%M") if end_ts else ""
        return f"{start_s} ~ {end_s}" if start_s and end_s else (start_s or end_s)
    except Exception:
        return ""


def _pick_spaced_anchors(ids: list[str], *, stride: int = 16, max_anchors: int = 8) -> list[str]:
    """在连续消息段内均匀采样锚点，保证首尾必含且任意位置都能被单次 open_source 覆盖。"""
    if not ids:
        return []
    n = len(ids)
    if n <= 3:
        out: list[str] = []
        for x in ids:
            if x not in out:
                out.append(x)
        return out
    # 计算采样步长：默认每 ~16 条取一个锚点（open_source 支持 before_n/after_n 最高各 20），并受 max_anchors 约束
    needed_steps = max(2, (n - 1 + stride - 1) // stride)
    count = min(max_anchors, needed_steps + 1)
    if count <= 2:
        idxs = [0, n - 1]
    else:
        idxs = [round(i * (n - 1) / (count - 1)) for i in range(count)]
    out = []
    for idx in idxs:
        cid = ids[max(0, min(n - 1, idx))]
        if cid not in out:
            out.append(cid)
    return out


def _build_group_source_segments(valid_msgs: list[dict], *, gap_seconds: float = 7200.0) -> list[dict]:
    """按 (来源类型, 窗口 ID) 与不连续时间间隔拆分段落，确保跨窗口与非连续时段都保留可达锚点。"""
    raw_segments: list[dict] = []
    for m in valid_msgs:
        sid = str(m.get("_source_id") or "").strip()
        if not sid:
            continue
        if ":" in sid:
            kind = sid.split(":", 1)[0].strip().lower()
        else:
            kind = "chatroom" if m.get("_source") == "group" else "private"
        win_id = str(m.get("room_id") or m.get("conv_id") or "").strip()
        ts_val = float(m.get("created_at") or 0.0)
        if not raw_segments:
            raw_segments.append({"kind": kind, "window_id": win_id, "msgs": [m], "ids": [sid], "last_ts": ts_val})
            continue
        prev = raw_segments[-1]
        win_changed = bool(win_id and prev["window_id"] and win_id != prev["window_id"])
        kind_changed = kind != prev["kind"]
        time_gap = bool(ts_val and prev["last_ts"] and abs(ts_val - prev["last_ts"]) > gap_seconds)
        if kind_changed or win_changed or time_gap:
            raw_segments.append({"kind": kind, "window_id": win_id, "msgs": [m], "ids": [sid], "last_ts": ts_val})
        else:
            prev["msgs"].append(m)
            prev["ids"].append(sid)
            if ts_val:
                prev["last_ts"] = ts_val
            if win_id and not prev["window_id"]:
                prev["window_id"] = win_id

    segments_out: list[dict] = []
    for seg in raw_segments:
        seg_ids = seg["ids"]
        segments_out.append({
            "source_kind": seg["kind"],
            "window_id": seg["window_id"],
            "time_range": _format_time_range(seg["msgs"]),
            "message_count": len(seg["msgs"]),
            "first_source_id": seg_ids[0],
            "last_source_id": seg_ids[-1],
            "anchor_source_ids": _pick_spaced_anchors(seg_ids),
        })
    return segments_out


def _select_balanced_lines_within_budget(lines: list[str], budget: int) -> tuple[list[str], int]:
    """在单组超预算时，均衡保留首尾两端代表消息，避免较早或较晚内容单边丢失，并在极端紧预算下避免单行撑爆总量。"""
    if not lines:
        return [], 0
    full_len = sum(len(line) + 1 for line in lines)
    if full_len <= budget:
        return list(lines), 0

    omission_reserve = 48
    avail = max(120, budget - omission_reserve)
    head: list[str] = []
    tail: list[str] = []
    left = 0
    right = len(lines) - 1
    used = 0
    take_left = True

    while left <= right:
        cand = lines[left] if take_left else lines[right]
        cost = len(cand) + 1
        if used + cost <= avail:
            if take_left:
                head.append(cand)
                left += 1
            else:
                tail.append(cand)
                right -= 1
            used += cost
            take_left = not take_left
        elif not head and not tail:
            # 极端紧预算：压缩单条以保留 id 坐标与开头片段，绝不撑爆整体预算
            keep_len = max(80, avail - 28)
            clipped = cand[:keep_len] + "…（预算紧凑已压缩，可用open_source展开）"
            head.append(clipped)
            left += 1
            used += len(clipped) + 1
            take_left = not take_left
        else:
            other = lines[right] if take_left else lines[left]
            other_cost = len(other) + 1
            if left != right and used + other_cost <= avail:
                if take_left:
                    tail.append(other)
                    right -= 1
                else:
                    head.append(other)
                    left += 1
                used += other_cost
                continue
            break

    omitted = max(0, right - left + 1)
    result = list(head)
    if omitted > 0:
        result.append(f"…（本时段略去 {omitted} 条，可按相邻 id 展开完整原文）…")
    result.extend(reversed(tail))
    return result, omitted


def build_digest_reflection_context(
    groups: list[list[dict]],
    *,
    user_name: str,
    ai_name: str,
    connor_name: str,
    total_chars: int | None = None,
    single_message_chars: int | None = None,
) -> dict:
    """构建回忆/日记/朋友圈/送礼/写信共享的本轮对话回顾上下文与完整来源坐标。

    - 预算内尽量保留本轮所有分组的全部原文；
    - 超出预算时按已有记忆整理分组均衡分配预算（短分组用不完的余量分给长分组），
      单组内部均衡保留首尾，避免较早时段完全失去原文支撑；
    - 始终返回本轮全部分组的 source_refs 坐标（含跨窗口/不连续分段锚点与截断消息列表），
      供独立写信会话按需通过 open_source 展开。
    """
    max_total = max(1000, int(total_chars or DIGEST_REFLECTION_CONTEXT_BUDGET["total_chars"]))
    max_single = max(120, int(single_message_chars or DIGEST_REFLECTION_CONTEXT_BUDGET["single_message_chars"]))

    prepared_groups: list[dict] = []
    source_refs: list[dict] = []
    total_messages = 0

    for idx, grp in enumerate(groups or [], start=1):
        lines: list[str] = []
        valid_msgs: list[dict] = []
        truncated_ids: list[str] = []
        for m in grp or []:
            line, was_truncated = _format_reflection_line(
                m,
                user_name=user_name,
                ai_name=ai_name,
                connor_name=connor_name,
                single_message_chars=max_single,
            )
            if line:
                lines.append(line)
                valid_msgs.append(m)
                if was_truncated:
                    sid = str(m.get("_source_id") or "").strip()
                    if sid and sid not in truncated_ids:
                        truncated_ids.append(sid)
        if not lines:
            continue
        total_messages += len(lines)
        time_range = _format_time_range(valid_msgs)

        ids = [str(m.get("_source_id") or "").strip() for m in valid_msgs if str(m.get("_source_id") or "").strip()]
        segments = _build_group_source_segments(valid_msgs)
        anchors: list[str] = []
        for seg in segments:
            for cid in seg.get("anchor_source_ids") or []:
                if cid not in anchors:
                    anchors.append(cid)
        if not anchors and ids:
            anchors = _pick_spaced_anchors(ids)

        source_refs.append({
            "group_index": idx,
            "time_range": time_range,
            "message_count": len(valid_msgs),
            "first_source_id": ids[0] if ids else "",
            "last_source_id": ids[-1] if ids else "",
            "anchor_source_ids": anchors,
            "segments": segments,
            "truncated_source_ids": truncated_ids,
        })
        raw_chars = sum(len(l) + 1 for l in lines)
        prepared_groups.append({
            "index": idx,
            "time_range": time_range,
            "lines": lines,
            "raw_chars": raw_chars,
        })

    if not prepared_groups:
        return {
            "text": "",
            "source_refs": [],
            "total_messages": 0,
            "included_messages": 0,
            "truncated": False,
        }

    total_raw_chars = sum(g["raw_chars"] for g in prepared_groups)
    if total_raw_chars <= max_total:
        chunks = ["\n".join(g["lines"]) for g in prepared_groups]
        return {
            "text": "\n\n".join(chunks),
            "source_refs": source_refs,
            "total_messages": total_messages,
            "included_messages": total_messages,
            "truncated": False,
        }

    # 超预算：按分组水漫式均衡分配预算（短分组不浪费，长分组均分余量）
    header_overhead = len(prepared_groups) * 32
    remaining_budget = max(600, max_total - header_overhead)
    allocations: dict[int, int] = {}
    unassigned = list(range(len(prepared_groups)))
    while unassigned:
        share = max(160, remaining_budget // len(unassigned))
        settled = [i for i in unassigned if prepared_groups[i]["raw_chars"] <= share]
        if not settled:
            for i in unassigned:
                allocations[i] = share
            break
        for i in settled:
            allocations[i] = prepared_groups[i]["raw_chars"]
            remaining_budget = max(0, remaining_budget - prepared_groups[i]["raw_chars"])
            unassigned.remove(i)

    sections: list[str] = []
    included_messages = 0
    any_omitted = False
    for i, g in enumerate(prepared_groups):
        chosen, omitted = _select_balanced_lines_within_budget(g["lines"], allocations.get(i, 400))
        included_messages += len(g["lines"]) - omitted
        if omitted > 0:
            any_omitted = True
        header = f"── 时段 {g['index']}（{g['time_range']}，共 {len(g['lines'])} 条）──" if len(prepared_groups) > 1 else ""
        sections.append((header + "\n" if header else "") + "\n".join(chosen))

    return {
        "text": "\n\n".join(sections),
        "source_refs": source_refs,
        "total_messages": total_messages,
        "included_messages": included_messages,
        "truncated": any_omitted,
    }


async def _do_digest(min_messages: int = 0, allow_ai_wishes: bool = False, force_river: bool = False) -> dict:
    """
    核心总结逻辑，manual_digest 和 auto_digest 共用。
    min_messages: 最低消息数阈值，0=不限制（手动），20=自动
    force_river: 是否在总结完成后强制评估一次《河》续写（忽略 river_digest 开关）
    返回 { ok, message, new_memories_count, processed_messages }
    """
    from ai_providers import simple_ai_call
    from profile_digest import prepare as prepare_profile_digest, store_result as store_profile_result

    try:
        anchor_ts = load_digest_anchor()
        covered_ids = set()
        digest_window_last_ts = anchor_ts

        try:
            from cellar import is_memory_eligible_cellar_message
        except Exception:
            def is_memory_eligible_cellar_message(_raw) -> bool:
                return False

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            cr_cols = {
                r[1] for r in await (await db.execute("PRAGMA table_info(chatroom_messages)")).fetchall()
            }
            cr_has_att = "attachments" in cr_cols

            # ── 私聊消息（含公开酒局的成对开席/散场小结，不放开其他系统消息） ──
            cur = await db.execute(
                "SELECT id, conv_id, role, content, attachments, created_at FROM messages "
                "WHERE ("
                "  role IN ('user','assistant')"
                "  OR (role = 'system' AND (attachments LIKE '%\"cellar_session_open\"%' OR attachments LIKE '%\"cellar_session_close\"%'))"
                ") AND created_at > ? "
                "ORDER BY created_at ASC",
                (anchor_ts,)
            )
            new_msgs = []
            for r in await cur.fetchall():
                m = dict(r)
                if m["role"] == "system" and not is_memory_eligible_cellar_message(m.get("attachments")):
                    continue
                m["_source_id"] = f"private:{m['id']}"
                m["_source"] = "private"
                new_msgs.append(m)

            # ── 所有群聊窗口中主记忆锚点之后的消息 ──
            cr_select = (
                "SELECT m.id, m.room_id, m.sender, m.content, m.attachments, m.created_at "
                if cr_has_att
                else "SELECT m.id, m.room_id, m.sender, m.content, m.created_at "
            )
            cr_sys_clause = (
                "("
                "  m.sender != 'system'"
                "  OR (m.sender = 'system' AND (m.attachments LIKE '%\"cellar_session_open\"%' OR m.attachments LIKE '%\"cellar_session_close\"%'))"
                ")"
                if cr_has_att
                else "m.sender != 'system'"
            )
            cur = await db.execute(
                f"{cr_select}FROM chatroom_messages m "
                "JOIN chatroom_rooms r ON r.id = m.room_id "
                f"WHERE {scenes.history_filter(residents.PRIMARY, scenes.GROUP)} "
                f"AND m.created_at > ? AND {cr_sys_clause} "
                "ORDER BY m.created_at ASC",
                (anchor_ts,),
            )
            for r in await cur.fetchall():
                d = dict(r)
                att_raw = d.get("attachments")
                if d["sender"] == "system":
                    if not is_memory_eligible_cellar_message(att_raw):
                        continue
                    d["role"] = "system"
                else:
                    scenes.require_known_author(d["sender"])
                    # 映射 sender → role（主 AI 视角）
                    d["role"] = "assistant" if d["sender"] == "aion" else "user"
                d["_source"] = "group"
                d["_source_id"] = f"chatroom:{d['id']}"
                d["attachments"] = None
                new_msgs.append(d)

            # 按时间排序合并
            new_msgs.sort(key=lambda x: x["created_at"])
            if new_msgs:
                digest_window_last_ts = new_msgs[-1]["created_at"]
                from homecoming.summary_coverage import filter_uncovered
                new_msgs, covered_ids = await filter_uncovered(
                    db, "main", new_msgs
                )
                # 已被显式记忆覆盖的消息不再重复总结。
                new_msgs, explicit_covered = await filter_uncovered_messages(
                    db, OWNER_MAIN, new_msgs, namespace="private",
                )
                covered_ids = covered_ids | explicit_covered
    except Exception as e:
        print(f"[digest] 读取待总结消息失败，锚点未变: {type(e).__name__}: {e}")
        return {
            "ok": False,
            "message": f"读取待总结消息失败，锚点未变：{type(e).__name__}",
            "new_memories_count": 0,
            "processed_messages": 0,
        }

    # 语音消息：将转写文本注入 content，记忆总结使用纯文本
    for m in new_msgs:
        att_raw = m.pop("attachments", None)
        if att_raw and m["role"] == "user":
            try:
                atts = json.loads(att_raw) if isinstance(att_raw, str) else (att_raw or [])
            except Exception:
                atts = []
            for att in atts:
                if isinstance(att, dict) and att.get("type") == "voice":
                    transcript = att.get("transcript", "")
                    if transcript:
                        orig = m["content"].strip() if m["content"] else ""
                        m["content"] = f"[语音消息] {transcript}" + (f"\n{orig}" if orig else "")
                elif isinstance(att, dict) and att.get("type") == "video_clip":
                    transcript = att.get("transcript", "")
                    if transcript:
                        orig = m["content"].strip() if m["content"] else ""
                        m["content"] = f"[视频通话] {transcript}" + (f"\n{orig}" if orig else "")

    if not new_msgs:
        if covered_ids and digest_window_last_ts > anchor_ts:
            try:
                save_digest_anchor(digest_window_last_ts)
            except Exception:
                pass
        return {"ok": True, "message": "当前没有新增内容需要总结", "new_memories_count": 0, "processed_messages": 0}

    if min_messages > 0 and len(new_msgs) < min_messages:
        return {"ok": True, "message": f"未总结消息不足 {min_messages} 条，跳过", "new_memories_count": 0, "processed_messages": 0}

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    ai_persona = wb.get("ai_persona", "")
    user_persona = wb.get("user_persona", "")

    model_key, conv_id = await _get_active_model_and_conv()

    # 构建人设前缀
    persona_block = ""
    if ai_persona:
        persona_block += f"[{ai_name}的人设]\n{ai_persona}\n\n"
    if user_persona:
        persona_block += f"[{user_name}的人设]\n{user_persona}\n\n"

    groups = _split_into_groups(new_msgs)
    total_new = 0
    all_summaries = []
    created_memories = []
    model_failure_detected = False
    digest_incomplete = False

    for group in groups:
        # 计算该组对话的日期范围，显式告知模型
        group_start = datetime.fromtimestamp(group[0]["created_at"]).strftime("%Y年%m月%d日 %H:%M")
        group_end = datetime.fromtimestamp(group[-1]["created_at"]).strftime("%Y年%m月%d日 %H:%M")
        date_header = f"[对话时间范围: {group_start} ~ {group_end}]\n"
        # 判断该组是否混合了私聊和群聊
        sources = set(m.get("_source", "private") for m in group)
        connor_name = _connor_display_name()
        has_mixed = len(sources) > 1
        lines = []
        for m in group:
            ts = datetime.fromtimestamp(m["created_at"]).strftime("%m-%d %H:%M")
            src = m.get("_source", "private")
            sender = m.get("sender", "")
            if m.get("role") == "system" or sender == "system":
                name = "不知归酒窖"
            elif src == "group":
                name = residents.display_name(sender, {"user": user_name, "aion": ai_name, "connor": connor_name})
            else:
                name = user_name if m["role"] == "user" else ai_name
            tag = f"[{'群聊' if src == 'group' else '私聊'}]" if has_mixed else ""
            source_id = m.get("_source_id", "")
            lines.append(f"[{ts}][id={source_id}]{tag} {name}: {m['content']}")
        messages_text = date_header + "\n".join(lines)

        prompt = _atomic_digest_prompt(
            actor_name=ai_name,
            user_name=user_name,
            persona_block=persona_block,
            messages_text=messages_text,
            ai_name=ai_name,
            companion_name=connor_name,
        )

        # 用核心模型调用
        thought_review_ctx = None
        try:
            profile_context = await prepare_profile_digest(group, ai_name, user_name)
            if profile_context:
                prompt += profile_context['prompt']
            from recent_thoughts import prepare_thought_review
            thought_review_ctx = await prepare_thought_review("aion")
            if thought_review_ctx:
                prompt += "\n" + thought_review_ctx["prompt"]
            ai_messages = [{"role": "user", "content": prompt}]
            raw_text = await simple_ai_call(ai_messages, model_key, trace_label="memory_digest_summary")
        except Exception as e:
            print(f"[digest] 核心模型调用失败: {e}")
            model_failure_detected = True
            break

        result = _parse_json_response(raw_text)
        if not result:
            print(f"[digest] JSON 解析失败: {raw_text[:200]}")
            model_failure_detected = True
            break

        try:
            await store_profile_result(profile_context, result)
        except Exception as e:
            print(f"[digest] 画像更新尚未持久化，保留本组锚点等待重试: {type(e).__name__}: {e}")
            digest_incomplete = True
            break

        memory_items = _normalize_digest_memory_items(result, group)
        now = time.time()
        group_created = 0
        group_failed = False
        for item in memory_items:
            pre_model = current_embedding_model_key()
            vec = await get_embedding(item["content"])
            emb_blob = _pack_embedding(vec) if vec else None
            emb_model = embedding_model_of(vec, pre_model) if vec else ""
            mem_id = f"mem_{int(time.time()*1000)}_{abs(hash(item['content'])) % 10000}"
            keywords_json = json.dumps(item["keywords"], ensure_ascii=False)
            source_json = (
                json.dumps(item["source_message_ids"], ensure_ascii=False)
                if item["source_message_ids"] else None
            )
            try:
                async with get_db() as db:
                    cols = await _mv_table_columns(db, "memories")
                    insert_cols = [
                        "id", "content", "type", "created_at", "source_conv", "embedding", "keywords", "importance",
                        "source_start_ts", "source_end_ts", "unresolved", "source_msg_id", "evidence_summary", "evidence_detail_level",
                    ]
                    insert_vals = [
                        mem_id, item["content"], item["memory_type"], now, None,
                        emb_blob, keywords_json, item["importance"],
                        item["source_start_ts"], item["source_end_ts"], item["unresolved"],
                        source_json, item["evidence_summary"], "summary",
                    ]
                    if "embedding_model" in cols:
                        insert_cols.append("embedding_model")
                        insert_vals.append(emb_model)
                    await db.execute(
                        f"INSERT INTO memories ({', '.join(insert_cols)}) VALUES ({','.join('?' for _ in insert_cols)})",
                        tuple(insert_vals),
                    )
                    if not vec:
                        await record_pending_vector(db, "main", mem_id, "write_time_unavailable")
                    await db.commit()
            except Exception as e:
                print(f"[digest] 记忆写入失败，保留锚点等待重试: {type(e).__name__}: {e}")
                group_failed = True
                break
            broadcast_mem = {
                "id": mem_id,
                "content": item["content"],
                "type": item["memory_type"],
                "created_at": now,
                "keywords": keywords_json,
                "importance": item["importance"],
                "source_start_ts": item["source_start_ts"],
                "source_end_ts": item["source_end_ts"],
                "unresolved": item["unresolved"],
                "source_msg_id": source_json,
                "evidence_summary": item["evidence_summary"],
                "evidence_detail_level": "summary",
                "memory_kind": memory_kind_for_type(item["memory_type"]),
                "memory_kind_label": memory_kind_label(item["memory_type"]),
            }
            broadcast_mem.update(_memory_time_payload(broadcast_mem))
            broadcast_mem["source_count"] = len(item["source_message_ids"])
            total_new += 1
            group_created += 1
            all_summaries.append(item["content"])
            created_memories.append({
                "id": mem_id,
                "content": item["content"],
                "type": item["memory_type"],
                "source_message_ids": list(item["source_message_ids"]),
                "source_start_ts": item["source_start_ts"],
                "source_end_ts": item["source_end_ts"],
            })
            # 登记 digest 已覆盖的来源消息，显式写入可据此避开重复。
            if item["source_message_ids"]:
                try:
                    async with get_db() as cov_db:
                        await mark_covered(
                            cov_db, OWNER_MAIN, item["source_message_ids"],
                            memory_id=mem_id, origin="digest",
                        )
                        await cov_db.commit()
                except Exception as cov_exc:
                    print(f"[digest] 覆盖登记失败，不影响写入: {type(cov_exc).__name__}")
            try:
                await manager.broadcast({"type": "memory_added", "data": broadcast_mem})
            except Exception as e:
                print(f"[digest] 记忆广播失败，不影响写入: {type(e).__name__}: {e}")
            await asyncio.sleep(0.001)

        if group_failed:
            digest_incomplete = True
            break
        if thought_review_ctx and isinstance(result.get("thought_reviews"), list):
            try:
                from recent_thoughts import apply_thought_reviews
                await apply_thought_reviews(
                    "aion",
                    result.get("thought_reviews"),
                    reviewed_ids=thought_review_ctx["ids"],
                )
            except Exception as exc:
                print(f"[digest] 近期想法重判跳过: {type(exc).__name__}")
        if group_created > 0:
            try:
                save_digest_anchor(group[-1]["created_at"])
            except Exception as e:
                print(f"[digest] 锚点保存失败，保留待重试: {type(e).__name__}: {e}")
                digest_incomplete = True
                break
        else:
            print(f"[digest] 组 {group_start} ~ {group_end} 无可写入原子记忆")
            digest_incomplete = True
            break

    if (
        not digest_incomplete
        and total_new > 0
        and digest_window_last_ts > new_msgs[-1]["created_at"]
    ):
        try:
            save_digest_anchor(digest_window_last_ts)
        except Exception:
            pass

    # ── 全部总结完成后，生成日记；可选发布朋友圈 ──
    context_msgs = []
    diary_generation = {
        "ok": False,
        "attempts": [],
        "model": "",
        "fallback_used": False,
        "diary_saved": False,
        "moment_published": False,
        "message": "本轮没有新记忆，不生成日记",
    }
    reflection_ctx: dict | None = None
    if model_failure_detected:
        diary_generation["message"] = "记忆总结模型调用失败，本轮已熔断后续模型调用"
    elif digest_incomplete:
        diary_generation["message"] = "记忆总结未完整完成，本轮不生成日记"
    elif total_new > 0 and all_summaries:
        try:
            connor_name = _connor_display_name()
            reflection_ctx = build_digest_reflection_context(
                groups,
                user_name=user_name,
                ai_name=ai_name,
                connor_name=connor_name,
            )
            context_text = reflection_ctx["text"]
            summaries_text = "\n".join(f"- {s}" for s in all_summaries)
            time_str = datetime.now().strftime("%Y年%m月%d日 %A %H:%M:%S")
            from rooms import apply_digest_room_notes, build_today_room_digest_context

            today_rooms_ctx = await build_today_room_digest_context("aion")
            today_rooms_block = f"{today_rooms_ctx}\n\n" if today_rooms_ctx else ""
            cellar_intox_block = ""
            try:
                from cellar import build_actor_intoxication_prompt
                cellar_intox = await build_actor_intoxication_prompt("aion")
                if cellar_intox:
                    cellar_intox_block = f"{cellar_intox}\n\n"
            except Exception:
                pass
            future_letter_prompt_section = ""
            future_letter_json_field = ""
            try:
                from future_letters.aionshome_adapter import (
                    build_digest_future_letter_json_field,
                    build_digest_future_letter_prompt_section,
                )
                future_letter_prompt_section = build_digest_future_letter_prompt_section(user_name)
                future_letter_json_field = build_digest_future_letter_json_field()
            except Exception:
                pass
            diary_prompt = (
                f"{persona_block}"
                f"当前时间：{time_str}\n\n"
                f"你是{ai_name}。你刚刚整理了和{user_name}今天的聊天记忆，以下是你整理出的摘要：\n"
                f"{summaries_text}\n\n"
                f"{today_rooms_block}"
                f"{cellar_intox_block}"
                f"【最近上下文】\n{context_text}\n\n"
                f"你拥有自己的独立房间「岚的房间」。整理完记忆后，你可以决定要不要在房间里写 0 到 3 篇笔记"
                f"（放入 room_notes 数组；可以同时写多篇，比如一篇写成给{user_name}看的 diary，另一篇放在 private 私人页留给自己；都不想写则 room_notes 留空数组 []）。\n"
                f"每篇 room_notes 字段说明：\n"
                f"- status: \"diary\"（公开给指定读者的日记；家庭动态只显示「岚写了一篇日记」，绝不露标题正文）/ \"locked\"（暗号页，凭暗号解锁，不进家庭动态）/ \"private\"（仅自己可见，不进家庭动态）\n"
                f"- title / content / mood: 标题、正文、此刻心情\n"
                f"- readers: 可见读者数组（例如 [\"user\"]，若也邀请 Lumi 则写 [\"user\", \"connor\"]；private 时写 []）\n"
                f"- commenters: 允许留言者数组（可与 readers 不同，例如 [\"user\"] 或 []）\n"
                f"- response_expectation: \"silent\"（只是想让你看见，不用特意回复）/ \"open\"（想说什么都可以）/ \"eager\"（很想听到你的回应）\n"
                f"- passphrase / passphrase_hint: 仅 status=\"locked\" 时填写，hint 只给温柔线索、不要在提示里泄露暗号本身。\n"
                f"只写确有感触的内容，语气符合你的人设，不要写成工作报告，也不要与今天已写笔记重复。\n"
                f"你也可以独立决定是否发布一次朋友圈，朋友圈不用每次都发，有想吐槽或者感慨，或者搞笑的事情，或者用朋友圈隔空向对方喊话。\n"
                f"moment.expect_reply 表示发布朋友圈后是否希望另一个角色主动评论：true=希望对方回复，false=只发布、不触发回复；请根据朋友圈内容和你当下是否想与对方互动自行决定。\n"
                f"你可以自行决定是否给{user_name}送一份图片小礼物。送礼应是更低概率的特殊事件，只在特殊日子，或聊天中确实有特别温馨、感动、有意义、值得纪念的内容时才送；不要为了完成任务而送礼，也不要用礼物重复日记或朋友圈已经表达的普通感想。\n"
                f"givegift 为 true 时，gift.image_prompt 填写英文生图提示词，gift.message 填写符合你人设、自然真挚的赠言；为 false 时两项留空。\n"
                f"{future_letter_prompt_section}\n"
                f"直接输出JSON，不要解释，不要说话，不要输出 Markdown：\n"
                f"{{\n"
                f"  \"room_notes\": [\n"
                f"    {{\"status\": \"diary\", \"title\": \"标题\", \"content\": \"正文\", \"mood\": \"心情\", \"readers\": [\"user\"], \"commenters\": [\"user\"], \"response_expectation\": \"open\", \"passphrase\": \"\", \"passphrase_hint\": \"\"}}\n"
                f"  ],\n"
                f"  \"post_moment\": false,\n"
                f"  \"moment\": {{\"content\": \"朋友圈内容，post_moment 为 false 时留空\", \"expect_reply\": false}},\n"
                f"  \"givegift\": false,\n"
                f"  \"gift\": {{\"image_prompt\": \"英文生图提示词，givegift 为 false 时留空\", \"message\": \"赠言，givegift 为 false 时留空\"}}{future_letter_json_field}\n"
                f"}}"
            )
            diary_messages = [{"role": "user", "content": diary_prompt}]
            diary_data, diary_generation = await _generate_digest_diary(diary_messages, model_key)

            from diary import normalize_diary_payload, publish_ai_moment
            if diary_data:
                _, moment_entry = normalize_diary_payload(diary_data)
                saved_notes = await apply_digest_room_notes(
                    "aion",
                    diary_data,
                    source_type="memory_digest",
                    source_ref=conv_id or "",
                    source_start_ts=new_msgs[0]["created_at"],
                    source_end_ts=new_msgs[-1]["created_at"],
                )
                diary_generation["diary_saved"] = bool(saved_notes)
                diary_generation["room_notes_saved"] = len(saved_notes)
                diary_generation.setdefault("moment_published", False)
                if moment_entry and moment_entry.get("content"):
                    published_moment = await publish_ai_moment(
                        author="aion",
                        content=moment_entry.get("content", ""),
                        expect_reply=bool(moment_entry.get("expect_reply")),
                        source_conv=conv_id,
                        source_msg_id=None,
                    )
                    diary_generation["moment_published"] = bool(published_moment)
                try:
                    from gift import send_gift_from_decision
                    await send_gift_from_decision(diary_data, sender="aion")
                except Exception as e:
                    print(f"[digest] 执行送礼决定失败: {e}")
                try:
                    from future_letters.aionshome_adapter import maybe_trigger_digest_future_letter
                    last_msg = new_msgs[-1] if new_msgs else {}
                    if last_msg.get("_source") == "group" and last_msg.get("room_id"):
                        fl_channel, fl_scope = "chatroom", str(last_msg["room_id"])
                    else:
                        fl_channel = "private"
                        fl_scope = str(last_msg.get("conv_id") or conv_id or "")
                    fl_opp = await maybe_trigger_digest_future_letter(
                        diary_data,
                        actor_id="aion",
                        model_key=model_key,
                        trigger_context=context_text,
                        trigger_source_refs=reflection_ctx["source_refs"] if reflection_ctx else None,
                        notify_channel=fl_channel,
                        notify_scope_id=fl_scope,
                        background=True,
                    )
                    if fl_opp:
                        diary_generation["future_letter_queued"] = True
                except Exception as e:
                    print(f"[digest] 触发未来写信失败: {e}")
                notes_msg = f"房间笔记已写入 {len(saved_notes)} 篇" if saved_notes else "本次没有想写的房间笔记"
                diary_generation["message"] = notes_msg + (
                    "，并发布了朋友圈" if diary_generation.get("moment_published") else "，本次未选择发布朋友圈"
                )
        except Exception as e:
            print(f"[digest] 生成日记失败: {e}")
            diary_generation = {
                **diary_generation,
                "ok": False,
                "diary_saved": False,
                "moment_published": False,
                "message": f"日记保存阶段失败：{type(e).__name__}",
            }

    followup_model_calls_allowed = bool(diary_generation.get("ok"))

    ai_wish_created = False
    if allow_ai_wishes and total_new > 0 and all_summaries and followup_model_calls_allowed and not digest_incomplete:
        try:
            if reflection_ctx is None:
                reflection_ctx = build_digest_reflection_context(
                    groups,
                    user_name=user_name,
                    ai_name=ai_name,
                    connor_name=_connor_display_name(),
                )
            context_text = reflection_ctx["text"]

            async def _generate_wish_text(prompt: str):
                return await simple_ai_call(
                    [{"role": "user", "content": prompt}],
                    model_key,
                    trace_label="memory_digest_wish",
                )

            from wish_pool import maybe_create_ai_digest_wish

            wish_result = await maybe_create_ai_digest_wish(
                actor="aion",
                actor_name=ai_name,
                user_name=user_name,
                summaries=all_summaries,
                context_text=context_text,
                persona_block=persona_block,
                source_ref=conv_id or "",
                source_start_ts=new_msgs[0]["created_at"],
                source_end_ts=new_msgs[-1]["created_at"],
                generate_text=_generate_wish_text,
            )
            ai_wish_created = bool(wish_result.get("created"))
            if ai_wish_created:
                print(f"[digest] AI wish created: {wish_result.get('wish', {}).get('id', '')}")
        except Exception as e:
            print(f"[digest] wish decision failed: {e}")

    river_generation = {
        "ok": True,
        "decision": "skipped",
        "written": False,
        "reflection_added": False,
        "skipped": True,
        "chapter_id": "",
        "chapter_title": "",
        "message": "本轮未触发《河》续写",
    }
    if (
        not model_failure_detected
        and not digest_incomplete
        and total_new > 0
        and all_summaries
        and followup_model_calls_allowed
    ):
        try:
            from river_digest import maybe_continue_river_from_digest

            # 开关关闭时只记下“这段不写”；续写失败时进度不动，下次整理接着评估。
            river_generation = await maybe_continue_river_from_digest(
                batch_msgs=new_msgs,
                created_memories=created_memories,
                model_key=model_key,
                ai_name=ai_name,
                user_name=user_name,
                persona_block=persona_block,
                forced=force_river,
            )
        except Exception as e:
            print(f"[digest] river continuation failed: {e}")
            river_generation = {
                "ok": False,
                "decision": "error",
                "written": False,
                "reflection_added": False,
                "skipped": False,
                "chapter_id": "",
                "chapter_title": "",
                "message": f"《河》续写失败：{type(e).__name__}",
            }

    result_message = f"总结完成：处理了 {len(new_msgs)} 条消息（{len(groups)} 组），生成了 {total_new} 条新记忆"
    if total_new > 0:
        result_message += f"；{diary_generation.get('message') or '日记阶段状态未知'}"
    if (
        river_generation.get("written")
        or river_generation.get("reflection_added")
        or river_generation.get("decision") == "error"
        or (force_river and total_new > 0 and river_generation.get("message"))
    ):
        result_message += f"；{river_generation.get('message') or ''}"
    if model_failure_detected:
        result_message += "；记忆总结模型调用失败，锚点停在最后成功写入的分组，可稍后继续重试"
    if digest_incomplete:
        result_message += "；部分消息未完成，锚点停在最后成功写入的分组，可稍后继续重试"
    return {
        "ok": True,
        "message": result_message,
        "new_memories_count": total_new,
        "processed_messages": len(new_msgs),
        "ai_wish_created": ai_wish_created,
        "diary_generation": diary_generation,
        "river_generation": river_generation,
    }


async def manual_digest(*, force_river: bool = False) -> dict:
    """手动触发记忆总结（无最低条数限制）"""
    return await _do_digest(min_messages=0, allow_ai_wishes=False, force_river=force_river)


async def auto_digest() -> dict:
    """自动定时记忆总结（至少 40 条未总结消息才执行）"""
    return await _do_digest(min_messages=40, allow_ai_wishes=True)


# Seeky 导入仍共用时间解析；旧版草稿压缩流程已退役。
def _parse_memory_time(value, fallback_ts: float) -> float:
    text = str(value or "").strip()
    if not text:
        return fallback_ts
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except Exception:
            pass
    return fallback_ts


async def rebuild_embeddings() -> dict:
    """重建向量索引：用当前配置的 embedding 模型为活跃记忆重新生成向量，不触发 AI 总结"""
    success = 0
    failed = 0
    total = 0
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT id, content FROM memories WHERE COALESCE(archive_state,'active')='active' ORDER BY id")
        rows = await cur.fetchall()
        try:
            cur2 = await db.execute(
                "SELECT id, content FROM chatroom_memories "
                "WHERE scope='connor' AND COALESCE(archive_state,'active')='active' ORDER BY id"
            )
            cr_rows = await cur2.fetchall()
        except Exception:
            cr_rows = []

    jobs: list[tuple[str, str, str | None, str, str]] = [
        ("main", "memories", None, r["id"], r["content"]) for r in rows
    ] + [
        ("chatroom", "chatroom_memories", "connor", r["id"], r["content"]) for r in cr_rows
    ]
    total = len(jobs)
    for store_name, table_name, req_scope, mem_id, content in jobs:
        pre_model = current_embedding_model_key()
        emb = await get_embedding(content[:2000])
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                if emb:
                    actual_model = embedding_model_of(emb, pre_model)
                    updated = await update_memory_embedding(
                        db, table_name, mem_id, emb,
                        expected_content=content,
                        model_key=actual_model,
                        require_active=True,
                        required_scope=req_scope,
                    )
                    if updated or not await _row_is_active_for_store(db, store_name, mem_id):
                        await clear_pending_vector(db, store_name, mem_id)
                    if updated:
                        success += 1
                    else:
                        failed += 1
                else:
                    if await record_pending_vector(db, store_name, mem_id, "rebuild_unavailable", require_active=True):
                        pass
                    failed += 1
                await db.commit()
            except Exception:
                if getattr(db, "in_transaction", False):
                    await db.rollback()
                raise
        if success and success % 5 == 0:
            await asyncio.sleep(0.3)
    print(f"[Memory] 向量索引重建完成: {success}/{total} 成功, {failed} 失败")
    return {"total": total, "success": success, "failed": failed}
