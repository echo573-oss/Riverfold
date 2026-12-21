"""零依赖中文 FTS5 全文索引、作用域配置指纹守卫与并发安全增量预热。

设计原则：
1. 纯 Python CJK bigram + ASCII 词元分词，写入与查询严格使用同一套分词规则（保留重复词元与标点边界）；
2. ``memory_index_meta`` 按作用域（``records`` / ``messages``）分别记录
   ``fts_*_version``，版本变更时在短写锁内安全重建对应作用域；
3. 利用 ``database.py`` 触发器写入的 ``memory_fts_dirty(dirty_seq)`` 做两阶段 CAS 增量同步，
   不在持有源行读锁或网络等待时占用 SQLite 写锁；
4. 召回热路径仅执行带短 ``busy_timeout`` 的只读 FTS 查询，写入与补算完全异步后台消化。
"""

from __future__ import annotations

import resident_scenes as scenes
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import re
import time
from typing import Callable, Literal


FTS_TOKENIZER_KEY = "cjk-bigram-v1"
FTS_WRITE_FORMAT = "2"
FTS_VERSION = f"{FTS_TOKENIZER_KEY}:{FTS_WRITE_FORMAT}"

_MAX_INDEX_CHARS = 200_000
_MAX_REPEAT_BIGRAM_STREAK = 8
_MAX_QUERY_GROUPS = 24
_SEG_BOUNDARY_TOKEN = "sep0z"

_TOKEN_SCAN_RE = re.compile(r"([\u4e00-\u9fff]+|[a-zA-Z0-9]+)")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_RE = re.compile(r"[a-z0-9]+")
_DATE_YMD_RE = re.compile(r"(\d{4})[-/年](\d{1,2})(?:[-/月](\d{1,2})日?)?")

_EN_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "for", "nor", "so", "yet",
    "in", "on", "at", "by", "to", "from", "with", "of", "as", "into",
    "is", "am", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "have", "has", "had", "will", "would", "can", "could",
    "this", "that", "these", "those", "it", "its", "you", "your", "me", "my",
    "he", "she", "we", "they", "them", "not", "no", "if", "when", "what", "who",
})

_SCOPE_TABLES: dict[str, tuple[str, ...]] = {
    "records": ("memories", "chatroom_memories"),
    "messages": ("messages", "chatroom_messages"),
    "all": ("memories", "chatroom_memories", "messages", "chatroom_messages"),
}


def _date_index_tokens(ts: float | None) -> list[str]:
    if ts is None:
        return []
    try:
        val = float(ts)
        if val <= 0:
            return []
        dt = datetime.fromtimestamp(val)
    except (TypeError, ValueError, OverflowError, OSError):
        return []
    return [
        f"{dt.year}y{dt.month:02d}m{dt.day:02d}d",
        f"{dt.year}y{dt.month:02d}m",
        str(dt.year),
    ]


def _extract_query_date_tokens(text: str) -> list[str]:
    out: list[str] = []
    for match in _DATE_YMD_RE.finditer(text or ""):
        year = int(match.group(1))
        month = int(match.group(2))
        day = int(match.group(3)) if match.group(3) else None
        if not (1 <= month <= 12):
            continue
        if day is not None and 1 <= day <= 31:
            out.append(f"{year}y{month:02d}m{day:02d}d")
        out.append(f"{year}y{month:02d}m")
        out.append(str(year))
    return out


def _cjk_bigrams(segment: str, max_streak: int = _MAX_REPEAT_BIGRAM_STREAK) -> list[str]:
    if len(segment) < 2:
        return []
    out: list[str] = []
    prev = ""
    streak = 0
    for i in range(len(segment) - 1):
        bg = segment[i : i + 2]
        if bg == prev:
            streak += 1
            if streak > max_streak:
                continue
        else:
            prev = bg
            streak = 1
        out.append(bg)
    return out


def tokenize_for_fts(
    text: str,
    *,
    ts: float | None = None,
    extra_ts: tuple[float | None, ...] = (),
) -> list[str]:
    """把中英文文本与可选事件时间切成 FTS5 索引词元序列。

    保留 CJK 段内的重复 2-gram 与顺序以支持 ``哈哈哈哈`` 这类重复短语精确匹配，
    同时在不同标点分段间写入隔离边界，避免跨句误连短语。
    """
    raw = str(text or "")[:_MAX_INDEX_CHARS]
    tokens: list[str] = []
    seen_ascii: set[str] = set()
    has_cjk_output = False

    for match in _TOKEN_SCAN_RE.finditer(raw):
        piece = match.group(0)
        if "\u4e00" <= piece[0] <= "\u9fff":
            if has_cjk_output:
                tokens.append(_SEG_BOUNDARY_TOKEN)
            if len(piece) == 1:
                tokens.append(piece)
            else:
                tokens.extend(_cjk_bigrams(piece))
            has_cjk_output = True
        else:
            low = piece.lower()
            if len(low) >= 2 and low not in _EN_STOPWORDS and low not in seen_ascii:
                seen_ascii.add(low)
                tokens.append(low)

    seen_dates: set[str] = set()
    for stamp in (ts, *extra_ts):
        for d_tok in _date_index_tokens(stamp):
            if d_tok not in seen_dates:
                seen_dates.add(d_tok)
                tokens.append(d_tok)

    return tokens


