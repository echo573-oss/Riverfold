"""向量算子、Embedding 缓存、模型指纹、代际矩阵快照与缺口补算。

从 ``memory.py`` 渐进拆出的纯向量基础设施层：
- 向量编码/解码与 NumPy 批量余弦计算（支持纯 Python 回退）；
- 带 TTL、单飞请求合并与独立等待超时的 ``get_embedding``；
- ``embedding_model`` 模型指纹校验，避免换模型后同维度向量静默混算；
- 基于 ``memory_index_generations`` 的内存矩阵快照，写事务自动递增代际；
- ``memory_pending_vectors`` 写入失败审计与限时有界补算。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
import hashlib
import math
import os
import struct
import threading
import time
from typing import Any, Callable, Literal, Sequence
from urllib.parse import urlparse
import weakref

import httpx

try:
    import numpy as _np
except ImportError:
    _np = None

from config import get_embedding_config
from reply_timing import timed

_UNSET = object()

_embedding_clients: dict[str | None, httpx.AsyncClient] = {}
_EMBEDDING_CACHE_MAX = 256
_EMBEDDING_CACHE_TTL_SECONDS = 600.0
_embedding_cache: OrderedDict[tuple, tuple[float, tuple[float, ...], str]] = OrderedDict()
_embedding_inflight: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, list]] = (
    weakref.WeakKeyDictionary()
)


class TaggedEmbedding(list):
    """随当次请求配置快照生成的向量列表，绑定其实际对应的模型指纹。"""

    def __init__(self, values, *, model_key: str = ""):
        super().__init__(values)
        self.model_key = str(model_key or "").strip()


def embedding_model_of(vec, fallback: str = "") -> str:
    """优先提取向量实例自带的模型指纹，无绑定时退回请求前捕获的快照值。"""
    bound = str(getattr(vec, "model_key", "") or "").strip()
    return bound or str(fallback or "").strip()


def _pack_embedding(values: list[float]) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


def _unpack_embedding(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"{n}f", blob))


def _resolve_np(np_mod):
    return _np if np_mod is _UNSET else np_mod


def cosine_similarity(a: list[float], b: list[float], *, np_mod=_UNSET) -> float:
    np_impl = _resolve_np(np_mod)
    if not a or not b or len(a) != len(b):
        return 0.0
    if np_impl is not None:
        va = np_impl.asarray(a, dtype=np_impl.float64)
        vb = np_impl.asarray(b, dtype=np_impl.float64)
        denom = float(np_impl.linalg.norm(va) * np_impl.linalg.norm(vb))
        if denom == 0.0 or not math.isfinite(denom):
            return 0.0
        val = float(np_impl.dot(va, vb) / denom)
        return val if math.isfinite(val) else 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _valid_float32_blobs(blobs, expected_bytes: int) -> tuple[list[int], list[bytes]]:
    valid_indices: list[int] = []
    valid_blobs: list[bytes] = []
    for idx, blob in enumerate(blobs):
        if isinstance(blob, (bytes, bytearray, memoryview)) and len(blob) == expected_bytes:
            valid_indices.append(idx)
            valid_blobs.append(bytes(blob) if isinstance(blob, memoryview) else blob)
    return valid_indices, valid_blobs


def batch_cosine_similarities(query_vec, blobs, *, np_mod=_UNSET) -> list[float]:
    """批量计算单个查询向量与一组打包 float32 embedding blob 的余弦相似度。"""
    out = [0.0] * len(blobs)
    if not query_vec or not blobs:
        return out
    np_impl = _resolve_np(np_mod)
    if np_impl is not None:
        q_arr = np_impl.asarray(query_vec, dtype=np_impl.float32)
        if q_arr.ndim != 1 or q_arr.size == 0:
            return out
        q_norm = float(np_impl.linalg.norm(q_arr))
        if q_norm == 0.0 or not math.isfinite(q_norm):
            return out
        q_unit = q_arr / q_norm
        valid_indices, valid_blobs = _valid_float32_blobs(blobs, q_arr.size * 4)
        if not valid_indices:
            return out
        mat = np_impl.frombuffer(b"".join(valid_blobs), dtype=np_impl.float32).reshape(
            len(valid_indices), q_arr.size
        )
        norms = np_impl.linalg.norm(mat, axis=1)
        dots = mat @ q_unit
        nonzero = np_impl.isfinite(norms) & (norms > 0)
        sims = np_impl.zeros(len(valid_indices), dtype=np_impl.float32)
        sims[nonzero] = dots[nonzero] / norms[nonzero]
        for pos, row_idx in enumerate(valid_indices):
            val = float(sims[pos])
            out[row_idx] = val if math.isfinite(val) else 0.0
        return out

    expected_bytes = len(query_vec) * 4
    for idx, blob in enumerate(blobs):
        if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) != expected_bytes:
            continue
        try:
            mem_vec = _unpack_embedding(blob)
            out[idx] = cosine_similarity(query_vec, mem_vec, np_mod=None)
        except Exception:
            continue
    return out


def batch_cosine_matrix(query_vecs, blobs, *, np_mod=_UNSET) -> dict[tuple[int, int], float]:
    """批量计算多个查询向量与一组打包 embedding blob 的余弦相似度映射 {(row_idx, query_idx): score}。"""
    scores: dict[tuple[int, int], float] = {}
    if not query_vecs or not blobs:
        return scores
    np_impl = _resolve_np(np_mod)

    groups: dict[int, list[tuple[int, list[float] | tuple[float, ...]]]] = {}
    for q_idx, q_vec in enumerate(query_vecs):
        if isinstance(q_vec, (list, tuple)) and len(q_vec) > 0:
            groups.setdefault(len(q_vec), []).append((q_idx, q_vec))

    for dim, group in groups.items():
        if np_impl is None:
            for q_idx, q_vec in group:
                sims = batch_cosine_similarities(q_vec, blobs, np_mod=None)
                expected_bytes = dim * 4
                for row_idx, blob in enumerate(blobs):
                    if isinstance(blob, (bytes, bytearray, memoryview)) and len(blob) == expected_bytes:
                        scores[(row_idx, q_idx)] = sims[row_idx]
            continue

        valid_indices, valid_blobs = _valid_float32_blobs(blobs, dim * 4)
        if not valid_indices:
            continue

        q_units = []
        for _q_idx, q_vec in group:
            q_arr = np_impl.asarray(q_vec, dtype=np_impl.float32)
            q_norm = float(np_impl.linalg.norm(q_arr)) if q_arr.ndim == 1 and q_arr.size == dim else 0.0
            if q_norm > 0.0 and math.isfinite(q_norm):
                q_units.append(q_arr / q_norm)
            else:
                q_units.append(np_impl.zeros(dim, dtype=np_impl.float32))
        q_mat = np_impl.stack(q_units, axis=0)

        mat = np_impl.frombuffer(b"".join(valid_blobs), dtype=np_impl.float32).reshape(len(valid_indices), dim)
        norms = np_impl.linalg.norm(mat, axis=1)
        nonzero = np_impl.isfinite(norms) & (norms > 0)
        mat_unit = np_impl.zeros_like(mat)
        mat_unit[nonzero] = mat[nonzero] / norms[nonzero, None]

        sim_mat = mat_unit @ q_mat.T
        for row_pos, row_idx in enumerate(valid_indices):
            for col_pos, (q_idx, _) in enumerate(group):
                val = float(sim_mat[row_pos, col_pos])
                scores[(row_idx, q_idx)] = val if math.isfinite(val) else 0.0

    return scores


def _native_gemini_proxy() -> str | None:
    return os.environ.get("AION_GEMINI_PROXY", "").strip() or None


def _get_embedding_client(proxy: str | None = None, *, httpx_module=None) -> httpx.AsyncClient:
    mod = httpx_module or httpx
    client = _embedding_clients.get(proxy)
    if client is None or client.is_closed:
        client = mod.AsyncClient(
            timeout=30, limits=mod.Limits(keepalive_expiry=60), proxy=proxy,
        )
        _embedding_clients[proxy] = client
    return client


def clear_embedding_cache() -> None:
    """清空内存中的向量查询短时缓存。"""
    _embedding_cache.clear()


def _embedding_cache_key(ecfg: dict, text: str, proxy: str | None) -> tuple:
    key_digest = hashlib.sha256(str(ecfg["api_key"]).encode("utf-8")).hexdigest()[:16]
    return (
        bool(ecfg["use_openai"]),
        str(ecfg.get("base_url") or ""),
        str(ecfg.get("model") or ""),
        key_digest,
        proxy,
        text,
    )


async def _fetch_embedding_once(
    ecfg: dict, text: str, proxy: str | None, *, httpx_module=None
) -> list[float] | None:
    from system_logs import is_private_model_call

    if ecfg["use_openai"]:
        url = f"{ecfg['base_url']}/v1/embeddings"
        headers = {"Authorization": f"Bearer {ecfg['api_key']}", "Content-Type": "application/json"}
        body = {"model": ecfg["model"], "input": text}
        try:
            resp = await _get_embedding_client(httpx_module=httpx_module).post(url, json=body, headers=headers)
            if resp.status_code != 200:
                detail = "" if is_private_model_call() else f": {resp.text[:300]}"
                print(f"[Embedding] OpenAI 兼容调用失败 {resp.status_code}{detail}")
                return None
            return resp.json()["data"][0]["embedding"]
        except Exception as e:
            detail = "" if is_private_model_call() else f": {e}"
            print(f"[Embedding] 调用异常: {type(e).__name__}{detail}")
            return None

    model = ecfg["model"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent?key={ecfg['api_key']}"
    body = {"content": {"parts": [{"text": text}]}}
    try:
        resp = await _get_embedding_client(proxy, httpx_module=httpx_module).post(url, json=body)
        resp.raise_for_status()
        return resp.json()["embedding"]["values"]
    except Exception:
        return None


async def close_embedding_client() -> None:
    _embedding_cache.clear()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        inflight = _embedding_inflight.pop(loop, None)
        if inflight:
            pending = [entry[0] for entry in inflight.values() if not entry[0].done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
    clients = tuple(_embedding_clients.values())
    _embedding_clients.clear()
    for client in clients:
        await client.aclose()


def _normalize_openai_endpoint(raw_base: str) -> str:
    """提取不含凭据、查询参数与片段的 host[:port]/path 规范身份。"""
    text = str(raw_base or "").strip()
    if not text:
        return ""
    parsed = urlparse(text if "://" in text else f"https://{text}")
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        host_part = f"{host}:{port}"
    else:
        host_part = host
    segments = [seg for seg in (parsed.path or "").split("/") if seg]
    norm_path = ("/" + "/".join(segments)) if segments else ""
    return f"{host_part}{norm_path}"


@timed("embedding")
async def get_embedding(
    text: str,
    *,
    timeout: float | None = None,
    get_config: Callable[[], dict] | None = None,
    httpx_module=None,
) -> list[float] | None:
    """聊天召回可指定总等待上限；后台写入沿用客户端的 30 秒超时。"""
    ecfg = (get_config or get_embedding_config)()
    if not ecfg or not ecfg.get("api_key"):
        return None

    snap_model = current_embedding_model_key(ecfg)
    proxy = None if ecfg.get("use_openai") else _native_gemini_proxy()
    from system_logs import is_private_model_call

    if is_private_model_call():
        # 查询原文不进入共享缓存或并发合并表；取消时也不留下脱离调用者的任务。
        try:
            async with asyncio.timeout(timeout):
                result = await _fetch_embedding_once(ecfg, text, proxy, httpx_module=httpx_module)
        except TimeoutError:
            return None
        return TaggedEmbedding(result, model_key=snap_model) if result else None

    cache_key = _embedding_cache_key(ecfg, text, proxy)
    cached = _embedding_cache.get(cache_key)
    if cached is not None:
        if len(cached) >= 3:
            ts, vec, cached_model = cached[0], cached[1], str(cached[2] or snap_model)
        else:
            ts, vec = cached[0], cached[1]
            cached_model = snap_model
        if time.monotonic() - ts <= _EMBEDDING_CACHE_TTL_SECONDS:
            _embedding_cache.move_to_end(cache_key)
            return TaggedEmbedding(vec, model_key=cached_model)
        _embedding_cache.pop(cache_key, None)

    loop = asyncio.get_running_loop()
    loop_inflight = _embedding_inflight.setdefault(loop, {})
    entry = loop_inflight.get(cache_key)
    if entry is None or entry[0].done():
        task = asyncio.create_task(_fetch_embedding_once(ecfg, text, proxy, httpx_module=httpx_module))
        entry = [task, 0]
        loop_inflight[cache_key] = entry

    task = entry[0]
    entry[1] += 1
    try:
        if timeout is not None:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        else:
            result = await asyncio.shield(task)
    except (TimeoutError, asyncio.TimeoutError) as e:
        if ecfg.get("use_openai"):
            print(f"[Embedding] 调用异常: {type(e).__name__}: {e}")
        return None
    finally:
        entry[1] -= 1
        if entry[1] <= 0:
            if loop_inflight.get(cache_key) is entry:
                loop_inflight.pop(cache_key, None)
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(task, return_exceptions=True)
        elif task.done() and loop_inflight.get(cache_key) is entry:
            loop_inflight.pop(cache_key, None)

    if isinstance(result, list) and result:
        _embedding_cache[cache_key] = (time.monotonic(), tuple(result), snap_model)
        _embedding_cache.move_to_end(cache_key)
        while len(_embedding_cache) > _EMBEDDING_CACHE_MAX:
            _embedding_cache.popitem(last=False)
        return TaggedEmbedding(result, model_key=snap_model)
    return None


def current_embedding_model_key(ecfg: dict | None = None) -> str:
    """生成不含密钥但包含规范化路由路径的模型来源指纹，识别换模型／换路由后失效的旧向量。"""
    cfg = ecfg if ecfg is not None else get_embedding_config()
    model = str(cfg.get("model") or "").strip()
    if cfg.get("use_openai"):
        endpoint = _normalize_openai_endpoint(str(cfg.get("base_url") or ""))
        return f"openai:{endpoint}:{model}"
    return f"gemini:{model}"


def embedding_model_compatible(stored_model: str | None, current_model: str | None) -> bool:
    """历史未登记模型的旧向量保持兼容（靠维度校验），已登记模型必须一致。"""
    stored = str(stored_model or "").strip()
    current = str(current_model or "").strip()
    if not stored or not current:
        return True
    return stored == current


async def table_columns(db, table_name: str) -> set[str]:
    """安全读取表列名，兼容极简表结构与测试假连接。"""
    try:
        cur = await db.execute(f"PRAGMA table_info({table_name})")
        rows = await cur.fetchall()
        return {row[1] for row in rows if len(row) > 1}
    except Exception:
        return set()


async def update_memory_embedding(
    db,
    table: str,
    mem_id: str,
    vec: list[float],
    *,
    expected_content: str | None = None,
    model_key: str | None = None,
    require_active: bool = False,
    required_scope: str | None = None,
) -> int:
    """写入向量并同步登记 embedding_model；支持原文、活跃状态与 scope 原子保护。"""
    if not vec:
        return 0
    cols = await table_columns(db, table)
    sets = ["embedding=?"]
    params: list[Any] = [_pack_embedding(vec)]
    if "embedding_model" in cols:
        sets.append("embedding_model=?")
        resolved_model = model_key if model_key is not None else embedding_model_of(vec, current_embedding_model_key())
        params.append(resolved_model)
    if "embedding_stale" in cols:
        sets.append("embedding_stale=0")
    where = ["id=?"]
    params.append(mem_id)
    if expected_content is not None:
        where.append("content=?")
        params.append(expected_content)
    if require_active and "archive_state" in cols:
        where.append("COALESCE(archive_state,'active')='active'")
    if required_scope is not None and "scope" in cols:
        where.append("scope=?")
        params.append(required_scope)
    cur = await db.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE {' AND '.join(where)}", tuple(params))
    return max(0, int(cur.rowcount or 0))


async def _row_is_active_for_store(db, store: Literal["main", "chatroom"], mem_id: str) -> bool:
    """确认记录仍存在且处于允许写入向量的活跃状态，避免为冷档／已删卡记 pending。"""
    table, scope_sql = _store_table_and_scope(store)
    cols = await table_columns(db, table)
    arch_sql = " AND COALESCE(archive_state,'active')='active'" if "archive_state" in cols else ""
    try:
        row = await (
            await db.execute(f"SELECT 1 FROM {table} WHERE id=? AND {scope_sql}{arch_sql}", (mem_id,))
        ).fetchone()
        return row is not None
    except Exception:
        return False


async def record_pending_vector(
    db,
    store: str,
    memory_id: str,
    reason: str,
    *,
    now: float | None = None,
    require_active: bool = True,
) -> bool:
    """原子校验活跃状态后记录算向量失败原因；非活跃／已删记录绝不写入孤儿 pending。"""
    stamp = time.time() if now is None else float(now)
    reason_str = str(reason or "")[:120]
    try:
        if require_active and store in ("main", "chatroom"):
            table, scope_sql = _store_table_and_scope(store)
            cols = await table_columns(db, table)
            if cols:
                arch_sql = " AND COALESCE(archive_state,'active')='active'" if "archive_state" in cols else ""
                cur = await db.execute(
                    "INSERT INTO memory_pending_vectors(store, memory_id, reason, retry_count, last_attempt_at) "
                    "SELECT ?, ?, ?, 1, ? "
                    f"WHERE EXISTS (SELECT 1 FROM {table} WHERE id=? AND {scope_sql}{arch_sql}) "
                    "ON CONFLICT(store, memory_id) DO UPDATE SET "
                    "reason=excluded.reason, "
                    "retry_count=memory_pending_vectors.retry_count+1, "
                    "last_attempt_at=excluded.last_attempt_at",
                    (store, memory_id, reason_str, stamp, memory_id),
                )
                if max(0, int(getattr(cur, "rowcount", 0) or 0)) == 0:
                    await clear_pending_vector(db, store, memory_id)
                    return False
                return True
        await db.execute(
            "INSERT INTO memory_pending_vectors(store, memory_id, reason, retry_count, last_attempt_at) "
            "VALUES (?,?,?,1,?) "
            "ON CONFLICT(store, memory_id) DO UPDATE SET "
            "reason=excluded.reason, "
            "retry_count=memory_pending_vectors.retry_count+1, "
            "last_attempt_at=excluded.last_attempt_at",
            (store, memory_id, reason_str, stamp),
        )
        return True
    except Exception:
        return False


async def clear_pending_vector(db, store: str, memory_id: str) -> None:
    try:
        await db.execute(
            "DELETE FROM memory_pending_vectors WHERE store=? AND memory_id=?",
            (store, memory_id),
        )
    except Exception:
        pass


def _store_table_and_scope(store: Literal["main", "chatroom"]) -> tuple[str, str]:
    if store == "main":
        return "memories", "1=1"
    if store == "chatroom":
        # 聊天室记忆库按行归属：原第二槽与各位新居民的作用域都补；group 是不再使用的旧孤儿。
        return "chatroom_memories", "scope IS NOT NULL AND scope!='group'"
    raise ValueError(f"unsupported memory store: {store}")


async def find_missing_vector_rows(
    db,
    store: Literal["main", "chatroom"],
    current_model: str = "",
    *,
    limit: int = 8,
    retry_cooldown_s: float = 300.0,
) -> list[dict]:
    """以表内实际向量列与模型指纹为真相，找出需要补算的活跃记忆。"""
    table, scope_sql = _store_table_and_scope(store)
    cols = await table_columns(db, table)
    if "content" not in cols or "embedding" not in cols:
        return []
    has_model_col = "embedding_model" in cols
    if has_model_col and current_model:
        missing_cond = "(m.embedding IS NULL OR (COALESCE(m.embedding_model,'')!='' AND m.embedding_model!=?))"
        params: list[Any] = [current_model]
    else:
        missing_cond = "m.embedding IS NULL"
        params = []

    pending_cols = await table_columns(db, "memory_pending_vectors")
    if pending_cols:
        cutoff = time.time() - max(0.0, float(retry_cooldown_s))
        pending_filter = (
            "AND NOT EXISTS (SELECT 1 FROM memory_pending_vectors p "
            "WHERE p.store=? AND p.memory_id=m.id AND p.last_attempt_at > ?)"
        )
        params.extend([store, cutoff])
    else:
        pending_filter = ""

    order_expr = "COALESCE(m.created_at, 0) DESC"
    params.append(max(1, int(limit)))
    scope_col = "m.scope" if "scope" in cols else "NULL"
    sql = (
        f"SELECT m.id, m.content, {scope_col} FROM {table} m "
        f"WHERE {scope_sql} AND COALESCE(m.archive_state,'active')='active' "
        f"AND {missing_cond} {pending_filter} "
        f"ORDER BY {order_expr} LIMIT ?"
    )
    try:
        rows = await (await db.execute(sql, tuple(params))).fetchall()
    except Exception:
        return []
    return [{"id": row[0], "content": row[1], "scope": row[2]} for row in rows if row[0] and row[1]]


async def backfill_missing_vectors(
    db_getter,
    store: Literal["main", "chatroom"],
    *,
    embed_fn,
    current_model: str = "",
    max_items: int = 4,
    time_budget_s: float = 0.8,
) -> dict:
    """在严格时间预算内顺手补算缺失向量，失败记录到 pending 表且绝不抛错。"""
    if max_items <= 0 or time_budget_s <= 0:
        return {"checked": 0, "filled": 0, "failed": 0}
    try:
        async with db_getter() as db:
            missing = await find_missing_vector_rows(
                db, store, current_model, limit=max_items
            )
    except Exception:
        return {"checked": 0, "filled": 0, "failed": 0}
    if not missing:
        return {"checked": 0, "filled": 0, "failed": 0}

    from memory_fts import _temporary_busy_timeout

    table, _ = _store_table_and_scope(store)
    deadline = time.monotonic() + float(time_budget_s)
    filled = 0
    failed = 0
    for item in missing:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            break
        snap_model = str(current_model or current_embedding_model_key())
        reason = ""
        vec = None
        try:
            vec = await asyncio.wait_for(embed_fn(item["content"][:2000]), timeout=remaining)
            if not vec:
                reason = "empty"
        except (TimeoutError, asyncio.TimeoutError):
            reason = "timeout"
        except Exception as exc:
            reason = f"error:{type(exc).__name__}"

        write_rem_s = max(0.05, deadline - time.monotonic())
        write_timeout_ms = max(25, min(200, int(write_rem_s * 1000)))
        actual_model = embedding_model_of(vec, snap_model) if vec else ""
        try:
            async with db_getter() as db:
                async with _temporary_busy_timeout(db, write_timeout_ms):
                    await db.execute("BEGIN IMMEDIATE")
                    try:
                        if vec:
                            updated = await update_memory_embedding(
                                db,
                                table,
                                item["id"],
                                vec,
                                expected_content=item["content"],
                                model_key=actual_model,
                                require_active=True,
                                # 只按这一行自己的作用域写回，不跨归属改写。
                                required_scope=item.get("scope") if store == "chatroom" else None,
                            )
                            if updated:
                                await clear_pending_vector(db, store, item["id"])
                                filled += 1
                            else:
                                if await _row_is_active_for_store(db, store, item["id"]):
                                    row_chk = await (
                                        await db.execute(f"SELECT embedding, embedding_model FROM {table} WHERE id=?", (item["id"],))
                                    ).fetchone()
                                    if row_chk and row_chk[0] and embedding_model_compatible(row_chk[1], actual_model):
                                        await clear_pending_vector(db, store, item["id"])
                                    else:
                                        await record_pending_vector(db, store, item["id"], "content_changed", require_active=True)
                                else:
                                    await clear_pending_vector(db, store, item["id"])
                        else:
                            if await record_pending_vector(db, store, item["id"], reason, require_active=True):
                                failed += 1
                        await db.commit()
                    except Exception:
                        with contextlib.suppress(Exception):
                            await db.rollback()
                        raise
        except Exception:
            failed += 1
    return {"checked": len(missing), "filled": filled, "failed": failed}


def _estimate_row_meta_bytes(rows: Sequence[dict]) -> int:
    """估算快照元数据（字典条目与文本字段）占用的字节数。"""
    total = 64 * len(rows)
    for row in rows:
        total += 256
        for k, v in row.items():
            if isinstance(k, str):
                total += len(k.encode("utf-8", errors="ignore"))
            if isinstance(v, str):
                total += len(v.encode("utf-8", errors="ignore"))
            elif isinstance(v, (bytes, bytearray, memoryview)):
                total += len(v)
    return total


class _SpaceSnapshot:
    """单个记忆库的只读向量矩阵快照。"""

    __slots__ = (
        "cache_key",
        "gen",
        "file_sig",
        "rows",
        "dim_groups",
        "missing_count",
        "vector_bytes",
        "meta_bytes",
        "bytes_used",
    )

    def __init__(
        self,
        cache_key,
        gen: int,
        file_sig: tuple,
        rows: tuple[dict, ...],
        dim_groups: dict,
        missing_count: int,
        vector_bytes: int,
        meta_bytes: int = 0,
    ):
        self.cache_key = cache_key
        self.gen = gen
        self.file_sig = file_sig
        self.rows = rows
        self.dim_groups = dim_groups
        self.missing_count = missing_count
        self.vector_bytes = int(vector_bytes)
        self.meta_bytes = int(meta_bytes)
        self.bytes_used = self.vector_bytes + self.meta_bytes


class MemoryVectorIndex:
    """基于 SQLite 代际号的内存单位化向量矩阵缓存。"""

    def __init__(self, *, max_spaces: int = 8, budget_bytes: int = 256 * 2 ** 20):
        self._max_spaces = max_spaces
        self._budget_bytes = budget_bytes
        self._lock = threading.Lock()
        self._spaces: OrderedDict[tuple, _SpaceSnapshot] = OrderedDict()
        self._total_bytes = 0

    def clear(self) -> None:
        with self._lock:
            self._spaces.clear()
            self._total_bytes = 0

    async def _probe_db_state(self, db, store_key: str) -> tuple[str, tuple, int] | None:
        try:
            db_rows = await (await db.execute("PRAGMA database_list")).fetchall()
            if not db_rows:
                return None
            file_path = str(db_rows[0][2] or "").strip()
            if not file_path:
                return None
            st = os.stat(file_path)
            file_sig = (getattr(st, "st_ino", 0), getattr(st, "st_ctime_ns", 0))
            gen_row = await (
                await db.execute("SELECT gen FROM memory_index_generations WHERE key=?", (store_key,))
            ).fetchone()
            gen = int(gen_row[0]) if gen_row else 0
            return os.path.abspath(file_path), file_sig, gen
        except Exception:
            return None

    def _build_snapshot(
        self,
        cache_key: tuple,
        gen: int,
        file_sig: tuple,
        raw_rows: list[dict],
        current_model: str,
        *,
        np_impl,
    ) -> _SpaceSnapshot:
        stripped_rows: list[dict] = []
        blobs_by_dim: dict[int, tuple[list[int], list[bytes]]] = {}
        missing_count = 0

        for idx, row in enumerate(raw_rows):
            blob = row.get("embedding")
            stored_model = row.get("embedding_model")
            compatible = embedding_model_compatible(stored_model, current_model)
            row_copy = {k: v for k, v in row.items() if k != "embedding"}
            stripped_rows.append(row_copy)

            if not compatible or not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) == 0 or len(blob) % 4 != 0:
                missing_count += 1
                continue

            raw_bytes = bytes(blob) if isinstance(blob, memoryview) else blob
            dim = len(raw_bytes) // 4
            bucket = blobs_by_dim.get(dim)
            if bucket is None:
                bucket = ([], [])
                blobs_by_dim[dim] = bucket
            bucket[0].append(idx)
            bucket[1].append(raw_bytes)

        dim_groups: dict[int, tuple[list[int], Any]] = {}
        vector_bytes = 0
        if np_impl is not None:
            for dim, (indices, blob_list) in blobs_by_dim.items():
                mat = np_impl.frombuffer(b"".join(blob_list), dtype=np_impl.float32).reshape(len(indices), dim)
                norms = np_impl.linalg.norm(mat, axis=1)
                nonzero = np_impl.isfinite(norms) & (norms > 0)
                unit = np_impl.zeros_like(mat)
                unit[nonzero] = mat[nonzero] / norms[nonzero, None]
                dim_groups[dim] = (indices, unit)
                vector_bytes += int(unit.nbytes)
        else:
            for dim, (indices, blob_list) in blobs_by_dim.items():
                dim_groups[dim] = (indices, blob_list)
                vector_bytes += sum(len(b) for b in blob_list)

        meta_bytes = _estimate_row_meta_bytes(stripped_rows)
        return _SpaceSnapshot(
            cache_key=cache_key,
            gen=gen,
            file_sig=file_sig,
            rows=tuple(stripped_rows),
            dim_groups=dim_groups,
            missing_count=missing_count,
            vector_bytes=vector_bytes,
            meta_bytes=meta_bytes,
        )

    async def load_and_score(
        self,
        db,
        *,
        store_key: str,
        current_model: str,
        query_vec: list[float] | None,
        fetch_rows_fn,
        np_mod=_UNSET,
    ) -> tuple[list[dict], list[float], int]:
        """读取活跃记忆并计算余弦相似度；真实磁盘库走代际缓存，假库自动回退。"""
        np_impl = _resolve_np(np_mod)
        probe = await self._probe_db_state(db, store_key)
        snap: _SpaceSnapshot | None = None

        if probe is not None and np_impl is not None:
            db_path, file_sig, gen = probe
            cache_key = (db_path, store_key, current_model)
            with self._lock:
                cached = self._spaces.get(cache_key)
                if cached is not None and cached.gen == gen and cached.file_sig == file_sig:
                    self._spaces.move_to_end(cache_key)
                    snap = cached

        if snap is None:
            raw_rows = await fetch_rows_fn(db)
            if probe is None or np_impl is None:
                # 假 DB / :memory: / 无 NumPy：直接一次性算分，不入全局缓存
                sims = self._score_direct(raw_rows, query_vec, current_model, np_impl=np_impl)
                missing = sum(
                    1 for r in raw_rows
                    if not r.get("embedding") or not embedding_model_compatible(r.get("embedding_model"), current_model)
                )
                clean_rows = [{k: v for k, v in r.items() if k != "embedding"} for r in raw_rows]
                return clean_rows, sims, missing

            db_path, file_sig, gen = probe
            cache_key = (db_path, store_key, current_model)
            snap = self._build_snapshot(
                cache_key, gen, file_sig, raw_rows, current_model, np_impl=np_impl
            )
            # 仅在写入/读取期间代际未漂移时保留快照
            probe_after = await self._probe_db_state(db, store_key)
            if probe_after == probe:
                with self._lock:
                    old = self._spaces.pop(cache_key, None)
                    if old is not None:
                        self._total_bytes -= old.bytes_used
                    if (
                        self._max_spaces > 0
                        and self._budget_bytes > 0
                        and snap.bytes_used <= self._budget_bytes
                    ):
                        while self._spaces and (
                            len(self._spaces) >= self._max_spaces
                            or self._total_bytes + snap.bytes_used > self._budget_bytes
                        ):
                            _, evicted = self._spaces.popitem(last=False)
                            self._total_bytes -= evicted.bytes_used
                        self._spaces[cache_key] = snap
                        self._total_bytes += snap.bytes_used

        sims = self._score_snapshot(snap, query_vec, np_impl=np_impl)
        return list(snap.rows), sims, snap.missing_count

    @staticmethod
    def _score_snapshot(snap: _SpaceSnapshot, query_vec: list[float] | None, *, np_impl) -> list[float]:
        n = len(snap.rows)
        out = [0.0] * n
        if not query_vec or not n or np_impl is None:
            return out
        q_arr = np_impl.asarray(query_vec, dtype=np_impl.float32)
        if q_arr.ndim != 1 or q_arr.size == 0:
            return out
        q_norm = float(np_impl.linalg.norm(q_arr))
        if q_norm == 0.0 or not math.isfinite(q_norm):
            return out
        group = snap.dim_groups.get(int(q_arr.size))
        if not group:
            return out
        indices, unit_mat = group
        q_unit = q_arr / q_norm
        dots = unit_mat @ q_unit
        for pos, row_idx in enumerate(indices):
            val = float(dots[pos])
            out[row_idx] = val if math.isfinite(val) else 0.0
        return out

    @staticmethod
    def _score_direct(raw_rows: list[dict], query_vec: list[float] | None, current_model: str, *, np_impl) -> list[float]:
        n = len(raw_rows)
        if not query_vec or not n:
            return [0.0] * n
        blobs = [
            r.get("embedding") if embedding_model_compatible(r.get("embedding_model"), current_model) else None
            for r in raw_rows
        ]
        return batch_cosine_similarities(query_vec, blobs, np_mod=np_impl)


_VECTOR_INDEX = MemoryVectorIndex()


def get_vector_index() -> MemoryVectorIndex:
    return _VECTOR_INDEX


def clear_vector_index_cache() -> None:
    _VECTOR_INDEX.clear()
