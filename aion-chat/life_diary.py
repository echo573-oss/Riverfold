"""从聊天中收集生活片段，按事情发生的日期写入一日一夜日记本。

与后置哨兵的关系：共用同一批本人消息，但两者目标相反——后置哨兵维护"还要跟进的事"，
这里维护"已经发生的生活片段"。两者互不覆盖，各自的 prompt 互不混用。
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import aiosqlite

from automatic_task_status import record as record_task_status
from config import SETTINGS, get_sentinel_config, load_worldbook
from database import get_db
from life_diary_format import (ALLOWED_FIELDS, WRITABLE_BLOCKS, DATE_RE, merge_document,
                               new_document, weekday_label)
import daybook
from life_diary_prompts import extraction_prompt

log = logging.getLogger(__name__)

DEFAULT_ROOT = Path(r'D:\obvault\DiaryInbox')
QUIET_MINUTES_DEFAULT = 30
DAILY_HOUR_DEFAULT = 21
DAILY_MINUTE_DEFAULT = 0
BATCH_LIMIT = 300
MAX_ATTEMPTS = 6
MAX_DAYS = 7
MAX_BLOCK_CHARS = 200

_SCOPE_TABLES = {
    'private': ('messages', 'conv_id', 'role'),
    'chatroom': ('chatroom_messages', 'room_id', 'sender'),
}

_worker: asyncio.Task | None = None
_wake: asyncio.Event | None = None
_processing = asyncio.Lock()
_write_lock = asyncio.Lock()


def enabled() -> bool:
    from capabilities import is_capability_enabled
    return is_capability_enabled('life_diary')


def diary_root() -> Path:
    override = os.environ.get('AIONSHOME_LIFE_DIARY_ROOT', '').strip()
    configured = str(SETTINGS.get('life_diary_root') or '').strip()
    return Path(override or configured) if (override or configured) else DEFAULT_ROOT


def quiet_seconds() -> int:
    try:
        minutes = int(SETTINGS.get('life_diary_quiet_minutes', QUIET_MINUTES_DEFAULT))
    except (TypeError, ValueError):
        minutes = QUIET_MINUTES_DEFAULT
    return max(0, minutes) * 60


def _daily_moment() -> tuple[int, int]:
    try:
        hour = int(SETTINGS.get('life_diary_daily_hour', DAILY_HOUR_DEFAULT))
    except (TypeError, ValueError):
        hour = DAILY_HOUR_DEFAULT
    try:
        minute = int(SETTINGS.get('life_diary_daily_minute', DAILY_MINUTE_DEFAULT))
    except (TypeError, ValueError):
        minute = DAILY_MINUTE_DEFAULT
    return max(0, min(23, hour)), max(0, min(59, minute))


def _user_name() -> str:
    return (load_worldbook().get('user_name') or '').strip() or '你'


def _valid_ts(ts) -> float | None:
    """把时间戳规整成合法浮点数；0 / 负数 / 非数 / 无穷一律视为无效。"""
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def _local_iso(ts, timespec: str = 'minutes') -> str | None:
    """时间戳转本地时间字符串；无效时间戳返回 None。

    Windows 上 datetime.fromtimestamp(0) 会直接抛 OSError [Errno 22]，
    而导入的历史消息里确实存在 created_at=0 的行，不能让它把整批带崩。
    """
    value = _valid_ts(ts)
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value).astimezone().isoformat(timespec=timespec)
    except (OSError, OverflowError, ValueError):
        return None


def file_for(date: str) -> Path:
    if not DATE_RE.fullmatch(date) or datetime.fromisoformat(date).date().isoformat() != date:
        raise ValueError('日期不正确')
    year, month, _ = date.split('-')
    root = diary_root()
    path = root / f'{year}-{month}' / f'{date}.md'
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError('日记路径不正确')
    return path


# ── 数据表 ──────────────────────────────────────────────────

async def ensure_schema():
    async with get_db() as db:
        await db.execute('CREATE TABLE IF NOT EXISTS life_diary_jobs ('
                         'source_id TEXT PRIMARY KEY, scope TEXT NOT NULL, parent_id TEXT NOT NULL, '
                         'message_id TEXT NOT NULL, source_ts REAL NOT NULL, content TEXT NOT NULL, '
                         "status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, "
                         "next_attempt_at REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', "
                         "model_output TEXT NOT NULL DEFAULT '')")
        await db.execute('CREATE INDEX IF NOT EXISTS idx_life_diary_pending '
                         'ON life_diary_jobs(status, source_ts)')
        await db.execute('CREATE TABLE IF NOT EXISTS life_diary_fragments ('
                         'id INTEGER PRIMARY KEY, diary_date TEXT NOT NULL, file_path TEXT NOT NULL, '
                         'field_key TEXT NOT NULL, value TEXT NOT NULL, source_ids TEXT NOT NULL DEFAULT "[]", '
                         'source_ts REAL NOT NULL DEFAULT 0, date_inferred INTEGER NOT NULL DEFAULT 0, '
                         "status TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL, updated_at REAL NOT NULL)")
        await db.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_life_diary_fragment_key '
                         'ON life_diary_fragments(diary_date, field_key, value)')
        await db.execute('CREATE TABLE IF NOT EXISTS life_diary_state ('
                         'key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        from memory_store import ensure_steward_life_schema
        await ensure_steward_life_schema(db)
        await db.commit()


async def _set_state(key: str, value: str):
    async with get_db() as db:
        await db.execute('INSERT OR REPLACE INTO life_diary_state (key,value) VALUES (?,?)', (key, value))
        await db.commit()


async def _get_state(key: str) -> str:
    async with get_db() as db:
        row = await (await db.execute('SELECT value FROM life_diary_state WHERE key=?', (key,))).fetchone()
        return (row[0] if row else '') or ''


# ── 入队 ────────────────────────────────────────────────────

async def enqueue_event(event: dict, *, wake=True) -> bool:
    """只收本人消息；AI 台词与环境语音不进日记。"""
    if not enabled() or event.get('type') not in ('msg_created', 'chatroom_msg_created'):
        return False
    value = event.get('data') or {}
    private = event['type'] == 'msg_created'
    role = value.get('role' if private else 'sender')
    if role != 'user' or value.get('duplicate'):
        return False
    if any(isinstance(item, dict) and item.get('type') == 'ambient_voice'
           for item in value.get('attachments', [])):
        return False
    msg_id = value.get('id')
    parent = value.get('conv_id' if private else 'room_id')
    text = value.get('content')
    ts = value.get('created_at')
    if not msg_id or not parent or not isinstance(text, str) or not text.strip():
        return False
    if not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return False
    scope = 'private' if private else 'chatroom'
    async with get_db() as db:
        if not private:
            import resident_scenes as scenes
            # 日记会被岚与 Lumi 读到（写信时）：房里有原两人之外的居民（扩员群聊、新居民单聊）时
            # 不记，按写下时的受众，不把那里的话带给不在场的居民。
            if await scenes.expanded(db, parent):
                return False
        await db.execute('INSERT OR IGNORE INTO life_diary_jobs '
                         '(source_id,scope,parent_id,message_id,source_ts,content) VALUES (?,?,?,?,?,?)',
                         (f'{scope}:{msg_id}', scope, parent, msg_id, ts, text))
        await db.commit()
    if wake and _wake:
        _wake.set()
    return True


def wake():
    if _wake:
        _wake.set()


# ── 跑批 ────────────────────────────────────────────────────

async def _pending_jobs(*, retries_only=False) -> list[dict]:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(
            "SELECT * FROM life_diary_jobs WHERE scope IN ('private','chatroom') "
            "AND status IN ('pending','failed') AND attempts<? AND next_attempt_at<=? "
            "AND (?=0 OR attempts>0 OR status='failed' OR model_output!='') "
            "ORDER BY status='failed',attempts>0,source_ts,source_id LIMIT ?",
            (MAX_ATTEMPTS, time.time(), int(retries_only), BATCH_LIMIT))).fetchall()
    if not rows:
        return []
    # 新任务、短重试、跨天补跑分批。最后一次机会单独处理，避免半途写入后拆散重放计划。
    first = rows[0]
    if first['model_output']:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT * FROM life_diary_jobs WHERE scope IN ('private','chatroom') "
                "AND status IN ('pending','failed') AND attempts<? AND next_attempt_at<=? "
                "AND model_output=? ORDER BY source_ts,source_id",
                (MAX_ATTEMPTS, time.time(), first['model_output']))).fetchall()
        return [dict(r) for r in rows]

    def lane(row):
        if row['status'] == 'failed':
            return ('failed', row['attempts'] == MAX_ATTEMPTS - 1)
        return ('pending', row['attempts'])

    return [dict(r) for r in rows if not r['model_output'] and lane(r) == lane(first)]


async def _daily_due(now: float) -> bool:
    hour, minute = _daily_moment()
    local = datetime.fromtimestamp(now)
    if (local.hour, local.minute) < (hour, minute):
        return False
    return await _get_state('last_daily_run') != local.date().isoformat()


async def maybe_run_batch(*, force: bool = False) -> bool:
    if not enabled():
        return False
    async with _processing:
        now = time.time()
        return await _run_batch(retries_only=not force and not await _daily_due(now))


async def run_batch() -> bool:
    async with _processing:
        return await _run_batch()


async def _load_messages(jobs: list[dict]) -> tuple[list[dict], dict, list[dict], dict]:
    """读出仍然存在的本人消息，附带上下文、来源标签与来源时间。"""
    grouped_ids: dict[str, list[str]] = {}
    for job in jobs:
        scope = job.get('scope')
        if scope in _SCOPE_TABLES:
            grouped_ids.setdefault(scope, []).append(job['message_id'])

    found: dict[tuple[str, str], dict] = {}
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        for scope, ids in grouped_ids.items():
            table, parent, role = _SCOPE_TABLES[scope]
            for start in range(0, len(ids), 100):
                chunk = ids[start:start + 100]
                marks = ','.join('?' * len(chunk))
                rows = await (await db.execute(
                    f'SELECT id,{parent} AS parent,{role} AS role,content,created_at FROM {table} '
                    f'WHERE id IN ({marks})', chunk)).fetchall()
                for row in rows:
                    found[(scope, row['id'])] = dict(row)
    messages: list[dict] = []
    sources: dict[str, str] = {}
    source_times: dict[str, float] = {}
    alive: list[dict] = []
    for index, job in enumerate(jobs, 1):
        row = found.get((job.get('scope'), job['message_id']))
        if (not row or row['content'] != job['content'] or row['role'] != 'user'
                or row['parent'] != job['parent_id']):
            continue
        # 消息行可能缺时间戳（导入数据 created_at=0），此时退回任务记录的时间
        ts = _valid_ts(row['created_at']) or _valid_ts(job['source_ts'])
        if ts is None:
            continue
        label = f'U{index}'
        sources[label] = job['source_id']
        source_times[label] = ts
        messages.append({'speaker': 'user', 'source': label,
                         'time': _local_iso(ts, timespec='seconds') or '时间未知',
                         'text': row['content']})
        alive.append(job)
    context: list[dict] = []
    if alive:
        earliest_by_parent: dict[tuple[str, str], float] = {}
        for job in alive:
            key = (job['scope'], job['parent_id'])
            if key not in earliest_by_parent or job['source_ts'] < earliest_by_parent[key]:
                earliest_by_parent[key] = job['source_ts']
        ctx_rows: list[dict] = []
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            for (scope, parent_id), first_ts in earliest_by_parent.items():
                spec = _SCOPE_TABLES.get(scope)
                if not spec:
                    continue
                table, parent, role = spec
                rows = await (await db.execute(
                    f'SELECT id,{role} AS role,content,created_at FROM {table} '
                    f'WHERE {parent}=? AND created_at<? AND {role}=? ORDER BY created_at DESC LIMIT 12',
                    (parent_id, first_ts, 'user'))).fetchall()
                ctx_rows.extend(dict(row) for row in rows)
        ctx_rows.sort(key=lambda row: row['created_at'] or 0)
        for row in ctx_rows[-12:]:
            # 老消息可能没有时间戳：保留文本当上下文，时间标为未知，不能因此崩掉整批
            context.append({'time': _local_iso(row['created_at']) or '时间未知',
                            'text': row['content'][:200]})
    return messages, sources, context, source_times


def _existing_diary(dates: list[str]) -> dict:
    """给模型看已写入的内容，避免重复。"""
    existing: dict[str, str] = {}
    for date in dates[:MAX_DAYS]:
        path = file_for(date)
        if not path.exists():
            continue
        try:
            existing[date] = path.read_text(encoding='utf-8')[:2000]
        except OSError:
            continue
    return existing


from contextlib import contextmanager
from contextvars import ContextVar

_SENTINEL_CFG_OVERRIDE: ContextVar[dict | None] = ContextVar("life_diary_sentinel_cfg_override", default=None)


@contextmanager
def using_sentinel_config(cfg: dict | None):
    token = _SENTINEL_CFG_OVERRIDE.set(cfg)
    try:
        yield
    finally:
        _SENTINEL_CFG_OVERRIDE.reset(token)


async def _call_model(prompt: str) -> dict:
    from memory import _call_sentinel_text
    from model_json import extract_json_object
    cfg = _SENTINEL_CFG_OVERRIDE.get() or get_sentinel_config()
    if not cfg.get('ready'):
        raise RuntimeError('哨兵模型未配置')
    if cfg.get('provider') == 'codex':
        from ai_providers import call_codex_sentinel
        raw = await call_codex_sentinel(prompt, model=cfg['model'], timeout=120, use_chat_slot=False)
    else:
        raw = await _call_sentinel_text(cfg, prompt, timeout=120)
    parsed = extract_json_object(raw or '')
    if not isinstance(parsed, dict):
        raise ValueError('模型返回无法解析的 JSON 对象')
    return parsed


def _coerce_field(spec: str, value):
    if spec == 'int':
        if isinstance(value, bool):
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if 1 <= number <= 10 else None
    if spec == 'list':
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return None
        items = [str(item).strip() for item in value if str(item).strip()]
        return items[:8] or None
    text = str(value).strip()
    return text[:120] or None


def _normalize_day_content(raw_fields, raw_blocks, *, check_block_limit: bool) -> tuple[dict, list[dict]]:
    fields: dict = {}
    if isinstance(raw_fields, dict):
        for key, value in raw_fields.items():
            spec = ALLOWED_FIELDS.get(key)
            if not spec:
                continue
            coerced = _coerce_field(spec, value)
            if coerced is not None and spec == 'list':
                coerced = daybook.normalize_items(key, coerced)[:8] or None
            if key == 'exercise_type' and coerced:
                coerced = list(dict.fromkeys(v if v in daybook.SPORTS else '其他' for v in coerced))
            if coerced is not None:
                fields[key] = coerced
    blocks: list[dict] = []
    if isinstance(raw_blocks, list):
        for block in raw_blocks:
            if not isinstance(block, dict):
                continue
            kind = str(block.get('kind') or '').strip()
            raw_text = str(block.get('text') or '').strip()
            if kind not in WRITABLE_BLOCKS or not raw_text:
                continue
            if check_block_limit and len(raw_text) > MAX_BLOCK_CHARS:
                continue
            for text in daybook.normalize_items(kind, [raw_text]):
                blocks.append({'kind': kind, 'text': text})
    return fields, blocks


def _normalize_days(parsed: dict, sources: dict) -> list[dict]:
    days: list[dict] = []
    raw_days = parsed.get('days')
    if not isinstance(raw_days, list):
        return days
    today = datetime.now().date()
    for item in raw_days[:MAX_DAYS]:
        if not isinstance(item, dict):
            continue
        date = str(item.get('date') or '').strip()
        if not DATE_RE.match(date):
            continue
        try:
            day = datetime.strptime(date, '%Y-%m-%d').date()
        except ValueError:
            continue
        if day > today or day < today - timedelta(days=730):
            continue
        fields, blocks = _normalize_day_content(item.get('fields'), item.get('blocks'), check_block_limit=True)
        refs = [ref for ref in (item.get('sources') or []) if isinstance(ref, str) and ref in sources]
        if not refs or (not fields and not blocks):
            continue
        days.append({'date': date, 'fields': fields, 'blocks': blocks,
                     'sources': list(dict.fromkeys(refs)),
                     'date_inferred': bool(item.get('date_inferred'))})
    return days


class SourceChanged(Exception):
    """来源标记缺失或原文已被手动修改。"""


async def _write_diary(day: dict, sources: dict, source_times: dict, *, path: Path | None = None, replace_lines: tuple[str, ...] = (), source_marker: str = "") -> tuple[Path, list[dict]]:
    path = path or file_for(day['date'])
    async with _write_lock:
        existing = path.read_text(encoding='utf-8') if path.exists() else ''
        if 'changes' in day:
            if daybook.revision(existing) != day['revision']:
                raise SourceChanged()
            content = daybook.update(existing, day['date'], day['changes'])
        elif replace_lines:
            lines = existing.splitlines(keepends=True)
            # 新旧格式只能命中同一条来源，手改或重复标记都不自动覆盖。
            if not source_marker or existing.count(source_marker) != 1:
                raise SourceChanged()
            old = [i for i, line in enumerate(lines) if line.rstrip("\r\n") in replace_lines]
            new = "> " + day["blocks"][0]["text"] if day["blocks"] else ""
            if not old and new and new in existing.splitlines():
                return path, []
            if len(old) != 1:
                raise SourceChanged()
            idx = old[0]
            eol = "\r\n" if lines[idx].endswith("\r\n") else "\n"
            if new:
                lines[idx] = new + eol
            else:
                lines[idx] = ""
                if idx > 0 and lines[idx - 1].rstrip("\r\n") == ">":
                    lines[idx - 1] = ""
            content = "".join(lines)
        elif source_marker and existing and source_marker in existing:
            new = "> " + day["blocks"][0]["text"] if day["blocks"] else ""
            if new and new in existing.splitlines():
                return path, []
            raise SourceChanged()
        elif not source_marker:
            content = daybook.append(existing, day['date'], day['fields'], day['blocks'])
        elif existing:
            content = merge_document(existing, date=day['date'], fields=day['fields'], blocks=day['blocks'])
        else:
            content = new_document(day['date'], day['fields'], day['blocks'])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f'{path.name}.tmp-{os.getpid()}')
        try:
            tmp.write_text(content, encoding='utf-8')
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    rows: list[dict] = []
    source_ids = json.dumps([sources[ref] for ref in day['sources']], ensure_ascii=False)
    source_ts = max((source_times.get(ref, 0) for ref in day['sources']), default=0)
    for key, value in day['fields'].items():
        rows.append({'field_key': key, 'value': json.dumps(value, ensure_ascii=False)})
    for block in day['blocks']:
        rows.append({'field_key': f'block:{block["kind"]}', 'value': block['text']})
    return path, [{**row, 'source_ids': source_ids, 'source_ts': source_ts} for row in rows]


async def _record_fragments(date: str, path: Path, rows: list[dict], date_inferred: bool,
                            *, plan: str = '', remaining: str = ''):
    now = time.time()
    async with get_db() as db:
        await db.execute('BEGIN IMMEDIATE')
        for row in rows:
            await db.execute(
                'INSERT OR IGNORE INTO life_diary_fragments '
                '(diary_date,file_path,field_key,value,source_ids,source_ts,date_inferred,status,created_at,updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',
                (date, str(path), row['field_key'], row['value'], row['source_ids'],
                 row['source_ts'], 1 if date_inferred else 0, 'active', now, now))
        if plan:
            # 片段索引与剩余计划一起提交，后续日期失败时不再碰已处理的日页。
            await db.execute("UPDATE life_diary_jobs SET model_output=? WHERE scope IN ('private','chatroom') "
                             "AND model_output=? AND status IN ('pending','failed')", (remaining, plan))
        await db.commit()


async def _run_batch(*, retries_only=False) -> bool:
    jobs = await _pending_jobs(retries_only=retries_only)
    if not jobs:
        return False
    error = ''
    limited = False
    try:
        messages, sources, context, source_times = await _load_messages(jobs)
        # 无重放计划的历史失败记录，按已登记来源排除已写过的消息。
        covered = set()
        if jobs[0]['attempts'] and not jobs[0]['model_output']:
            async with get_db() as db:
                rows = await (await db.execute(
                    "SELECT DISTINCT j.value FROM life_diary_fragments f, json_each(f.source_ids) j "
                    "WHERE j.value IN (SELECT value FROM json_each(?))",
                    (json.dumps(list(sources.values())),))).fetchall()
                covered = {r[0] for r in rows}
        valid = set(sources.values()) - covered
        skip = [j for j in jobs if j['source_id'] not in valid]
        if skip:
            async with get_db() as db:
                await db.executemany(
                    "UPDATE life_diary_jobs SET status=?,error='',next_attempt_at=0,model_output='' WHERE source_id=?",
                    [('done' if j['source_id'] in covered else 'skipped', j['source_id']) for j in skip])
                await db.commit()
            jobs = [j for j in jobs if j['source_id'] in valid]
            if not jobs:
                await record_task_status('life_diary', 'skipped', '本批没有可读取的待整理消息。')
                await _notify_changed()
                return False
            messages, sources, context, source_times = await _load_messages(jobs)
        dates = sorted({datetime.fromtimestamp(ts).date().isoformat() for ts in source_times.values()})
        cached = jobs[0]['model_output']
        if cached:
            plan = cached
            saved = json.loads(cached)
            # 删除消息后 U 编号可能重排；只能按真实来源恢复，不能把旧编号交给另一条消息。
            by_id = {sid: source_times[label] for label, sid in sources.items()}
            sources = {k: sid for k, sid in saved['sources'].items() if sid in by_id}
            source_times = {k: by_id[sid] for k, sid in sources.items()}
            days = [d for d in saved['days'] if all(k in sources for k in d['sources'])]
            if len(days) != len(saved['days']):
                # 无法拆分包含已删除来源的混合片段。只对仍有效且未写过的来源重新提炼。
                async with get_db() as db:
                    await db.executemany("UPDATE life_diary_jobs SET model_output='' WHERE source_id=?",
                                         [(j['source_id'],) for j in jobs])
                    await db.commit()
                return False
            replayed = []
            for d in days:
                fields, blocks = _normalize_day_content(d.get('fields'), d.get('blocks'), check_block_limit=False)
                if fields or blocks:
                    replayed.append({**d, 'fields': fields, 'blocks': blocks})
            days = replayed
        else:
            prompt = extraction_prompt(_user_name(), messages, context, _existing_diary(dates))
            try:
                parsed = await _call_model(prompt)
            except Exception as exc:
                from post_sentinel import _rate_limit_hint
                limited = _rate_limit_hint(exc) is not None
                raise
            if not isinstance(parsed, dict) or not isinstance(parsed.get('days'), list) or len(parsed['days']) > MAX_DAYS:
                raise ValueError('整理结果不完整，未推进进度')
            days = _normalize_days(parsed, sources)
            if len(days) != len(parsed['days']):
                raise ValueError('整理结果的日期、来源或字段无效')
            if (await _load_messages(jobs))[1] != sources:
                raise SourceChanged('整理中原消息已变化')
            if days:
                # 先持久化提炼结果再动文件。跨日写到一半中断也不会重新提炼出另一种措辞。
                plan = json.dumps(dict(sources=sources, days=days), ensure_ascii=False)
                async with get_db() as db:
                    await db.executemany("UPDATE life_diary_jobs SET model_output=? WHERE source_id=?",
                                         [(plan, j['source_id']) for j in jobs])
                    await db.commit()
        if not enabled():
            return False
        for index, day in enumerate(days):
            path, rows = await _write_diary(day, sources, source_times)
            remaining = json.dumps(dict(sources=sources, days=days[index + 1:]), ensure_ascii=False)
            await _record_fragments(day['date'], path, rows, day['date_inferred'], plan=plan, remaining=remaining)
            plan = remaining
        if not days:
            log.info('Life diary: no recordable fragment in this batch')
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        error = f'{type(exc).__name__}：{exc}'[:500]
        log.warning('Life diary batch failed: %s', error)
    now = time.time()
    local = datetime.fromtimestamp(now)
    hour, minute = _daily_moment()
    tomorrow = (local + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    async with get_db() as db:
        await db.execute('BEGIN IMMEDIATE')
        for job in jobs:
            attempts = job['attempts'] + 1
            status, next_try = 'done', 0
            if error:
                if not limited and job['status'] == 'pending' and attempts < 3:
                    status, next_try = 'pending', now + 30
                else:
                    status = 'failed'
                    next_try = tomorrow.timestamp() if attempts < MAX_ATTEMPTS else 0
            await db.execute(
                "UPDATE life_diary_jobs SET status=?,error=?,attempts=?,next_attempt_at=?, "
                "model_output=CASE WHEN ?='done' THEN '' ELSE model_output END WHERE source_id=?",
                (status, error, attempts, next_try, status, job['source_id']))
        await db.commit()
    await _set_state('last_run_at', str(now))
    await _set_state('last_error', error)
    if error:
        await record_task_status('life_diary', 'failed', '本批生活日记未能完成。',
                                 retry='到时自动重试。' if next_try else '已达到重试上限，需人工核对。',
                                 retry_at=next_try or None)
    else:
        if jobs[0]['status'] == 'pending' and await _daily_due(now):
            await _set_state('last_daily_run', local.date().isoformat())
        if days:
            await record_task_status('life_diary', 'success', '本批生活日记已整理。')
        else:
            await record_task_status('life_diary', 'skipped', '本批没有需要写进日记的片段。')
    await _notify_changed()
    return True


async def _notify_changed():
    try:
        from ws import manager
        await manager.broadcast({'type': 'life_diary_changed'})
    except Exception:
        pass


# ── 查询 ────────────────────────────────────────────────────

async def snapshot(date: str = '') -> dict:
    await ensure_schema()
    now = time.time()
    if not date:
        date = datetime.fromtimestamp(now).date().isoformat()
    path = file_for(date)
    content = ''
    exists = path.exists()
    if exists:
        try:
            content = path.read_text(encoding='utf-8')
        except OSError:
            content = ''
    async with get_db() as db:
        pending = (await (await db.execute(
            "SELECT count(*) FROM life_diary_jobs WHERE status='pending' AND scope IN ('private','chatroom')")).fetchone())[0]
        failed = (await (await db.execute(
            "SELECT count(*) FROM life_diary_jobs WHERE status='failed' AND scope IN ('private','chatroom')")).fetchone())[0]
        rows = await (await db.execute(
            'SELECT diary_date,field_key,value,source_ids,date_inferred,created_at '
            'FROM life_diary_fragments WHERE diary_date=? ORDER BY id', (date,))).fetchall()
    fragments = [{'field_key': row[1], 'value': row[2],
                  'sources': json.loads(row[3]) if row[3] else [],
                  'date_inferred': bool(row[4]), 'created_at': row[5]} for row in rows]
    hour, minute = _daily_moment()
    last_run = await _get_state('last_run_at')
    return {
        'enabled': enabled(),
        'date': date,
        'weekday': weekday_label(date),
        'path': str(path),
        'exists': exists,
        'content': content,
        'fragments': fragments,
        'pending': pending,
        'failed': failed,
        'last_run_at': float(last_run) if last_run else 0,
        'last_error': await _get_state('last_error'),
        'quiet_minutes': quiet_seconds() // 60,
        'daily_time': f'{hour:02d}:{minute:02d}',
        'model': get_sentinel_config().get('model', ''),
        'root': str(diary_root()),
    }


# ── 后台循环 ────────────────────────────────────────────────

_life_batch = None


async def _loop():
    global _life_batch
    import steward
    import steward_life_memory
    startup = True
    try:
        while True:
            try:
                _wake.clear()
                if (enabled() and steward.actor()
                        and not steward_life_memory._manual_lock.locked()
                        and (_life_batch is None or _life_batch.done())):
                    _life_batch = asyncio.create_task(steward_life_memory.run_due())
                await maybe_run_batch()
                await steward.daily(startup=startup)
                startup = False
                await asyncio.wait_for(_wake.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning('Life diary worker unavailable', exc_info=True)
                await asyncio.sleep(5)
    finally:
        if _life_batch is not None:
            _life_batch.cancel()
            await asyncio.gather(_life_batch, return_exceptions=True)
            _life_batch = None


async def start():
    global _worker, _wake
    if _worker is not None:
        return
    await ensure_schema()
    async with get_db() as db:
        await db.execute("UPDATE life_diary_jobs SET status='pending' WHERE status='running'")
        await db.commit()
    _wake = asyncio.Event()
    _worker = asyncio.create_task(_loop(), context=contextvars.Context())


async def stop():
    global _worker, _wake
    if _worker:
        _worker.cancel()
        try:
            await _worker
        except (asyncio.CancelledError, Exception):
            pass
    _worker, _wake = None, None