def build_fts_match_query(query: str) -> str:
    """将自然查询转成安全 FTS5 查询表达式；纯单字等不适合 FTS 时返回空串。"""
    raw = str(query or "").strip()
    if not raw:
        return ""

    raw_parts = [part.strip() for part in raw.split() if part.strip()]
    groups: list[str] = []
    seen_groups: set[str] = set()
    has_single_cjk_only = False

    for part in raw_parts:
        part_cjk = _CJK_RE.findall(part)
        part_ascii = [
            t for t in _ASCII_RE.findall(part.lower()) if len(t) >= 2 and t not in _EN_STOPWORDS
        ]

        if any(len(seg) == 1 for seg in part_cjk) and not part_ascii and all(len(seg) == 1 for seg in part_cjk):
            has_single_cjk_only = True
            continue

        for seg in part_cjk:
            if len(seg) < 2:
                continue
            bgs = _cjk_bigrams(seg)
            if not bgs:
                continue
            if 2 <= len(seg) <= 5:
                expr = '"' + " ".join(bgs) + '"'
                if expr not in seen_groups:
                    seen_groups.add(expr)
                    groups.append(expr)
            else:
                for bg in bgs:
                    expr = f'"{bg}"'
                    if expr not in seen_groups:
                        seen_groups.add(expr)
                        groups.append(expr)

        for tok in part_ascii:
            expr = f'"{tok}"'
            if expr not in seen_groups:
                seen_groups.add(expr)
                groups.append(expr)

    for d_tok in _extract_query_date_tokens(raw):
        expr = f'"{d_tok}"'
        if expr not in seen_groups:
            seen_groups.add(expr)
            groups.append(expr)

    if has_single_cjk_only and not groups:
        return ""
    if not groups:
        return ""
    return " OR ".join(groups[:_MAX_QUERY_GROUPS])


def _bm25_to_score(bm25_val: float | None) -> float:
    """SQLite FTS5 bm25() 越负越相关，映射到 [0, 1) 越大越好。"""
    if bm25_val is None:
        return 0.0
    val = float(bm25_val)
    if val >= 0.0:
        return 0.0
    return -val / (1.0 - val)


def _is_locked_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


@asynccontextmanager
async def _temporary_busy_timeout(db, timeout_ms: int | None):
    if timeout_ms is None:
        yield
        return
    prev_ms: int | None = None
    changed = False
    try:
        row = await (await db.execute("PRAGMA busy_timeout")).fetchone()
        if row is not None:
            prev_ms = int(row[0])
        await db.execute(f"PRAGMA busy_timeout = {max(1, int(timeout_ms))}")
        changed = True
    except Exception:
        pass
    try:
        yield
    finally:
        if changed and prev_ms is not None:
            try:
                await db.execute(f"PRAGMA busy_timeout = {max(0, int(prev_ms))}")
            except Exception:
                pass


async def _has_fts_schema(db) -> bool:
    try:
        rows = await (
            await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('memory_index_meta','memory_fts_dirty','memory_fts_docmap','memory_fts_messages','memory_fts_records')"
            )
        ).fetchall()
        return len(rows) == 5
    except Exception:
        return False


async def _load_meta(db) -> dict[str, str]:
    rows = await (await db.execute("SELECT key, value FROM memory_index_meta")).fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


def _mismatched_scopes(meta: dict[str, str], scope: Literal["records", "messages", "all"]) -> list[Literal["records", "messages"]]:
    targets: list[Literal["records", "messages"]] = []
    if scope in ("records", "all") and meta.get("fts_records_version") != FTS_VERSION:
        targets.append("records")
    if scope in ("messages", "all") and meta.get("fts_messages_version") != FTS_VERSION:
        targets.append("messages")
    return targets


