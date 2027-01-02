"""Persistent, bounded AI call diagnostics shared by background and chat calls."""

import asyncio
import copy
import inspect
import json
import logging
import platform
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import uuid
from functools import wraps
from contextlib import closing, contextmanager
from contextvars import ContextVar

from fastapi import APIRouter, HTTPException
from config import BASE_DIR, DB_PATH
from routes.task_status import router as task_status_router
from memory_observability import begin_recall_dispatch, finish_recall
from stream_safety import describe_stream_error
from system_logs_archive import (
    archive_snapshot_guard,
    clear_archive_logs,
    delete_archive_log,
    drain_outbox,
    enqueue_outbox_task,
    ensure_outbox_table,
    flush_archive_outbox,
    get_archive_filter_options,
    get_archive_log_detail,
    init_and_migrate_archive,
    merge_redaction_events,
    migrate_cache_logs_to_archive,
    notify_outbox_worker,
    query_archive_logs,
    read_base_entry_from_outbox_or_archive,
    register_archive_routes,
    resolve_archive_db_path,
    sanitize_endpoint_url_with_meta,
    sanitize_entry_for_storage,
    sanitize_text_with_meta,
    sanitize_value_with_meta,
    start_archive_worker,
    stop_archive_worker,
)

LOG_DB_PATH = DB_PATH.with_name("system_logs.db")
LOG_ARCHIVE_DB_PATH = DB_PATH.with_name("system_logs_archive.db")
_DEFAULT_LOG_DB_PATH = LOG_DB_PATH
_DEFAULT_LOG_ARCHIVE_DB_PATH = LOG_ARCHIVE_DB_PATH
LIMIT = 100          # 每个分组各自保留的日志条数（私聊一组，每个聊天室房间各一组）
MAX_RAW_COMMAND_CHARS = 2000
MAX_TOOL_ARGS_CHARS = 2000
MAX_TOOL_RESULT_CHARS = 4000
MAX_ERROR_CHARS = 1500
STANDARD_GENERATION_PARAMS = ("temperature", "top_p", "max_tokens", "reasoning_effort", "seed")

log = logging.getLogger(__name__)
_active_call = ContextVar("system_log_call", default=None)
_private_model_call = ContextVar("private_model_call", default=False)
_tool_collector: ContextVar[list | None] = ContextVar("system_log_tool_collector", default=None)
_redaction_sink: ContextVar[list | None] = ContextVar("system_log_redaction_sink", default=None)
_REDACTION_HINT_LOCK = threading.Lock()
_PENDING_REDACTION_HINTS: dict[str, list[tuple[str, str]]] = {}
_UNSET = object()
_active_room_id: ContextVar = ContextVar("system_log_room_id", default=_UNSET)
_active_category: ContextVar = ContextVar("system_log_category", default=_UNSET)
_active_theater: ContextVar = ContextVar("system_log_theater", default=None)
_PRIVATE_ROOM_SQL = "(room IS NULL OR room = '')"
_CHATROOM_ROOM_SQL = "(room IS NOT NULL AND room != '')"
LOG_CATEGORIES = ("chat", "sentinel", "memory", "proactive", "other")
_SENTINEL_PROVIDERS = frozenset({"codex_sentinel", "sentinel_text", "sentinel_vision"})
_CLI_VERSION_CACHE: dict[str, str] = {}
router = APIRouter()
router.include_router(task_status_router)


def _record_redaction_events(events: list[tuple[str, str]], *, field_hint: str = "") -> None:
    if not events:
        return
    normalized = [
        (rule, field_hint or path or "text")
        for rule, path in events
        if rule
    ]
    if not normalized:
        return
    sink = _redaction_sink.get()
    if sink is not None:
        sink.extend(normalized)
        return
    entry = _active_call.get()
    if isinstance(entry, dict):
        entry.setdefault("_redactions", []).extend(normalized)


def _stash_redaction_hints(key: str | None, events: list[tuple[str, str]]) -> None:
    if not key or not events:
        return
    with _REDACTION_HINT_LOCK:
        _PENDING_REDACTION_HINTS.setdefault(key, []).extend(events)
        while len(_PENDING_REDACTION_HINTS) > 512:
            oldest = next(iter(_PENDING_REDACTION_HINTS))
            _PENDING_REDACTION_HINTS.pop(oldest, None)


def _consume_entry_redaction_hints(entry: dict) -> None:
    if not isinstance(entry, dict):
        return
    lookup_keys: list[str] = []
    if entry.get("log_id"):
        lookup_keys.append(f"log:{entry['log_id']}")
    for rec in entry.get("tool_executions") or []:
        if isinstance(rec, dict) and rec.get("call_id"):
            lookup_keys.append(f"call:{rec['call_id']}")
    if not lookup_keys:
        return
    collected: list[tuple[str, str]] = []
    with _REDACTION_HINT_LOCK:
        for k in lookup_keys:
            items = _PENDING_REDACTION_HINTS.pop(k, None)
            if items:
                collected.extend(items)
    if collected:
        merge_redaction_events(entry, collected)


def sanitize_log_text(value: object, *, field_hint: str = "") -> str:
    """对日志文本中的 URL 查询密钥、Bearer Token、API Key 前缀与显式凭证做精确脱敏。"""
    cleaned, rules = sanitize_text_with_meta(value)
    if rules:
        _record_redaction_events([(r, field_hint or "text") for r in rules])
    return cleaned


def sanitize_endpoint_url(url: object, *, field_hint: str = "runtime_info.endpoint") -> str:
    """脱敏接口 URL 中的查询参数密钥与用户名密码。"""
    cleaned, rules = sanitize_endpoint_url_with_meta(url)
    if rules:
        _record_redaction_events([(r, field_hint or "runtime_info.endpoint") for r in rules])
    return cleaned


def sanitize_log_value(value, *, field_hint: str = ""):
    """递归清洗字典、列表和字符串中的敏感凭证字段，并保留脱敏事件标记。"""
    cleaned, events = sanitize_value_with_meta(value, path=field_hint)
    if events:
        _record_redaction_events(events)
    return cleaned


def truncate_log_value(value, *, max_chars: int = MAX_TOOL_RESULT_CHARS, field_hint: str = "") -> tuple[object, bool, int | None]:
    """先脱敏再按字符预算截断，超限时明确返回截断标记与原始字符数。"""
    sanitized = sanitize_log_value(value, field_hint=field_hint)
    if sanitized is None:
        return None, False, None
    if isinstance(sanitized, (dict, list)):
        try:
            serialized = json.dumps(sanitized, ensure_ascii=False, default=str)
        except Exception:
            serialized = sanitize_log_text(sanitized, field_hint=field_hint)
        total_len = len(serialized)
        if total_len <= max_chars:
            return sanitized, False, None
        return serialized[:max_chars] + "...[已截断]", True, total_len
    text = str(sanitized)
    total_len = len(text)
    if total_len <= max_chars:
        return text, False, None
    return text[:max_chars] + "...[已截断]", True, total_len