async def _ensure_dirty_seq_support(db) -> None:
    try:
        cols = {
            row[1]
            for row in await (await db.execute("PRAGMA table_info(memory_fts_dirty)")).fetchall()
        }
        if cols and "dirty_seq" not in cols:
            await db.execute("ALTER TABLE memory_fts_dirty ADD COLUMN dirty_seq INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass


async def _rebuild_scope_if_needed(
    db,
    scope: Literal["records", "messages", "all"],
    *,
    deadline: float | None = None,
) -> bool:
    """按作用域校验写入设置版本；若版本一致返回 True，需要重建则在写事务内完成。

    遇锁竞争或超出 ``deadline`` 时回滚并返回 ``False``。
    """
    meta = await _load_meta(db)
    if not _mismatched_scopes(meta, scope):
        return True
    if deadline is not None and time.monotonic() >= deadline:
        return False

    was_in_tx = bool(getattr(db, "in_transaction", False))
    try:
        if not was_in_tx:
            await db.execute("BEGIN IMMEDIATE")
        meta = await _load_meta(db)
        targets = _mismatched_scopes(meta, scope)
        if not targets:
            if not was_in_tx:
                await db.commit()
            return True

        await _ensure_dirty_seq_support(db)
        await db.execute(
            "INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1) "
            "ON CONFLICT(key) DO UPDATE SET gen = gen + 1"
        )
        seq_row = await (
            await db.execute("SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq'")
        ).fetchone()
        rebuild_seq = int(seq_row[0] if seq_row else 1)

        for target in targets:
            if deadline is not None and time.monotonic() >= deadline:
                if not was_in_tx:
                    await db.rollback()
                return False
            tables = _SCOPE_TABLES[target]
            fts_table = "memory_fts_records" if target == "records" else "memory_fts_messages"
            meta_key = "fts_records_version" if target == "records" else "fts_messages_version"
            ph = ",".join("?" for _ in tables)
            await db.execute(f"DELETE FROM {fts_table}")
            await db.execute(f"DELETE FROM memory_fts_docmap WHERE source_table IN ({ph})", tables)
            await db.execute(f"DELETE FROM memory_fts_dirty WHERE source_table IN ({ph})", tables)

            for tbl in tables:
                exists = await (
                    await db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,))
                ).fetchone()
                if not exists:
                    continue
                await db.execute(
                    "INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq) "
                    f"SELECT ?, COALESCE(id, '__rowid:' || rowid), 'upsert', 0.0, ? FROM {tbl}",
                    (tbl, rebuild_seq),
                )

            await db.execute(
                "INSERT INTO memory_index_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (meta_key, FTS_VERSION),
            )
        if not was_in_tx:
            await db.commit()
        return True
    except Exception as exc:
        if not was_in_tx:
            try:
                await db.rollback()
            except Exception:
                pass
        if _is_locked_error(exc):
            return False
        raise


def _split_row_ids(row_ids: list[str]) -> tuple[list[str], list[int]]:
    named: list[str] = []
    rowids: list[int] = []
    for rid in row_ids:
        if rid.startswith("__rowid:"):
            try:
                rowids.append(int(rid[len("__rowid:") :]))
            except ValueError:
                pass
        else:
            named.append(rid)
    return named, rowids


async def _fetch_source_rows_for_dirty(db, source_table: str, row_ids: list[str]) -> dict[str, dict]:
    named, raw_rowids = _split_row_ids(row_ids)
    out: dict[str, dict] = {}
    if source_table == "messages":
        cols = "COALESCE(id, '__rowid:' || rowid) AS row_key, id, conv_id AS window_id, role AS speaker, content, created_at"
    elif source_table == "chatroom_messages":
        cols = "COALESCE(id, '__rowid:' || rowid) AS row_key, id, room_id AS window_id, sender AS speaker, content, created_at"
    elif source_table in ("memories", "chatroom_memories"):
        cols = "COALESCE(id, '__rowid:' || rowid) AS row_key, id, content, COALESCE(keywords,'') AS keywords, created_at, source_start_ts, source_end_ts"
    else:
        return out

    async def _query(where_clause: str, params: tuple) -> None:
        cur = await db.execute(f"SELECT {cols} FROM {source_table} WHERE {where_clause}", params)
        names = [d[0] for d in cur.description]
        for row in await cur.fetchall():
            rec = dict(zip(names, row))
            out[str(rec["row_key"])] = rec

    for offset in range(0, len(named), 400):
        batch = named[offset : offset + 400]
        ph = ",".join("?" for _ in batch)
        await _query(f"id IN ({ph})", tuple(batch))
    for offset in range(0, len(raw_rowids), 400):
        batch = raw_rowids[offset : offset + 400]
        ph = ",".join("?" for _ in batch)
        await _query(f"rowid IN ({ph})", tuple(batch))
    return out


async def _count_dirty(db, tables: tuple[str, ...]) -> int:
    ph = ",".join("?" for _ in tables)
    row = await (
        await db.execute(
            f"SELECT COUNT(*) FROM memory_fts_dirty WHERE source_table IN ({ph})",
            tables,
        )
    ).fetchone()
    return int(row[0] if row else 0)


def _prepare_fts_body(source_table: str, rec: dict) -> str:
    if source_table in ("messages", "chatroom_messages"):
        return " ".join(tokenize_for_fts(str(rec.get("content") or ""), ts=rec.get("created_at")))
    ts_end = rec.get("source_end_ts")
    ts_start = rec.get("source_start_ts")
    primary_ts = ts_end or ts_start or rec.get("created_at")
    extra_ts = (ts_start,) if (ts_end and ts_start and ts_start != ts_end) else ()
    raw_text = f"{rec.get('content') or ''} {rec.get('keywords') or ''}"
    return " ".join(tokenize_for_fts(raw_text, ts=primary_ts, extra_ts=extra_ts))


async def _sync_dirty_chunk(
    db,
    tables: tuple[str, ...],
    batch_size: int,
    *,
    deadline: float | None = None,
) -> tuple[int, int]:
    """两阶段 CAS 同步一批脏项，返回 ``(applied, skipped)``。"""
    if deadline is not None and time.monotonic() >= deadline:
        return 0, 0
    ph = ",".join("?" for _ in tables)
    try:
        dirty_rows = await (
            await db.execute(
                f"SELECT source_table, row_id, op, COALESCE(dirty_seq, 0) FROM memory_fts_dirty "
                f"WHERE source_table IN ({ph}) ORDER BY updated_at ASC, dirty_seq ASC LIMIT ?",
                (*tables, max(1, int(batch_size))),
            )
        ).fetchall()
    except Exception:
        dirty_rows = await (
            await db.execute(
                f"SELECT source_table, row_id, op, 0 FROM memory_fts_dirty "
                f"WHERE source_table IN ({ph}) ORDER BY updated_at ASC LIMIT ?",
                (*tables, max(1, int(batch_size))),
            )
        ).fetchall()
    if not dirty_rows:
        return 0, 0

    snap_by_table: dict[str, dict[str, tuple[str, int]]] = {}
    for tbl, rid, op, seq in dirty_rows:
        snap_by_table.setdefault(str(tbl), {})[str(rid)] = (str(op), int(seq or 0))

    # 阶段 1：锁外拉取源行并在 Python 完成分词（避免阻塞并发写连接）
    prepared_by_table: dict[str, dict[str, dict | None]] = {}
    for tbl, ops in snap_by_table.items():
        if deadline is not None and time.monotonic() >= deadline:
            return 0, len(dirty_rows)
        upsert_ids = [rid for rid, (op, _seq) in ops.items() if op == "upsert"]
        fetched = await _fetch_source_rows_for_dirty(db, tbl, upsert_ids) if upsert_ids else {}
        prep_tbl: dict[str, dict | None] = {}
        for rid, (op, _seq) in ops.items():
            if op != "upsert":
                prep_tbl[rid] = None
                continue
            rec = fetched.get(rid)
            if not rec:
                prep_tbl[rid] = None
                continue
            body = _prepare_fts_body(tbl, rec)
            if not body:
                prep_tbl[rid] = None
                continue
            prep_tbl[rid] = {
                "raw_id": str(rec.get("id") or rid),
                "window_id": str(rec.get("window_id") or ""),
                "speaker": str(rec.get("speaker") or ""),
                "body": body,
            }
        prepared_by_table[tbl] = prep_tbl

    if deadline is not None and time.monotonic() >= deadline:
        return 0, len(dirty_rows)

    # 阶段 2：开启短写事务重验 dirty_seq 后条件写入与条件删除脏项
    was_in_tx = bool(getattr(db, "in_transaction", False))
    applied = 0
    skipped = 0
    try:
        if not was_in_tx:
            await db.execute("BEGIN IMMEDIATE")

        accepted_by_table: dict[str, list[tuple[str, str, int]]] = {}
        for tbl, ops in snap_by_table.items():
            row_ids = list(ops.keys())
            live_map: dict[str, tuple[str, int]] = {}
            for offset in range(0, len(row_ids), 400):
                batch = row_ids[offset : offset + 400]
                bph = ",".join("?" for _ in batch)
                try:
                    live_rows = await (
                        await db.execute(
                            f"SELECT row_id, op, COALESCE(dirty_seq, 0) FROM memory_fts_dirty "
                            f"WHERE source_table=? AND row_id IN ({bph})",
                            (tbl, *batch),
                        )
                    ).fetchall()
                except Exception:
                    live_rows = await (
                        await db.execute(
                            f"SELECT row_id, op, 0 FROM memory_fts_dirty "
                            f"WHERE source_table=? AND row_id IN ({bph})",
                            (tbl, *batch),
                        )
                    ).fetchall()
                for rid, live_op, live_seq in live_rows:
                    live_map[str(rid)] = (str(live_op), int(live_seq or 0))

            accepted: list[tuple[str, str, int]] = []
            for rid, (snap_op, snap_seq) in ops.items():
                if live_map.get(rid) == (snap_op, snap_seq):
                    accepted.append((rid, snap_op, snap_seq))
                else:
                    skipped += 1
            if accepted:
                accepted_by_table[tbl] = accepted

        need_msg_rowid = any(t in ("messages", "chatroom_messages") for t in accepted_by_table)
        need_rec_rowid = any(t in ("memories", "chatroom_memories") for t in accepted_by_table)
        next_msg_rowid = 1
        next_rec_rowid = 1
        if need_msg_rowid:
            row = await (
                await db.execute(
                    "SELECT COALESCE(MAX(fts_rowid), 0) FROM memory_fts_docmap "
                    "WHERE source_table IN ('messages','chatroom_messages')"
                )
            ).fetchone()
            next_msg_rowid = int(row[0] if row else 0) + 1
        if need_rec_rowid:
            row = await (
                await db.execute(
                    "SELECT COALESCE(MAX(fts_rowid), 0) FROM memory_fts_docmap "
                    "WHERE source_table IN ('memories','chatroom_memories')"
                )
            ).fetchone()
            next_rec_rowid = int(row[0] if row else 0) + 1

        for tbl, accepted in accepted_by_table.items():
            accepted_ids = [rid for rid, _op, _seq in accepted]
            existing_map: dict[str, int] = {}
            for offset in range(0, len(accepted_ids), 400):
                batch = accepted_ids[offset : offset + 400]
                bph = ",".join("?" for _ in batch)
                mapped = await (
                    await db.execute(
                        f"SELECT row_id, fts_rowid FROM memory_fts_docmap WHERE source_table=? AND row_id IN ({bph})",
                        (tbl, *batch),
                    )
                ).fetchall()
                for rid, fts_rid in mapped:
                    existing_map[str(rid)] = int(fts_rid)

            is_msg = tbl in ("messages", "chatroom_messages")
            fts_table = "memory_fts_messages" if is_msg else "memory_fts_records"

            old_rowids = list(existing_map.values())
            for offset in range(0, len(old_rowids), 400):
                batch = old_rowids[offset : offset + 400]
                bph = ",".join("?" for _ in batch)
                await db.execute(f"DELETE FROM {fts_table} WHERE rowid IN ({bph})", tuple(batch))

            prep_tbl = prepared_by_table.get(tbl, {})
            insert_fts_rows: list[tuple] = []
            upsert_docmap_rows: list[tuple] = []
            remove_docmap_ids: list[str] = []

            for rid, op, _seq in accepted:
                payload = prep_tbl.get(rid) if op == "upsert" else None
                if not payload:
                    remove_docmap_ids.append(rid)
                    continue
                if is_msg:
                    fts_rowid = next_msg_rowid
                    next_msg_rowid += 1
                    kind = "private" if tbl == "messages" else "chatroom"
                    insert_fts_rows.append((
                        fts_rowid,
                        kind,
                        payload["raw_id"],
                        payload["window_id"],
                        payload["speaker"],
                        payload["body"],
                    ))
                    upsert_docmap_rows.append((tbl, rid, fts_rowid))
                else:
                    fts_rowid = next_rec_rowid
                    next_rec_rowid += 1
                    store = "main" if tbl == "memories" else "chatroom"
                    insert_fts_rows.append((fts_rowid, store, payload["raw_id"], payload["body"]))
                    upsert_docmap_rows.append((tbl, rid, fts_rowid))

            if insert_fts_rows:
                if is_msg:
                    await db.executemany(
                        "INSERT INTO memory_fts_messages(rowid, source_kind, raw_id, window_id, speaker, body) "
                        "VALUES (?,?,?,?,?,?)",
                        insert_fts_rows,
                    )
                else:
                    await db.executemany(
                        "INSERT INTO memory_fts_records(rowid, store, memory_id, body) VALUES (?,?,?,?)",
                        insert_fts_rows,
                    )
            if upsert_docmap_rows:
                await db.executemany(
                    "INSERT INTO memory_fts_docmap(source_table, row_id, fts_rowid) VALUES (?,?,?) "
                    "ON CONFLICT(source_table, row_id) DO UPDATE SET fts_rowid=excluded.fts_rowid",
                    upsert_docmap_rows,
                )
            for offset in range(0, len(remove_docmap_ids), 400):
                batch = remove_docmap_ids[offset : offset + 400]
                bph = ",".join("?" for _ in batch)
                await db.execute(
                    f"DELETE FROM memory_fts_docmap WHERE source_table=? AND row_id IN ({bph})",
                    (tbl, *batch),
                )
            for rid, _op, snap_seq in accepted:
                await db.execute(
                    "DELETE FROM memory_fts_dirty WHERE source_table=? AND row_id=? AND COALESCE(dirty_seq, 0)=?",
                    (tbl, rid, snap_seq),
                )
            applied += len(accepted)

        if not was_in_tx:
            await db.commit()
        return applied, skipped
    except Exception as exc:
        if not was_in_tx:
            try:
                await db.rollback()
            except Exception:
                pass
        if _is_locked_error(exc):
            return 0, len(dirty_rows)
        raise