async def get_cli_version(cache_key: str, cmd: list[str] | tuple[str, ...]) -> str:
    """异步探测并缓存 CLI 版本号，失败或超时返回 unavailable，不阻塞主流程。"""
    import shutil
    import subprocess
    from pathlib import Path

    if cache_key in _CLI_VERSION_CACHE:
        return _CLI_VERSION_CACHE[cache_key]
    if not cmd or not (Path(str(cmd[0])).is_file() or shutil.which(str(cmd[0]))):
        _CLI_VERSION_CACHE[cache_key] = "unavailable"
        return "unavailable"
    if len(cmd) >= 2 and str(cmd[1]).endswith(".js") and not Path(str(cmd[1])).exists():
        _CLI_VERSION_CACHE[cache_key] = "unavailable"
        return "unavailable"

    def _run_probe() -> str:
        res = subprocess.run(
            list(cmd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=2.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = (res.stdout or res.stderr or b"").decode("utf-8", errors="replace").strip()
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        return sanitize_log_text(first_line)[:160] if first_line else "unavailable"

    try:
        version = await asyncio.to_thread(_run_probe)
    except Exception:
        version = "unavailable"
    _CLI_VERSION_CACHE[cache_key] = version
    return version


def is_private_model_call() -> bool:
    return _private_model_call.get()


def model_error_log_detail(error: Exception) -> str:
    """私密调用的供应商报错可能回显原文；共享诊断只保留异常类型。"""
    return type(error).__name__ if is_private_model_call() else str(error)[:200]


def current_log_id() -> str | None:
    if is_private_model_call():
        return None
    entry = _active_call.get()
    return entry.get("log_id") if isinstance(entry, dict) else None


@contextmanager
def private_model_call():
    """心树等私密调用不进入共享系统日志、归档或实时调试流。"""
    tokens = [
        (var, var.set(value))
        for var, value in (
            (_private_model_call, True), (_active_call, None),
            (_tool_collector, None), (_redaction_sink, None),
        )
    ]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


@contextmanager
def collect_turn_tools(bucket: list[dict]):
    """在主回复启动前暂存 MCP / 前置指令工具记录，待主调用产生 log_id 后统一挂载。"""
    token = _tool_collector.set(bucket)
    try:
        yield bucket
    finally:
        _tool_collector.reset(token)


def emit_turn_tool_record(record: dict, *, log_id: str | None = None) -> dict:
    """记录工具调用：优先写入指定/活跃模型调用，否则放入当前回合收集器。"""
    if not isinstance(record, dict):
        return record
    entry = _active_call.get()
    if log_id or isinstance(entry, dict):
        saved = record_tool_execution(record, log_id=log_id)
        if saved is not None:
            return saved
    bucket = _tool_collector.get()
    if isinstance(bucket, list):
        bucket.append(dict(record))
    return record


def build_generation_params(
    *,
    actual_sent: dict | None = None,
    requested: dict | None = None,
    unsupported: set[str] | tuple[str, ...] = (),
    unavailable: set[str] | tuple[str, ...] = (),
    field_aliases: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
) -> dict:
    """构造实际发送给模型的生成参数记录，严格区分请求值、实际发送值与不支持/未发送。"""
    sent_clean = sanitize_log_value(dict(actual_sent or {}))
    requested_clean = sanitize_log_value(dict(requested or {})) if requested else {}
    unsupported_set = set(unsupported or ())
    unavailable_set = set(unavailable or ())
    aliases = dict(field_aliases or {})
    notes_map = dict(notes or {})
    fields: dict[str, dict] = {}
    used_wire_keys: set[str] = set()

    for std_key in STANDARD_GENERATION_PARAMS:
        wire_key = aliases.get(std_key, std_key)
        if std_key in unavailable_set:
            item = {"status": "unavailable", "value": None}
        elif std_key in unsupported_set:
            item = {"status": "unsupported", "value": None}
        elif wire_key in sent_clean and sent_clean[wire_key] is not None:
            item = {"status": "sent", "value": sent_clean[wire_key]}
            if wire_key != std_key:
                item["wire_key"] = wire_key
            used_wire_keys.add(wire_key)
        elif std_key in sent_clean and sent_clean[std_key] is not None:
            item = {"status": "sent", "value": sent_clean[std_key]}
            used_wire_keys.add(std_key)
        else:
            item = {"status": "not_sent", "value": None}
        if std_key in requested_clean:
            item["requested"] = requested_clean[std_key]
        if std_key in notes_map and notes_map[std_key]:
            item["note"] = str(notes_map[std_key])
        fields[std_key] = item

    for extra_key, extra_val in sent_clean.items():
        if extra_key in used_wire_keys or extra_key in fields:
            continue
        extra_item = {"status": "sent", "value": extra_val}
        if extra_key in requested_clean:
            extra_item["requested"] = requested_clean[extra_key]
        fields[extra_key] = extra_item

    result = {"fields": fields, "actual_sent": sent_clean}
    if requested_clean:
        result["requested"] = requested_clean
    return result


def record_generation_params(
    *,
    actual_sent: dict | None = None,
    requested: dict | None = None,
    unsupported: set[str] | tuple[str, ...] = (),
    unavailable: set[str] | tuple[str, ...] = (),
    field_aliases: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
    log_id: str | None = None,
) -> dict:
    params = build_generation_params(
        actual_sent=actual_sent,
        requested=requested,
        unsupported=unsupported,
        unavailable=unavailable,
        field_aliases=field_aliases,
        notes=notes,
    )
    entry = _active_call.get()
    if entry is not None and (log_id is None or entry.get("log_id") == log_id):
        entry["generation_params"] = params
    elif log_id:
        _patch_log_entry(log_id, lambda saved: {**saved, "generation_params": params})
    return params


def build_runtime_info(
    *,
    provider: str,
    model_key: str | None = None,
    model_id: str | None = None,
    endpoint: str | None = None,
    api_interface: str | None = None,
    model_version: str | None = None,
    response_model: str | None = None,
    system_fingerprint: str | None = None,
    response_id: str | None = None,
    environment: dict | None = None,
) -> dict:
    """构造模型运行环境与版本信息；服务端未提供版本号时明确记为 unknown。"""
    clean_version = str(model_version or "").strip()
    if not clean_version or clean_version.lower() in ("unknown", "unavailable", "none"):
        version_value = "unknown"
        version_status = "unknown"
    else:
        version_value = sanitize_log_text(clean_version)
        version_status = "available"

    env_payload = {
        "os": platform.system(),
        "python": platform.python_version(),
        **(sanitize_log_value(environment or {})),
    }
    return {
        "provider": str(provider or "unavailable"),
        "model_key": str(model_key) if model_key else "unavailable",
        "model_id": str(model_id) if model_id else "unavailable",
        "model_version": version_value,
        "model_version_status": version_status,
        "response_model": sanitize_log_text(response_model) if response_model else None,
        "system_fingerprint": sanitize_log_text(system_fingerprint) if system_fingerprint else None,
        "response_id": sanitize_log_text(response_id) if response_id else None,
        "endpoint": sanitize_endpoint_url(endpoint) if endpoint else "unavailable",
        "api_interface": str(api_interface or "unavailable"),
        "environment": env_payload,
    }


def record_runtime_info(
    *,
    provider: str,
    model_key: str | None = None,
    model_id: str | None = None,
    endpoint: str | None = None,
    api_interface: str | None = None,
    model_version: str | None = None,
    response_model: str | None = None,
    system_fingerprint: str | None = None,
    response_id: str | None = None,
    environment: dict | None = None,
    log_id: str | None = None,
) -> dict:
    entry = _active_call.get()
    if model_key is None and entry is not None and entry.get("model_key"):
        model_key = entry.get("model_key")
    info = build_runtime_info(
        provider=provider,
        model_key=model_key,
        model_id=model_id,
        endpoint=endpoint,
        api_interface=api_interface,
        model_version=model_version,
        response_model=response_model,
        system_fingerprint=system_fingerprint,
        response_id=response_id,
        environment=environment,
    )
    if entry is not None and (log_id is None or entry.get("log_id") == log_id):
        entry["runtime_info"] = info
    elif log_id:
        _patch_log_entry(log_id, lambda saved: {**saved, "runtime_info": info})
    return info


def update_runtime_info(updates: dict, *, log_id: str | None = None) -> None:
    if not updates:
        return
    clean_updates = sanitize_log_value(updates)

    def _merge(info: dict) -> dict:
        merged = dict(info or {})
        env_updates = clean_updates.get("environment")
        if isinstance(env_updates, dict):
            merged["environment"] = {**(merged.get("environment") or {}), **env_updates}
        for key, value in clean_updates.items():
            if key == "environment":
                continue
            if value is not None and value != "":
                merged[key] = value
        mv = str(merged.get("model_version") or "").strip()
        if mv and mv.lower() not in ("unknown", "unavailable", "none"):
            merged["model_version_status"] = "available"
        else:
            merged["model_version"] = "unknown"
            merged["model_version_status"] = "unknown"
        return merged

    entry = _active_call.get()
    if entry is not None and (log_id is None or entry.get("log_id") == log_id):
        entry["runtime_info"] = _merge(entry.get("runtime_info") or {})
    elif log_id:
        _patch_log_entry(log_id, lambda saved: {**saved, "runtime_info": _merge(saved.get("runtime_info") or {})})


def build_tool_execution(
    *,
    call_id: str | None = None,
    mechanism: str,
    tool_name: str,
    raw_command: object = "",
    parsed_action: str = "",
    arguments: object = None,
    result: object = None,
    status: str = "success",
    error: str | None = None,
    started_at: float | None = None,
    finished_at: float | None = None,
    duration_ms: float | None = None,
    sequence: int | None = None,
    log_id: str | None = None,
    msg_id: str | None = None,
    turn_id: str | None = None,
    round_index: int | None = None,
    extra: dict | None = None,
) -> dict:
    """构造单条工具执行记录，区分原始指令、解析参数与执行结果，并执行脱敏与截断。"""
    now = time.time()
    start_ts = float(started_at if started_at is not None else now)
    end_ts = float(finished_at if finished_at is not None else start_ts)
    if duration_ms is None:
        duration_ms = round(max(0.0, (end_ts - start_ts) * 1000.0), 2)
    else:
        duration_ms = round(max(0.0, float(duration_ms)), 2)

    resolved_call_id = str(call_id or f"tc_{uuid.uuid4().hex[:12]}")
    sink: list[tuple[str, str]] = []
    token = _redaction_sink.set(sink)
    try:
        raw_val, raw_truncated, raw_orig = truncate_log_value(
            raw_command, max_chars=MAX_RAW_COMMAND_CHARS, field_hint="tool_executions.raw_command"
        )
        args_val, args_truncated, args_orig = truncate_log_value(
            arguments, max_chars=MAX_TOOL_ARGS_CHARS, field_hint="tool_executions.arguments"
        )
        res_val, res_truncated, res_orig = truncate_log_value(
            result, max_chars=MAX_TOOL_RESULT_CHARS, field_hint="tool_executions.result"
        )
        err_val, err_truncated, _ = (
            truncate_log_value(error, max_chars=MAX_ERROR_CHARS, field_hint="tool_executions.error")
            if error else (None, False, None)
        )
        clean_tool_name = sanitize_log_text(tool_name or "unknown", field_hint="tool_executions.tool_name")
        clean_parsed_action = sanitize_log_text(
            parsed_action or tool_name or "unknown", field_hint="tool_executions.parsed_action"
        )
        clean_extra = sanitize_log_value(extra, field_hint="tool_executions.extra") if extra else None
    finally:
        _redaction_sink.reset(token)

    if sink:
        _record_redaction_events(sink)
        _stash_redaction_hints(f"call:{resolved_call_id}", sink)
        if log_id:
            _stash_redaction_hints(f"log:{log_id}", sink)

    record = {
        "call_id": resolved_call_id,
        "sequence": int(sequence) if sequence is not None else None,
        "mechanism": str(mechanism or "unknown"),
        "tool_name": clean_tool_name,
        "raw_command": raw_val if raw_val is not None else "",
        "raw_truncated": raw_truncated,
        "parsed_action": clean_parsed_action,
        "arguments": args_val,
        "arguments_truncated": args_truncated,
        "arguments_original_chars": args_orig,
        "result": res_val,
        "result_truncated": res_truncated,
        "result_original_chars": res_orig,
        "status": str(status or "success"),
        "error": err_val,
        "error_truncated": err_truncated,
        "started_at": start_ts,
        "finished_at": end_ts,
        "duration_ms": duration_ms,
        "log_id": log_id,
        "msg_id": msg_id,
        "turn_id": turn_id,
        "round_index": round_index,
    }
    if raw_truncated and raw_orig is not None:
        record["raw_original_chars"] = raw_orig
    if clean_extra:
        record["extra"] = clean_extra
    return record


def _merge_tool_records(existing: list[dict], incoming: list[dict]) -> list[dict]:
    merged = [dict(item) for item in (existing or []) if isinstance(item, dict)]
    by_id = {item.get("call_id"): idx for idx, item in enumerate(merged) if item.get("call_id")}
    for raw_item in incoming or []:
        if not isinstance(raw_item, dict):
            continue
        item = dict(raw_item)
        cid = item.get("call_id")
        if cid and cid in by_id:
            idx = by_id[cid]
            seq = merged[idx].get("sequence")
            merged[idx] = {**merged[idx], **item}
            if merged[idx].get("sequence") is None:
                merged[idx]["sequence"] = seq
        else:
            if item.get("sequence") is None:
                item["sequence"] = len(merged) + 1
            if cid:
                by_id[cid] = len(merged)
            merged.append(item)
    for idx, item in enumerate(merged, 1):
        if item.get("sequence") is None:
            item["sequence"] = idx
    return merged


def _patch_log_entry(log_id: str, updater) -> dict | None:
    if not log_id:
        return None
    updated_entry: dict | None = None
    with _connect() as db:
        row = db.execute("SELECT payload FROM logs WHERE id = ?", (log_id,)).fetchone()
        if row:
            saved = json.loads(row[0])
            sink: list[tuple[str, str]] = []
            token = _redaction_sink.set(sink)
            try:
                updated = updater(saved)
            finally:
                _redaction_sink.reset(token)
            if not isinstance(updated, dict):
                return None
            if sink:
                merge_redaction_events(updated, sink)
            _consume_entry_redaction_hints(updated)
            sanitize_entry_for_storage(updated)
            room = updated.get("room_id") or None
            payload_json = json.dumps(updated, ensure_ascii=False, default=str)
            db.execute("UPDATE logs SET payload = ?, room = ? WHERE id = ?", (payload_json, room, log_id))
            enqueue_outbox_task(db, log_id, payload_json, op="upsert")
            updated_entry = updated
    if updated_entry is not None:
        notify_outbox_worker(log_db_path=LOG_DB_PATH, archive_db_path=resolve_archive_db_path())
        return updated_entry

    # 条目已从 100 条热缓存淘汰或清空时，直接从 Outbox/长期归档读取基线并投递 Outbox 更新，不回填热缓存
    archived_saved = read_base_entry_from_outbox_or_archive(
        log_id, log_db_path=LOG_DB_PATH, archive_db_path=resolve_archive_db_path()
    )
    if not isinstance(archived_saved, dict):
        return None
    sink = []
    token = _redaction_sink.set(sink)
    try:
        updated = updater(archived_saved)
    finally:
        _redaction_sink.reset(token)
    if not isinstance(updated, dict):
        return None
    if sink:
        merge_redaction_events(updated, sink)
    _consume_entry_redaction_hints(updated)
    sanitize_entry_for_storage(updated)
    payload_json = json.dumps(updated, ensure_ascii=False, default=str)
    with _connect() as db:
        enqueue_outbox_task(db, log_id, payload_json, op="upsert")
    notify_outbox_worker(log_db_path=LOG_DB_PATH, archive_db_path=resolve_archive_db_path())
    return updated


def record_tool_execution(record: dict, *, log_id: str | None = None) -> dict | None:
    """向当前活跃调用或指定 log_id 记录一条工具执行明细。"""
    if not isinstance(record, dict):
        return None
    entry = _active_call.get()
    target_log_id = log_id or (entry.get("log_id") if isinstance(entry, dict) else None)
    enriched = dict(record)
    if target_log_id and not enriched.get("log_id"):
        enriched["log_id"] = target_log_id
    if isinstance(entry, dict) and (log_id is None or entry.get("log_id") == target_log_id):
        if not enriched.get("turn_id") and entry.get("turn_id"):
            enriched["turn_id"] = entry["turn_id"]
        if not enriched.get("msg_id") and entry.get("msg_id"):
            enriched["msg_id"] = entry["msg_id"]
        entry["tool_executions"] = _merge_tool_records(entry.get("tool_executions") or [], [enriched])
        return entry["tool_executions"][-1]
    if target_log_id:
        updated = _patch_log_entry(
            target_log_id,
            lambda saved: {
                **saved,
                "tool_executions": _merge_tool_records(saved.get("tool_executions") or [], [enriched]),
            },
        )
        if updated:
            return (updated.get("tool_executions") or [enriched])[-1]
    return enriched


async def append_tool_executions(
    log_id: str | None,
    records: list[dict],
    *,
    msg_id: str | None = None,
    turn_id: str | None = None,
    publish: bool = True,
) -> dict | None:
    """批量将工具执行记录关联到指定模型请求，并按需广播最新日志。"""
    if not log_id or not records:
        return None
    prepared = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        item = dict(rec)
        item["log_id"] = log_id
        if msg_id and not item.get("msg_id"):
            item["msg_id"] = msg_id
        if turn_id and not item.get("turn_id"):
            item["turn_id"] = turn_id
        prepared.append(item)
    if not prepared:
        return None

    entry = _active_call.get()
    if isinstance(entry, dict) and entry.get("log_id") == log_id:
        entry["tool_executions"] = _merge_tool_records(entry.get("tool_executions") or [], prepared)
        if publish:
            await _publish(entry)
        return entry

    updated = _patch_log_entry(
        log_id,
        lambda saved: {
            **saved,
            **({"msg_id": msg_id} if msg_id and not saved.get("msg_id") else {}),
            **({"turn_id": turn_id} if turn_id and not saved.get("turn_id") else {}),
            "tool_executions": _merge_tool_records(saved.get("tool_executions") or [], prepared),
        },
    )
    if updated and publish:
        try:
            await _broadcast(updated)
        except Exception:
            log.exception("Unable to broadcast updated tool executions")
    return updated


async def update_tool_execution(
    log_id: str | None,
    call_id: str,
    *,
    result: object = None,
    status: str | None = None,
    error: str | None = None,
    started_at: float | None = None,
    finished_at: float | None = None,
    duration_ms: float | None = None,
    extra: dict | None = None,
    publish: bool = True,
) -> dict | None:
    """在异步后台工具完成后，按 call_id 原地回填结果、状态与耗时。"""
    if not log_id or not call_id:
        return None

    def _apply(saved: dict) -> dict:
        items = copy.deepcopy(saved.get("tool_executions") or [])
        target_idx = next((i for i, it in enumerate(items) if it.get("call_id") == call_id), None)
        if target_idx is None:
            return saved
        item = items[target_idx]
        now = time.time()
        end_ts = float(finished_at if finished_at is not None else now)
        start_ts = float(started_at if started_at is not None else item.get("started_at") or end_ts)
        if duration_ms is not None:
            item["duration_ms"] = round(max(0.0, float(duration_ms)), 2)
        else:
            item["duration_ms"] = round(max(0.0, (end_ts - start_ts) * 1000.0), 2)
        item["started_at"] = start_ts
        item["finished_at"] = end_ts
        if status is not None:
            item["status"] = str(status)
        if result is not None:
            res_val, res_truncated, res_orig = truncate_log_value(result, max_chars=MAX_TOOL_RESULT_CHARS)
            item["result"] = res_val
            item["result_truncated"] = res_truncated
            item["result_original_chars"] = res_orig
        if error is not None:
            err_val, err_truncated, _ = truncate_log_value(error, max_chars=MAX_ERROR_CHARS) if error else (None, False, None)
            item["error"] = err_val
            item["error_truncated"] = err_truncated
        if extra:
            item["extra"] = {**(item.get("extra") or {}), **sanitize_log_value(extra)}
        items[target_idx] = item
        return {**saved, "tool_executions": items}

    entry = _active_call.get()
    if isinstance(entry, dict) and entry.get("log_id") == log_id:
        updated = _apply(entry)
        entry["tool_executions"] = updated["tool_executions"]
        if publish:
            await _publish(entry)
        return entry

    updated = _patch_log_entry(log_id, _apply)
    if updated and publish:
        try:
            await _broadcast(updated)
        except Exception:
            log.exception("Unable to broadcast tool execution update")
    return updated


@contextmanager
def room_log_context(room_id: str | None):
    """显式绑定（或用 None 清除）当前协程树的聊天室 room_id 归属。"""
    normalized = str(room_id).strip() if room_id else None
    token = _active_room_id.set(normalized or None)
    try:
        yield
    finally:
        _active_room_id.reset(token)


@contextmanager
def log_category_context(category: str | None):
    """显式绑定当前协程树的系统日志分类（chat/sentinel/memory/proactive/other）。"""
    normalized = str(category or "").strip().lower()
    value = normalized if normalized in LOG_CATEGORIES else None
    token = _active_category.set(value)
    try:
        yield
    finally:
        _active_category.reset(token)


@contextmanager
def theater_log_context(conv_id: str, operation: str, **info):
    """将本次模型调用绑定到剧场独立日志，不改变模型的会话或缓存参数。"""
    token = _active_theater.set({"conv_id": conv_id, "operation": operation, **info} if conv_id else None)
    try:
        yield
    finally:
        _active_theater.reset(token)


def classify_log_category(
    entry: dict,
    *,
    stack_sources: list[str] | tuple[str, ...] | None = None,
    ignore_existing: bool = False,
) -> str:
    """根据显式分类、调用栈与字段特征把系统日志归入统一分类。"""
    if not ignore_existing:
        explicit = str(entry.get("category") or "").strip().lower()
        if explicit in LOG_CATEGORIES:
            return explicit

    if entry.get("log_kind") == "ambient_voice":
        return "sentinel"

    source = str(entry.get("source") or "")
    candidates = [s for s in (stack_sources or ()) if s] or ([source] if source else [])

    # 环境语音 / 后置 / 做饭哨兵优先于通用聊天室模块前缀判定
    if any(
        c.startswith(("post_sentinel.", "kitchen_sentinel."))
        or c == "routes.chatroom._judge_ambient_voice"
        or "_judge_ambient_voice" in c
        for c in candidates
    ):
        return "sentinel"

    if any(
        c.startswith((
            "life_diary.",
            "memory_compression.",
            "river_digest.",
            "persona_evolution.",
            "profile_initialize.",
        ))
        or (
            c.startswith("memory.")
            and not c.startswith(("memory._call_sentinel_text", "memory._call_sentinel_vision"))
        )
        for c in candidates
    ):
        return "memory"

    if any(
        c == "kitchen_chat.generate_plan"
        or c.startswith((
            "routes.kitchen.",
            "routes.moments.",
            "english_corner.",
            "gift.",
            "image_gen.",
            "song_gen.",
            "routes.book.",
            "routes.date_theater.",
            "routes.theater.",
            "theater_studio.",
            "routes.doudizhu.",
            "routes.ghost_forest.",
            "routes.seeky.",
            "routes.playground.",
            "qq_social.",
            "fund.",
        ))
        for c in candidates
    ):
        return "other"

    if any(c.startswith(("schedule.", "camera.", "location.", "autonomy.")) for c in candidates):
        return "proactive"

    if any(
        c.startswith(("routes.chat.", "routes.chatroom.", "chatroom.stream_connor_cli", "mcp_chat."))
        for c in candidates
    ):
        return "chat"

    if any(c.startswith("chatroom.") for c in candidates):
        return "memory"

    provider = str(entry.get("provider") or "").strip().lower()
    if provider in _SENTINEL_PROVIDERS or any(
        c.startswith(("memory._call_sentinel_text", "memory._call_sentinel_vision"))
        or "sentinel" in c.lower()
        for c in candidates
    ):
        return "sentinel"

    if source.startswith("kitchen_chat."):
        if (
            entry.get("type") == "debug"
            or entry.get("actor")
            or entry.get("msg_id")
            or entry.get("turn_id")
            or entry.get("room_id")
        ):
            return "chat"
        return "other"

    if not source and entry.get("type") == "debug":
        return "chat"

    return "other"


@contextmanager
def _connect():
    db = sqlite3.connect(LOG_DB_PATH, timeout=10)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS logs (id TEXT PRIMARY KEY, started REAL, payload TEXT)")
            _ensure_room_column(db)
            ensure_outbox_table(db)
            yield db
    finally:
        db.close()


def _ensure_room_column(db):
    """幂等迁移：把 room_id 提成独立列。

    分组裁剪要按 room 分组，若每次都从 payload 里 json_extract，就得把每行
    上万字节的 prompt 全文解析一遍（实测 400 行约 23ms/次，落在每次 AI 调用上）。
    独立列 + 索引后裁剪只扫小字段，开销可以忽略。
    """
    columns = {row[1] for row in db.execute("PRAGMA table_info(logs)")}
    if "room" not in columns:
        db.execute("ALTER TABLE logs ADD COLUMN room TEXT")
        db.execute("UPDATE logs SET room = NULLIF(json_extract(payload, '$.room_id'), '')")
    db.execute("CREATE INDEX IF NOT EXISTS idx_logs_room_started ON logs(room, started DESC)")


def _normalize_room_key(room_id) -> str | None:
    raw = str(room_id or "").strip()
    return raw or None


def _prune_room_logs(db, room: str | None, limit: int = LIMIT) -> None:
    """仅按 (room, started DESC) 索引裁剪本次写入所属的房间分组，避免全表扫描。"""
    if room is None:
        if db.execute("SELECT 1 FROM logs WHERE room = '' LIMIT 1").fetchone():
            db.execute("UPDATE logs SET room = NULL WHERE room = ''")
        db.execute(
            "DELETE FROM logs WHERE room IS NULL AND rowid NOT IN ("
            "  SELECT rowid FROM logs WHERE room IS NULL ORDER BY started DESC, rowid DESC LIMIT ?"
            ")",
            (limit,),
        )
    else:
        db.execute(
            "DELETE FROM logs WHERE room = ? AND rowid NOT IN ("
            "  SELECT rowid FROM logs WHERE room = ? ORDER BY started DESC, rowid DESC LIMIT ?"
            ")",
            (room, room, limit),
        )


def save_log(entry):
    if isinstance(entry, dict):
        _consume_entry_redaction_hints(entry)
        sanitize_entry_for_storage(entry)
    room = _normalize_room_key(entry.get("room_id"))
    payload_json = json.dumps(entry, ensure_ascii=False, default=str)
    with _connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO logs (id, started, payload, room) VALUES (?, ?, ?, ?)",
            (entry["log_id"], entry["started_at"], payload_json, room),
        )
        # 在同一 SQLite 事务内先持久化 Outbox，再仅裁剪本次写入所属房间的 100 条热缓存
        enqueue_outbox_task(db, entry["log_id"], payload_json, op="upsert")
        _prune_room_logs(db, room, LIMIT)
    notify_outbox_worker(log_db_path=LOG_DB_PATH, archive_db_path=resolve_archive_db_path())


def _normalize_scope(scope: str | None) -> str | None:
    value = (scope or "").strip().lower()
    if not value:
        return None
    if value not in ("private", "chatroom"):
        raise HTTPException(400, "scope 仅支持 private 或 chatroom")
    return value


def read_usage_metrics(meta: dict, *, legacy_provider: str | None = None) -> dict:
    """读取供应商归一化用量；旧日志仅以原始字段补齐，不把缺失换算成零。"""
    raw = meta.get("raw")
    raw = raw if isinstance(raw, dict) else {}
    prompt_details = raw.get("prompt_tokens_details")
    completion_details = raw.get("completion_tokens_details")

    def count(*values):
        return next((n for n in values if type(n) is int and n >= 0), None)

    hit = count(meta.get("cached_tokens"), meta.get("cached_input_tokens"),
                meta.get("cache_read_input_tokens"), meta.get("prompt_cache_hit_tokens"),
                prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None,
                raw.get("cached_input_tokens"), raw.get("cachedReadTokens"),
                raw.get("cache_read_tokens"), raw.get("cachedContentTokenCount"),
                raw.get("cache_read_input_tokens"), raw.get("prompt_cache_hit_tokens"))
    total_input = count(meta.get("prompt_tokens"), raw.get("prompt_tokens"), raw.get("promptTokenCount"))
    if total_input is None and "cache_creation_input_tokens" not in meta:
        total_input = count(meta.get("input_tokens"), raw.get("input_tokens"))
    legacy_agy_split = legacy_provider == "antigravity_acp" and "inputTokens" in raw
    if legacy_agy_split and "cachedReadTokens" not in raw:
        hit = None  # 历史 AGY 适配会在未返回缓存字段时填 0。
    if hit is None and (legacy_agy_split or raw.get("uncached_input_tokens") is not None):
        # 旧总 Token 口径照旧；缺少缓存读取时不能把未命中输入当成总输入。
        total_input = None
    total_output = count(meta.get("completion_tokens"), meta.get("output_tokens"),
                         raw.get("completion_tokens"), raw.get("output_tokens"), raw.get("candidatesTokenCount"))
    miss = count(meta.get("uncached_input_tokens"), raw.get("prompt_cache_miss_tokens"),
                 raw.get("inputTokens") if legacy_agy_split else None)
    if miss is None and hit is not None and total_input is not None and hit <= total_input:
        miss = total_input - hit

    # 旧版 Codex 归一化会在原字段缺失时补 0；只有细分字段或新归一化字段能证明历史零值。
    old_codex_reasoning = raw.get("reasoning_output_tokens")
    if legacy_provider == "codex_cli" and old_codex_reasoning == 0:
        old_codex_reasoning = None
    reasoning = count(meta.get("reasoning_tokens"), meta.get("reasoning_output_tokens"),
                      completion_details.get("reasoning_tokens") if isinstance(completion_details, dict) else None,
                      raw.get("thoughtTokens"), raw.get("thoughtsTokenCount"), raw.get("thinking_tokens"),
                      raw.get("reasoningOutputTokens"), old_codex_reasoning)
    reasoning_status = "missing" if reasoning is None else "measured"
    if reasoning == 0 and str(meta.get("reasoning_content") or "").strip():
        reasoning, reasoning_status = None, "unreliable_merged"
    return {
        "input_tokens": total_input,
        "output_tokens": total_output,
        "total_tokens": count(meta.get("total_tokens"), raw.get("total_tokens"), raw.get("totalTokenCount")),
        "cached_tokens": hit,
        "uncached_input_tokens": miss,
        "cache_hit": hit > 0 if hit is not None else meta.get("cache_hit"),
        "reasoning_tokens": reasoning,
        "reasoning_tokens_status": reasoning_status,
    }


def read_logged_usage(log_ids: set[str]) -> dict[str, dict]:
    """按既有调用 ID 批量读取用量。只读，不为打开历史实验触发日志迁移。"""
    result = {}
    pending = set(log_ids)
    for path, table in ((LOG_DB_PATH, "logs"), (resolve_archive_db_path(log_db_path=LOG_DB_PATH), "log_archive")):
        if not pending or not path.is_file():
            continue
        ids = list(pending)
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                for start in range(0, len(ids), 500):
                    batch = ids[start:start + 500]
                    placeholders = ",".join("?" for _ in batch)
                    for log_id, usage in db.execute(
                        f"SELECT id, json_extract(payload, '$.usage') FROM {table} WHERE id IN ({placeholders})",
                        batch,
                    ):
                        if usage:
                            result[log_id] = json.loads(usage)
                            pending.discard(log_id)
        except sqlite3.OperationalError:
            # 日志可能尚未初始化或正在被归档；历史缺数不影响实验窗读取。
            continue
    return result


def _safe_nonneg_int(value) -> int:
    try:
        parsed = int(value or 0)
        return parsed if parsed > 0 else 0
    except (TypeError, ValueError):
        return 0


def _extract_entry_token_counts(entry: dict) -> tuple[int, int]:
    usage = entry.get("usage")
    if not isinstance(usage, dict):
        return 0, 0
    raw = usage.get("raw") if isinstance(usage.get("raw"), dict) else {}
    input_tokens = _safe_nonneg_int(
        usage.get("prompt_tokens")
        or usage.get("input_tokens")
        or raw.get("prompt_tokens")
        or raw.get("input_tokens")
        or raw.get("promptTokenCount")
        or 0
    )
    prompt_details = raw.get("prompt_tokens_details")
    details_cached = prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else 0
    cached_tokens = _safe_nonneg_int(
        details_cached
        or raw.get("cached_input_tokens")
        or raw.get("cache_read_tokens")
        or raw.get("cache_read_input_tokens")
        or raw.get("cachedContentTokenCount")
        or 0
    )
    return input_tokens, cached_tokens


def summarize_cache_stats(entries: list[dict] | None) -> dict:
    """汇总日志条目中的 CLI 会话复用率、未命中原因、慢变去重节省与缓存 token 命中率。"""
    tracked_calls = 0
    reused_calls = 0
    missed_calls = 0
    miss_reasons: dict[str, int] = {}
    deduped_slot_counts: dict[str, int] = {}
    total_deduped_saved_chars = 0
    total_prompt_saved_chars = 0
    total_input_tokens = 0
    total_cached_tokens = 0
    provider_acc: dict[str, dict[str, int]] = {}

    for entry in entries or ():
        if not isinstance(entry, dict):
            continue
        runtime_info = entry.get("runtime_info")
        if not isinstance(runtime_info, dict):
            continue
        env = runtime_info.get("environment")
        if not isinstance(env, dict) or not isinstance(env.get("session_reuse"), bool):
            continue

        reused = bool(env["session_reuse"])
        provider = str(runtime_info.get("provider") or entry.get("provider") or "unknown")
        in_tok, cached_tok = _extract_entry_token_counts(entry)

        tracked_calls += 1
        total_input_tokens += in_tok
        total_cached_tokens += cached_tok

        p_bucket = provider_acc.setdefault(
            provider,
            {"tracked_calls": 0, "reused_calls": 0, "input_tokens": 0, "cached_tokens": 0},
        )
        p_bucket["tracked_calls"] += 1
        p_bucket["input_tokens"] += in_tok
        p_bucket["cached_tokens"] += cached_tok

        if reused:
            reused_calls += 1
            p_bucket["reused_calls"] += 1
        else:
            missed_calls += 1
            reason = str(env.get("cache_miss_reason") or "").strip() or "unknown"
            miss_reasons[reason] = miss_reasons.get(reason, 0) + 1

        slots = env.get("deduped_slots")
        if isinstance(slots, list):
            for slot in slots:
                slot_key = str(slot or "").strip()
                if slot_key:
                    deduped_slot_counts[slot_key] = deduped_slot_counts.get(slot_key, 0) + 1

        total_deduped_saved_chars += _safe_nonneg_int(env.get("deduped_saved_chars"))
        total_prompt_saved_chars += _safe_nonneg_int(env.get("prompt_saved_chars"))

    by_provider = {
        prov: {
            "tracked_calls": acc["tracked_calls"],
            "reused_calls": acc["reused_calls"],
            "reuse_rate": round(acc["reused_calls"] * 100.0 / acc["tracked_calls"], 1) if acc["tracked_calls"] else None,
            "token_cache_hit_rate": round(acc["cached_tokens"] * 100.0 / acc["input_tokens"], 1) if acc["input_tokens"] else None,
        }
        for prov, acc in sorted(provider_acc.items())
    }

    return {
        "tracked_calls": tracked_calls,
        "reused_calls": reused_calls,
        "missed_calls": missed_calls,
        "reuse_rate": round(reused_calls * 100.0 / tracked_calls, 1) if tracked_calls else None,
        "miss_reasons": miss_reasons,
        "deduped_slot_counts": deduped_slot_counts,
        "total_deduped_saved_chars": total_deduped_saved_chars,
        "total_prompt_saved_chars": total_prompt_saved_chars,
        "total_input_tokens": total_input_tokens,
        "total_cached_tokens": total_cached_tokens,
        "token_cache_hit_rate": round(total_cached_tokens * 100.0 / total_input_tokens, 1) if total_input_tokens else None,
        "by_provider": by_provider,
    }


@router.get("/api/system-logs/cache-stats")
def get_cache_stats(room_id: str | None = None, scope: str | None = None):
    """返回当前分组最近 LIMIT 条系统日志中的会话复用与缓存命中统计。"""
    entries = list_logs(room_id=room_id, scope=scope)
    return summarize_cache_stats(entries)


@router.get("/api/system-logs")
def list_logs(room_id: str | None = None, scope: str | None = None):
    """按房间或范围返回最近 LIMIT 条系统日志：
    - 带非空 room_id：返回该聊天室房间最近 LIMIT 条
    - scope='private' 或 room_id=''：仅返回主私聊与非聊天室系统日志
    - scope='chatroom'：仅返回聊天室日志
    - 都不传：保持向后兼容，返回全局最近 LIMIT 条
    """
    scope_norm = _normalize_scope(scope)
    with _connect() as db:
        if room_id:
            if scope_norm == "private":
                return []
            rows = db.execute("SELECT payload FROM logs WHERE room=? "
                              "ORDER BY started DESC LIMIT ?", (room_id, LIMIT))
        elif scope_norm == "private" or room_id == "":
            rows = db.execute(f"SELECT payload FROM logs WHERE {_PRIVATE_ROOM_SQL} "
                              "ORDER BY started DESC LIMIT ?", (LIMIT,))
        elif scope_norm == "chatroom":
            rows = db.execute(f"SELECT payload FROM logs WHERE {_CHATROOM_ROOM_SQL} "
                              "ORDER BY started DESC LIMIT ?", (LIMIT,))
        else:
            rows = db.execute("SELECT payload FROM logs ORDER BY started DESC LIMIT ?", (LIMIT,))
        entries = []
        for row in rows:
            item = json.loads(row[0])
            if item.get("category") not in LOG_CATEGORIES:
                item["category"] = classify_log_category(item)
            entries.append(item)
        return entries


@router.delete("/api/system-logs")
def clear_logs(room_id: str | None = None, scope: str | None = None):
    scope_norm = _normalize_scope(scope)
    with _connect() as db:
        if room_id:
            if scope_norm != "private":
                db.execute(
                    "DELETE FROM logs WHERE room=? OR json_extract(payload,'$.room_id')=?",
                    (room_id, room_id),
                )
        elif scope_norm == "private" or room_id == "":
            db.execute(
                f"DELETE FROM logs WHERE {_PRIVATE_ROOM_SQL} "
                "AND (json_extract(payload,'$.room_id') IS NULL OR json_extract(payload,'$.room_id') = '')"
            )
        elif scope_norm == "chatroom":
            db.execute(
                f"DELETE FROM logs WHERE {_CHATROOM_ROOM_SQL} "
                "OR (json_extract(payload,'$.room_id') IS NOT NULL AND json_extract(payload,'$.room_id') != '')"
            )
        else:
            db.execute("DELETE FROM logs")
    return {"ok": True}


def _merge_enriched_entry(saved: dict, details: dict, log_id: str) -> dict:
    entry = {**saved, **details, "log_id": log_id}
    if "usage" in saved:
        entry["usage"] = saved["usage"]
    if "model" in saved:
        if details.get("model") and not entry.get("model_key"):
            entry["model_key"] = details.get("model")
        entry["model"] = saved["model"]
    if saved.get("generation_params") is not None:
        entry["generation_params"] = saved["generation_params"]
    if saved.get("runtime_info") is not None:
        entry["runtime_info"] = saved["runtime_info"]
    entry["tool_executions"] = _merge_tool_records(
        saved.get("tool_executions") or [],
        details.get("tool_executions") or [],
    )
    if entry.get("category") not in LOG_CATEGORIES or (
        str(entry.get("source") or "").startswith("kitchen_chat.")
        and entry.get("category") == "other"
        and (entry.get("type") == "debug" or entry.get("actor") or entry.get("msg_id") or entry.get("turn_id"))
    ):
        entry["category"] = classify_log_category(entry, ignore_existing=True)
    _consume_entry_redaction_hints(entry)
    sanitize_entry_for_storage(entry)
    return entry


def enrich_debug(data):
    """Attach the existing chat-only recall details to the underlying call."""
    log_id = data.get("log_id") or (data.get("usage") or {}).get("system_log_id")
    if not log_id:
        return data
    details = {k: v for k, v in data.items() if k not in ("prompt_messages", "prompt_count")}
    updated_entry: dict | None = None
    with _connect() as db:
        row = db.execute("SELECT payload FROM logs WHERE id = ?", (log_id,)).fetchone()
        if row:
            saved = json.loads(row[0])
            entry = _merge_enriched_entry(saved, details, log_id)
            room = entry.get("room_id") or None
            payload_json = json.dumps(entry, ensure_ascii=False, default=str)
            db.execute("UPDATE logs SET payload = ?, room = ? WHERE id = ?", (payload_json, room, log_id))
            enqueue_outbox_task(db, log_id, payload_json, op="upsert")
            updated_entry = entry
    if updated_entry is not None:
        notify_outbox_worker(log_db_path=LOG_DB_PATH, archive_db_path=resolve_archive_db_path())
        return updated_entry

    # 热缓存中找不到时，继续尝试从 Outbox 或长期归档合并并投递更新
    archived_saved = read_base_entry_from_outbox_or_archive(
        log_id, log_db_path=LOG_DB_PATH, archive_db_path=resolve_archive_db_path()
    )
    if isinstance(archived_saved, dict):
        entry = _merge_enriched_entry(archived_saved, details, log_id)
        payload_json = json.dumps(entry, ensure_ascii=False, default=str)
        with _connect() as db:
            enqueue_outbox_task(db, log_id, payload_json, op="upsert")
        notify_outbox_worker(log_db_path=LOG_DB_PATH, archive_db_path=resolve_archive_db_path())
        return entry

    result = {**details, "log_id": log_id}
    if result.get("category") not in LOG_CATEGORIES:
        result["category"] = classify_log_category(result)
    return result


async def emit_chat_debug(queue, payload, manager, *, recall_meta=None):
    if _private_model_call.get():
        await queue.put(payload)
        return
    if recall_meta and not payload.get("has_error"):
        verdict = await finish_recall(recall_meta)
        if verdict is not None:
            payload = {**payload, "recall_verdict": verdict}
    try:
        payload = enrich_debug(payload)
    except Exception:
        log.exception("Unable to attach call diagnostics")
    await queue.put(payload)
    await manager.broadcast({"type":"debug", "data":payload})


def _prompt_messages(messages):
    result = []
    for idx, m in enumerate(messages):
        content = m.get("content", m.get("parts", ""))
        if isinstance(content, list):
            parts = []
            for part in content:
                if not isinstance(part,dict):
                    parts.append(str(part))
                elif isinstance(part.get("text"),str):
                    parts.append(part["text"])
                else:
                    kind = part.get("type") or (part.get("inline_data") or {}).get("mime_type") or "media"
                    parts.append(f"[附件：{kind}]")
            content = "\n".join(parts)
        clean_content = sanitize_log_text(content, field_hint=f"prompt_messages[{idx}].content")
        result.append({"role":m.get("role",""), "content":clean_content})
    return result


async def record_sent_messages(messages, *, payload=None, theater_only=False):
    entry = _active_call.get()
    if entry is not None and (not theater_only or entry.get("theater")):
        entry["prompt_messages"] = _prompt_messages(messages)
        entry["prompt_count"] = len(messages)
        entry["prompt_source"] = "dispatch"
        if entry.get("theater"):
            from theater_logs import strip_media

            entry["dispatched_request"] = strip_media(payload if payload is not None else {"messages": messages})
        await _publish(entry)


async def record_cli_prompt(prompt, *, instructions_file=None, developer="", images=()):
    if _active_call.get() is None:
        return
    messages = []
    if instructions_file:
        try:
            instructions = instructions_file.read_text(encoding="utf-8")
        except (OSError,UnicodeError):
            instructions = f"[无法读取指令文件：{instructions_file.name}]"
        messages.append({"role":"system","content":instructions})
    if developer:
        messages.append({"role":"developer","content":developer})
    messages.append({"role":"user","content":prompt})
    if images:
        messages.append({"role":"附件","content":"\n".join(map(str,images))})
    await record_sent_messages(messages)


async def _broadcast(entry):
    from ws import manager
    await manager.broadcast({"type": "system_log", "data": entry})


async def _publish(entry):
    # Diagnostics must never prevent the original AI call or mask its error.
    snapshot = copy.deepcopy(entry) if isinstance(entry, dict) else entry
    if isinstance(snapshot, dict) and snapshot.get("theater"):
        # 不向所有 WebSocket 客户端广播剧场全文，也不写入主聊天日志档案。
        from theater_logs import save, strip_media

        def store():
            snapshot["prompt_messages"] = strip_media(snapshot.get("prompt_messages", []))
            _consume_entry_redaction_hints(snapshot)
            sanitize_entry_for_storage(snapshot)
            save(snapshot)

        try:
            await asyncio.to_thread(store)
        except Exception:
            log.exception("无法保存小剧场系统日志")
        return
    try:
        try:
            await asyncio.shield(asyncio.to_thread(save_log, snapshot))
        except asyncio.CancelledError:
            save_log(snapshot)
            raise
        finally:
            if isinstance(entry, dict) and isinstance(snapshot, dict) and snapshot.get("redacted"):
                entry["redacted"] = True
                entry["redaction_info"] = snapshot.get("redaction_info")
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Unable to save AI system log")
    try:
        await _broadcast(snapshot)
    except Exception:
        log.exception("Unable to broadcast AI system log")


def _collect_caller_frames(limit: int = 12) -> list[str]:
    frames: list[str] = []
    frame = inspect.currentframe()
    try:
        while frame:
            module = frame.f_globals.get("__name__", "")
            if module not in (__name__, "ai_providers") and (
                frame.f_code.co_filename.replace("\\", "/").startswith(str(BASE_DIR).replace("\\", "/"))
                or module.startswith("routes.")
                or module in ("camera", "schedule", "memory", "chatroom", "autonomy", "post_sentinel")
            ):
                frames.append(f"{module}.{frame.f_code.co_name}")
                if len(frames) >= limit:
                    break
            frame = frame.f_back
    finally:
        del frame
    return frames


def _resolve_entry_category(
    entry: dict,
    *,
    stack_sources: list[str] | tuple[str, ...] | None = None,
    meta: dict | None = None,
) -> str:
    if isinstance(meta, dict):
        meta_cat = str(meta.get("_log_category") or "").strip().lower()
        if meta_cat in LOG_CATEGORIES:
            return meta_cat
    ctx_cat = _active_category.get()
    if ctx_cat is not _UNSET and ctx_cat in LOG_CATEGORIES:
        return ctx_cat
    return classify_log_category(entry, stack_sources=stack_sources, ignore_existing=True)


def _new_entry_with_frames(arguments, provider):
    cfg = arguments.get("cfg") or arguments.get("scfg") or arguments.get("model_cfg") or {}
    model = arguments.get("model") or cfg.get("model") or provider
    messages = arguments.get("messages")
    if messages is None:
        messages = [{"role": "user", "content": arguments.get("prompt") or arguments.get("text") or ""}]
    frames = _collect_caller_frames()
    source = frames[0] if frames else provider
    entry = {
        "log_id": uuid.uuid4().hex, "started_at": time.time(),
        "model": model, "model_key": None, "provider": provider, "source": source,
        "status": "running", "has_error": False,
        "prompt_messages": _prompt_messages(messages),
        "prompt_count": len(messages), "usage": None,
        "tool_executions": [], "generation_params": None, "runtime_info": None,
    }
    entry["category"] = _resolve_entry_category(entry, stack_sources=frames)
    return entry, frames


def _new_entry(arguments, provider):
    entry, _ = _new_entry_with_frames(arguments, provider)
    return entry


def logged_ai_call(provider, *, model=None):
    """Instrument provider boundaries, including callers that omit usage meta."""
    def decorate(func):
        signature = inspect.signature(func)

        def prepare(args, kwargs):
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            entry, stack_sources = _new_entry_with_frames(bound.arguments, provider)
            theater = _active_theater.get()
            if theater:
                entry["theater"] = dict(theater)
            if model is not None:
                entry["model"] = model() if callable(model) else model
            meta = bound.arguments.get("meta")
            room_ctx = _active_room_id.get()
            if room_ctx is not _UNSET:
                if room_ctx:
                    entry["room_id"] = room_ctx
            else:
                from generation_control import current_generation
                generation = current_generation()
                if generation and generation.surface == "chatroom" and generation.target:
                    entry["room_id"] = generation.target
            if "meta" in signature.parameters:
                if meta is None:
                    meta = {}
                    bound.arguments["meta"] = meta
                meta["system_log_id"] = entry["log_id"]
                begin_recall_dispatch(meta)
                if meta.get("_model_key"):
                    entry["model_key"] = str(meta["_model_key"])
                for link_key, meta_key in (
                    ("turn_id", "_turn_id"),
                    ("parent_log_id", "_parent_log_id"),
                    ("round_index", "_round_index"),
                    ("msg_id", "_msg_id"),
                    ("conv_id", "_conv_id"),
                ):
                    if meta.get(meta_key) is not None:
                        entry[link_key] = meta[meta_key]
                if meta.get("_room_log"):
                    meta["_call_number"] = meta.get("_call_number",0) + 1
                    entry.update(meta["_room_log"], call_number=meta["_call_number"])
            if not entry.get("room_id") and not entry.get("conv_id"):
                from generation_control import current_generation
                generation = current_generation()
                if generation and generation.surface in ("private", "chat") and generation.target:
                    entry["conv_id"] = str(generation.target)
            entry["category"] = _resolve_entry_category(entry, stack_sources=stack_sources, meta=meta)
            return bound, entry, meta

        async def finish(entry, meta, status, error="", *, output_text=None, output_result=None):
            if error:
                clean_err, err_truncated, _ = truncate_log_value(
                    error, max_chars=MAX_ERROR_CHARS, field_hint="error_text"
                )
            else:
                clean_err, err_truncated = None, False
            entry.update(status=status, has_error=status in ("error", "cancelled"),
                         error_text=clean_err, finished_at=time.time())
            if err_truncated:
                entry["error_truncated"] = True
            entry["duration_seconds"] = round(entry["finished_at"] - entry["started_at"], 3)
            if meta is not None:
                entry["usage"] = {k: v for k, v in meta.items() if not k.startswith("_") and k not in ("system_log_id", "reasoning_content")} or None
                for link_key, meta_key in (("turn_id", "_turn_id"), ("msg_id", "_msg_id"), ("conv_id", "_conv_id")):
                    if not entry.get(link_key) and meta.get(meta_key) is not None:
                        entry[link_key] = meta[meta_key]
                if meta.get("reasoning_content"):
                    entry["reasoning_content"] = sanitize_log_text(
                        meta["reasoning_content"], field_hint="reasoning_content"
                    )
            if output_text is not None:
                entry["output_text"] = sanitize_log_text(output_text, field_hint="output_text")
            elif output_result is not None:
                if isinstance(output_result, str):
                    entry["output_text"] = sanitize_log_text(output_result, field_hint="output_text")
                elif isinstance(output_result, dict):
                    cleaned_out = sanitize_log_value(output_result, field_hint="output_data")
                    entry["output_data"] = cleaned_out
                    if isinstance(cleaned_out.get("content"), str):
                        entry["output_text"] = cleaned_out["content"]
                else:
                    entry["output_text"] = sanitize_log_text(output_result, field_hint="output_text")
            if entry.get("runtime_info") is None:
                env_extra = (meta.get("_model_cfg_meta") if isinstance(meta, dict) else None) or None
                entry["runtime_info"] = build_runtime_info(
                    provider=str(entry.get("provider") or provider),
                    model_key=entry.get("model_key"),
                    model_id=str(entry.get("model") or provider),
                    api_interface="unavailable",
                    environment=env_extra,
                )
            elif isinstance(meta, dict) and isinstance(meta.get("_model_cfg_meta"), dict):
                entry["runtime_info"]["environment"] = {
                    **sanitize_log_value(meta["_model_cfg_meta"], field_hint="runtime_info.environment"),
                    **(entry["runtime_info"].get("environment") or {}),
                }
            _consume_entry_redaction_hints(entry)
            sanitize_entry_for_storage(entry)
            try:
                await _publish(entry)
            except asyncio.CancelledError:
                # Saving happens before broadcasting, even during cancellation.
                pass

        if inspect.isasyncgenfunction(func):
            @wraps(func)
            async def stream(*args, **kwargs):
                if _private_model_call.get():
                    generator = func(*args, **kwargs)
                    try:
                        async for chunk in generator:
                            yield chunk
                    finally:
                        await generator.aclose()
                    return
                bound, entry, meta = prepare(args, kwargs)
                status, error = "success", ""
                output_parts: list[str] = []
                generator = func(*bound.args, **bound.kwargs)
                try:
                    await _publish(entry)
                    while True:
                        token = _active_call.set(entry)
                        try:
                            chunk = await anext(generator)
                        except StopAsyncIteration:
                            break
                        finally:
                            _active_call.reset(token)
                        if isinstance(chunk, str):
                            if re.match(r"^\[[^\]\n]*(?:错误|error)[^\]\n]*\]", chunk, re.I):
                                status, error = "error", chunk
                            if not chunk.startswith("\x00CLI_STATUS:"):
                                output_parts.append(chunk)
                        yield chunk
                except (asyncio.CancelledError, GeneratorExit):
                    # 上层读到明确的线路错误后会关闭流，不要把已记录的根因改成中断。
                    if status != "error":
                        status, error = "cancelled", "调用已中断"
                    raise
                except Exception as exc:
                    status, error = "error", describe_stream_error(exc)
                    raise
                finally:
                    try:
                        await generator.aclose()
                    finally:
                        captured_output = "".join(output_parts) if output_parts else None
                        await finish(entry, meta, status, error, output_text=captured_output)
            return stream

        @wraps(func)
        async def call(*args, **kwargs):
            if _private_model_call.get():
                return await func(*args, **kwargs)
            bound, entry, meta = prepare(args, kwargs)
            # The Codex sentinel logs at its own boundary, also used directly.
            if (bound.arguments.get("scfg") or {}).get("provider") == "codex":
                return await func(*bound.args, **bound.kwargs)
            status, error = "success", ""
            result = None
            token = _active_call.set(entry)
            try:
                await _publish(entry)
                result = await func(*bound.args, **bound.kwargs)
                if result is None:
                    status, error = "error", "模型未返回结果"
                return result
            except asyncio.CancelledError:
                status, error = "cancelled", "调用已中断"
                raise
            except Exception as exc:
                status, error = "error", describe_stream_error(exc)
                raise
            finally:
                _active_call.reset(token)
                await finish(entry, meta, status, error, output_result=result)
        return call
    return decorate


register_archive_routes(router)