async def sync_dirty_fts(
    db,
    *,
    scope: Literal["records", "messages", "all"] = "all",
    batch_size: int = 1000,
    time_budget_s: float | None = None,
) -> tuple[int, int]:
    """分块消化脏行并提交，返回 ``(processed, remaining)``。"""
    tables = _SCOPE_TABLES.get(scope, _SCOPE_TABLES["all"])
    deadline = (time.monotonic() + float(time_budget_s)) if time_budget_s is not None else None
    busy_ms = max(25, min(200, int(float(time_budget_s) * 1000))) if time_budget_s is not None else None
    total_processed = 0
    retry_left = 4
    async with _temporary_busy_timeout(db, busy_ms):
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                break
            applied, skipped = await _sync_dirty_chunk(db, tables, batch_size, deadline=deadline)
            total_processed += applied
            if applied + skipped < batch_size and skipped == 0:
                break
            if applied == 0 and skipped > 0:
                if retry_left <= 0:
                    break
                retry_left -= 1
            if deadline is not None and time.monotonic() >= deadline:
                break
        try:
            remaining = await _count_dirty(db, tables)
        except Exception:
            remaining = 1
    return total_processed, remaining


async def ensure_fts_ready(
    db,
    *,
    scope: Literal["records", "messages", "all"] = "all",
    batch_size: int = 1000,
    time_budget_s: float | None = None,
) -> bool:
    """确认作用域 FTS5 版本一致且所有脏行已消化完毕；遇锁或超预算返回 False。"""
    if not await _has_fts_schema(db):
        return False
    deadline = (time.monotonic() + float(time_budget_s)) if time_budget_s is not None else None
    busy_ms = max(25, min(200, int(float(time_budget_s) * 1000))) if time_budget_s is not None else None
    async with _temporary_busy_timeout(db, busy_ms):
        rebuilt_ok = await _rebuild_scope_if_needed(db, scope, deadline=deadline)
        if not rebuilt_ok:
            return False
        rem_budget = (deadline - time.monotonic()) if deadline is not None else None
        if rem_budget is not None and rem_budget <= 0:
            try:
                return await _count_dirty(db, _SCOPE_TABLES.get(scope, _SCOPE_TABLES["all"])) == 0
            except Exception:
                return False
        _, remaining = await sync_dirty_fts(
            db, scope=scope, batch_size=batch_size, time_budget_s=rem_budget
        )
        return remaining == 0


async def warmup_fts_background(
    db_getter,
    *,
    delay_s: float = 1.5,
    batch_size: int = 1000,
    keep_watching: bool = False,
    poll_interval_s: float = 10.0,
    maintenance_fn: Callable[[], object] | None = None,
) -> None:
    """服务启动后分块后台预热 FTS5 索引（先记忆后聊天原文），每次提交后让出锁。

    ``keep_watching=True`` 时在预热结束后继续以低频温和巡检脏 FTS 队列与可选向量补算，
    使前台聊天召回彻底保持只读零阻塞。
    """
    try:
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        for scope in ("records", "messages"):
            while True:
                async with db_getter() as db:
                    if not await _has_fts_schema(db):
                        return
                    ok = await _rebuild_scope_if_needed(db, scope)  # type: ignore[arg-type]
                    if ok:
                        _, remaining = await sync_dirty_fts(
                            db, scope=scope, batch_size=batch_size, time_budget_s=0.25
                        )
                    else:
                        remaining = 1
                if remaining <= 0:
                    break
                await asyncio.sleep(0.05)

        while keep_watching:
            await asyncio.sleep(max(1.0, float(poll_interval_s)))
            for scope in ("records", "messages"):
                try:
                    async with db_getter() as db:
                        if not await _has_fts_schema(db):
                            break
                        ok = await _rebuild_scope_if_needed(db, scope)  # type: ignore[arg-type]
                        if ok:
                            await sync_dirty_fts(
                                db, scope=scope, batch_size=batch_size, time_budget_s=0.25
                            )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
            if maintenance_fn is not None:
                try:
                    res = maintenance_fn()
                    if asyncio.iscoroutine(res):
                        await res
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


async def search_messages_fts(
    db,
    actor: str,
    query: str,
    *,
    start_ts: float | None = None,
    end_ts: float | None = None,
    mode: str = "relevant",
    limit: int = 20,
    sync_budget_s: float | None = 0.6,
    dest=None,
) -> list[dict] | None:
    """使用 FTS5 BM25 检索历史聊天（含 NULL ID 行的 rowid 回表）；不适用或超时返回 None。

    dest 是结果要带进的窗口（memory_audience.Destination），缺省为读者自己的私聊。"""
    import memory_audience
    dest = dest or memory_audience.PRIVATE
    if actor not in ("aion", "connor"):
        raise ValueError("unsupported memory actor")
    deadline = (time.monotonic() + float(sync_budget_s)) if sync_budget_s is not None else None
    busy_ms = max(25, min(200, int(float(sync_budget_s) * 1000))) if sync_budget_s is not None else None
    if not await ensure_fts_ready(db, scope="messages", batch_size=1000, time_budget_s=sync_budget_s):
        return None
    fq = build_fts_match_query(query)
    if not fq:
        return None

    sources: list[tuple[str, str, str, str, str, str, tuple]] = []
    if actor == "aion" and dest.shared:
        sources.append(("private", "messages", "", "m.role", "m.conv_id", scenes.PRIVATE_HISTORY, ()))
    room_filter, room_params = memory_audience.message_sql(actor, dest)
    sources.append((
        "chatroom",
        "chatroom_messages",
        "JOIN chatroom_rooms r ON r.id = m.room_id",
        "m.sender",
        "m.room_id",
        room_filter,
        room_params,
    ))

    results: list[dict] = []
    seen_keys: set[tuple[str, int]] = set()
    async with _temporary_busy_timeout(db, busy_ms):
        for kind, table_name, extra_join_sql, speaker_expr, window_expr, scope_sql, scope_params in sources:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            extra_conds: list[str] = []
            extra_params: list = []
            if start_ts is not None:
                extra_conds.append("m.created_at >= ?")
                extra_params.append(start_ts)
            if end_ts is not None:
                extra_conds.append("m.created_at < ?")
                extra_params.append(end_ts)
            order_col = "m.created_at ASC, m.rowid ASC" if mode == "earliest" else (
                "m.created_at DESC, m.rowid DESC" if mode == "latest" else "bm25(memory_fts_messages) ASC, m.created_at DESC"
            )

            # 分别按主键与 __rowid 索引路径回表，兼顾有 ID 与历史 NULL ID 记录而不触发全表扫
            join_variants = (
                (
                    f"JOIN {table_name} m ON m.id = f.raw_id {extra_join_sql}",
                    "memory_fts_messages MATCH ? AND f.source_kind = ? AND f.raw_id NOT LIKE '__rowid:%'",
                ),
                (
                    f"JOIN {table_name} m ON m.id IS NULL AND m.rowid = CAST(substr(f.raw_id, 9) AS INTEGER) {extra_join_sql}",
                    "memory_fts_messages MATCH ? AND f.source_kind = ? AND f.raw_id LIKE '__rowid:%'",
                ),
            )
            for join_sql, match_cond in join_variants:
                conds = [match_cond, scope_sql, *extra_conds]
                params = [fq, kind, *scope_params, *extra_params, max(1, int(limit))]
                sql = (
                    f"SELECT m.*, m.rowid AS source_rowid, {speaker_expr} AS speaker, {window_expr} AS window_id, "
                    f"bm25(memory_fts_messages) AS fts_bm25 "
                    f"FROM memory_fts_messages f {join_sql} "
                    f"WHERE {' AND '.join(conds)} ORDER BY {order_col} LIMIT ?"
                )
                try:
                    cur = await db.execute(sql, tuple(params))
                    names = [d[0] for d in cur.description]
                    for raw in await cur.fetchall():
                        row = dict(zip(names, raw))
                        key = (kind, int(row["source_rowid"]))
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        raw_id = row["id"] if row.get("id") is not None else f"__rowid:{row['source_rowid']}"
                        row["source_id"] = f"{kind}:{raw_id}"
                        row["source_kind"] = kind
                        row["fts_score"] = _bm25_to_score(row.pop("fts_bm25", 0.0))
                        results.append(row)
                except Exception:
                    return None
    if mode == "earliest":
        results.sort(key=lambda r: (float(r.get("created_at") or 0), int(r.get("source_rowid") or 0)))
    elif mode == "latest":
        results.sort(key=lambda r: (float(r.get("created_at") or 0), int(r.get("source_rowid") or 0)), reverse=True)
    else:
        results.sort(key=lambda r: (float(r.get("fts_score") or 0), float(r.get("created_at") or 0)), reverse=True)
    return results[: max(1, int(limit))]


async def search_records_fts_readonly(
    db,
    store: Literal["main", "chatroom"],
    query: str,
    *,
    archive_state: str = "active",
    scope: str = "connor",
    limit: int = 50,
    timeout_ms: int = 120,
) -> tuple[dict[str, float], set[str], bool]:
    """严格只读检索记忆摘要卡 FTS5，返回 ``(fts_scores, dirty_row_ids, fts_ready)``。

    永不获取写锁或重建索引；遇版本不一致、锁竞争或异常直接降级返回 ``fts_ready=False``。
    """
    if store not in ("main", "chatroom"):
        raise ValueError(f"unsupported store: {store}")
    src_table = "memories" if store == "main" else "chatroom_memories"

    async with _temporary_busy_timeout(db, timeout_ms):
        try:
            if not await _has_fts_schema(db):
                return {}, set(), False
            meta = await _load_meta(db)
            if meta.get("fts_records_version") != FTS_VERSION:
                return {}, set(), False
            dirty_rows = await (
                await db.execute("SELECT row_id FROM memory_fts_dirty WHERE source_table=?", (src_table,))
            ).fetchall()
            dirty_ids = {str(r[0]) for r in dirty_rows if r and r[0] is not None}
            fq = build_fts_match_query(query)
            if not fq:
                return {}, dirty_ids, True

            if store == "main":
                join_sql = "JOIN memories m ON m.id = f.memory_id"
                extra_where = ""
                extra_params: tuple = ()
            else:
                join_sql = "JOIN chatroom_memories m ON m.id = f.memory_id"
                extra_where = " AND m.scope = ?"
                extra_params = (scope,)

            sql = (
                f"SELECT m.id, bm25(memory_fts_records) AS fts_bm25 "
                f"FROM memory_fts_records f {join_sql} "
                f"WHERE memory_fts_records MATCH ? AND f.store = ? "
                f"AND COALESCE(m.archive_state,'active') = ?{extra_where} "
                f"ORDER BY bm25(memory_fts_records) ASC LIMIT ?"
            )
            rows = await (
                await db.execute(sql, (fq, store, archive_state, *extra_params, max(1, int(limit))))
            ).fetchall()
            scores = {
                str(row[0]): _bm25_to_score(row[1])
                for row in rows
                if row[0] and str(row[0]) not in dirty_ids
            }
            return scores, dirty_ids, True
        except Exception:
            return {}, set(), False


async def search_records_fts(
    db,
    store: Literal["main", "chatroom"],
    query: str,
    *,
    archive_state: str = "active",
    scope: str = "connor",
    limit: int = 50,
    sync_budget_s: float | None = 0.6,
    read_only: bool = False,
) -> dict[str, float]:
    """用 FTS5 BM25 搜索记忆库摘要卡，返回 ``{memory_id: norm_bm25_score}``。"""
    if store not in ("main", "chatroom"):
        raise ValueError(f"unsupported store: {store}")
    if read_only:
        scores, _, _ = await search_records_fts_readonly(
            db,
            store,
            query,
            archive_state=archive_state,
            scope=scope,
            limit=limit,
            timeout_ms=max(25, min(200, int(float(sync_budget_s or 0.12) * 1000))),
        )
        return scores

    deadline = (time.monotonic() + float(sync_budget_s)) if sync_budget_s is not None else None
    busy_ms = max(25, min(200, int(float(sync_budget_s) * 1000))) if sync_budget_s is not None else None
    if not await ensure_fts_ready(db, scope="records", batch_size=1000, time_budget_s=sync_budget_s):
        return {}
    fq = build_fts_match_query(query)
    if not fq:
        return {}

    if store == "main":
        join_sql = "JOIN memories m ON m.id = f.memory_id"
        extra_where = ""
        extra_params: tuple = ()
    else:
        join_sql = "JOIN chatroom_memories m ON m.id = f.memory_id"
        extra_where = " AND m.scope = ?"
        extra_params = (scope,)

    sql = (
        f"SELECT m.id, bm25(memory_fts_records) AS fts_bm25 "
        f"FROM memory_fts_records f {join_sql} "
        f"WHERE memory_fts_records MATCH ? AND f.store = ? "
        f"AND COALESCE(m.archive_state,'active') = ?{extra_where} "
        f"ORDER BY bm25(memory_fts_records) ASC LIMIT ?"
    )
    async with _temporary_busy_timeout(db, busy_ms):
        if deadline is not None and time.monotonic() >= deadline:
            return {}
        try:
            rows = await (
                await db.execute(sql, (fq, store, archive_state, *extra_params, max(1, int(limit))))
            ).fetchall()
        except Exception:
            return {}
        return {str(row[0]): _bm25_to_score(row[1]) for row in rows if row[0]}
