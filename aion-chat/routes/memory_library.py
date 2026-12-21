"""Shared, paginated management of active memories and their original archives."""
import json
import time
import uuid
from datetime import date as Date, datetime, timedelta
from typing import Literal

import aiosqlite
import residents
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from active_memory_search import DELETED_SUPERSEDE_SENTINEL, resolve_supersede_chain
from database import get_db
from memory import (
    get_embedding, _pack_embedding, _unpack_embedding, _memory_time_payload,
    memory_kind_for_type, _source_ids_for_memory, batch_cosine_similarities,
)
from memory_compression import normalize_downgraded_fact, resolve_source_memories
from memory_store import source_rows
from memory_observability import STAT_FIELDS, recent_verdicts
from memory_topics import linked_topics_for_memories
from memory_fts import search_records_fts
from memory_ranking import (
    _CHATROOM_SELF_EN_TOKENS,
    _MAIN_SELF_EN_TOKENS,
    _build_keyword_df,
    _keyword_match_score,
    _parse_memory_keywords,
    memories_content_overlap,
    sanitize_fts_query_for_recall,
)
from memory_vectors import clear_pending_vector, current_embedding_model_key, embedding_model_compatible, embedding_model_of
from memory_write_policy import long_term_memory_sql, long_term_promotion_review

router = APIRouter(prefix='/api/memory-library')
Store = Literal['main', 'chatroom']
OCCURRED = 'COALESCE(source_end_ts,source_start_ts,created_at)'
FIELDS = ('id,content,keywords,importance,created_at,source_start_ts,source_end_ts,'
          'source_msg_id,unresolved,evidence_summary,evidence_detail_level,archive_state,'
          'compression_stage,compression_batch_id,source_memory_ids,period_kind,'
          'review_state,reviewed_at,thought_edit_times,superseded_by,archived_at')

_MAILBOX_CATEGORY_LABELS = {
    'week': '周卡',
    'month': '月卡',
    'fact': '提炼事实',
    'important': '长期重要',
}


def _table(store):
    return 'memories' if store == 'main' else 'chatroom_memories'


def _scope(store, alias=''):
    return f"{alias}scope='connor'" if store == 'chatroom' else '1=1'


def _recall_active_where(store, alias=''):
    return f"{_scope(store, alias)} AND COALESCE({alias}archive_state,'active')='active'"


async def _detail_recall_stats(db, store, mem_id):
    fields = ','.join('s.' + field for field in STAT_FIELDS)
    row = await (await db.execute(
        f'SELECT {fields} FROM memory_recall_stats s '
        f'INNER JOIN {_table(store)} m ON m.id=s.memory_id '
        f'WHERE s.store=? AND s.memory_id=? AND {_recall_active_where(store, "m.")}',
        (store, mem_id),
    )).fetchone()
    return dict(row) if row else {key: 0 if key.endswith('_count') else None for key in STAT_FIELDS}


def _fields(store):
    return FIELDS + (',type,source_conv' if store == 'main' else ',memory_kind,room_id,scope')


async def _ensure_review_columns(db, table: str | None = None):
    tables = (table,) if table else ('memories', 'chatroom_memories')
    for name in tables:
        cols = {row[1] for row in await (await db.execute(f'PRAGMA table_info({name})')).fetchall()}
        if not cols:
            continue
        for col, spec in (
            ('review_state', "TEXT DEFAULT ''"),
            ('reviewed_at', 'REAL'),
            ('thought_edit_times', "TEXT DEFAULT '[]'"),
            ('embedding_model', "TEXT DEFAULT ''"),
            ('superseded_by', "TEXT DEFAULT ''"),
            ('archived_at', 'REAL'),
        ):
            if col not in cols:
                await db.execute(f'ALTER TABLE {name} ADD COLUMN {col} {spec}')


def _mailbox_category(row_dict: dict, store: str) -> str:
    period_kind = str(row_dict.get('period_kind') or '').strip()
    if period_kind in {'week', 'month', 'fact'}:
        return period_kind
    if store == 'main':
        if str(row_dict.get('type') or '').strip().lower() == 'important':
            return 'important'
    else:
        kind = str(row_dict.get('memory_kind') or 'long_term').strip().lower()
        if kind in {'long_term', 'important'}:
            return 'important'
    return ''


def _mailbox_category_sql(store: str, category: str) -> str:
    important_cond = long_term_memory_sql(_table(store))
    if category in {'week', 'month', 'fact'}:
        return "COALESCE(period_kind,'')=?"
    if category == 'important':
        return f"COALESCE(period_kind,'') NOT IN ('week','month','fact') AND {important_cond}"
    return f"(COALESCE(period_kind,'') IN ('week','month','fact') OR {important_cond})"


def _mailbox_where(store: str, status: str = 'pending', category: str = 'all', q: str = '') -> tuple[str, list]:
    # 重新打标的冷藏卡也可以签收，冷藏状态仍供记忆库判断是否参与召回。
    important_cond = long_term_memory_sql(_table(store))
    where = [_scope(store), "(COALESCE(archive_state,'active')='active' "
             f"OR (review_state='pending' AND {important_cond}))"]
    args: list = []
    where.append(_mailbox_category_sql(store, category))
    if category in {'week', 'month', 'fact'}:
        args.append(category)
    if status == 'pending':
        where.append("COALESCE(review_state,'')!='confirmed'")
    elif status == 'confirmed':
        where.append("COALESCE(review_state,'')='confirmed'")
    if q.strip():
        needle = '%' + q.strip().lower().replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        where.append("(LOWER(content) LIKE ? ESCAPE '!' OR LOWER(COALESCE(keywords,'')) LIKE ? ESCAPE '!')")
        args.extend([needle, needle])
    return ' AND '.join(where), args


def _list(value):
    try:
        parsed = json.loads(value or '[]')
        return parsed if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def _names():
    from chatroom import get_chatroom_names
    return get_chatroom_names()


def _item(row, store):
    item = {key: value for key, value in dict(row).items() if key in _fields(store).split(',')}
    item['memory_kind'] = memory_kind_for_type(item.get('type')) if store == 'main' else item.get('memory_kind') or 'long_term'
    item['is_atom'] = not item.get('compression_batch_id') and not item.get('compression_stage') and not _list(item.get('source_memory_ids'))
    item['review_state'] = str(item.get('review_state') or '')
    item['superseded_by'] = str(item.get('superseded_by') or '')
    item['is_superseded'] = bool(item['superseded_by'])
    cat = _mailbox_category(item, store)
    item['mailbox_category'] = cat
    item['mailbox_category_label'] = _MAILBOX_CATEGORY_LABELS.get(cat, '')
    item.update(_memory_time_payload(item))
    return item


async def _get(db, store, mem_id):
    await _ensure_review_columns(db, _table(store))
    row = await (await db.execute(f'SELECT {_fields(store)} FROM {_table(store)} WHERE id=? AND {_scope(store)}', (mem_id,))).fetchone()
    if not row:
        raise HTTPException(404, '这条记忆不存在或已被删除')
    return _item(row, store)


async def _related(db, store, mem_id):
    # Modern links are precise. Older batch links are shown explicitly as candidates.
    rows = await (await db.execute(
        f'SELECT {_fields(store)} FROM {_table(store)} m WHERE {_scope(store, "m.")} AND ('
        "EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(m.source_memory_ids) THEN m.source_memory_ids ELSE '[]' END) j WHERE j.value=?) "
        'OR (m.source_memory_ids IS NULL AND EXISTS (SELECT 1 FROM memory_compression_batch_inputs b '
        'WHERE b.batch_id=m.compression_batch_id AND b.store=? AND b.memory_id=?))) '
        f'ORDER BY {OCCURRED} DESC,id DESC', (mem_id, store, mem_id))).fetchall()
    return [{**_item(row, store), 'lineage_exact': row['source_memory_ids'] is not None} for row in rows]


async def _broadcast(store, event_type, item):
    from ws import manager
    from sync_events import append_sync_event, attach_sync_seq
    event = {'type': event_type if store == 'main' else 'memory_collection_changed',
             'data': {**item, 'target': store}}
    async with get_db() as db:
        seq = await append_sync_event(db, event)
        await db.commit()
    await manager.broadcast(attach_sync_seq(event, seq))


class MemoryWrite(BaseModel):
    content: str = Field(min_length=1, max_length=30000)
    memory_kind: Literal['daily', 'long_term', 'friend', 'lan_thought', 'lumi_thought'] = 'long_term'
    keywords: str = Field(default='', max_length=2000)
    importance: float = Field(default=.5, ge=0, le=1)
    unresolved: bool = False
    evidence_summary: str = Field(default='', max_length=5000)
    date: Date | None = None
    confirm_review: bool = False

    @field_validator('content')
    @classmethod
    def content_not_blank(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('记忆内容不能为空')
        return value


class MailboxAction(BaseModel):
    action: Literal['confirm', 'downgrade_daily', 'cold_archive']


class SupersedeRequest(BaseModel):
    old_ids: list[str] = Field(min_length=1, max_length=20)
    confirm_new: bool = False


@router.get('/mailbox/unread')
async def mailbox_unread():
    async with get_db() as db:
        await _ensure_review_columns(db)
        counts = {}
        for store in ('main', 'chatroom'):
            clause, args = _mailbox_where(store, status='pending', category='all')
            row = await (await db.execute(f'SELECT COUNT(*) FROM {_table(store)} WHERE {clause}', args)).fetchone()
            counts[store] = int(row[0] or 0) if row else 0
    return {'count': counts['main'] + counts['chatroom'], **counts}


@router.get('/recall-stats')
async def recall_stats(
    store: Store = 'main',
    dormant_days: int = Query(14, ge=1, le=3650),
    limit: int = Query(15, ge=1, le=50),
):
    active = _recall_active_where(store, 'm.')
    table = _table(store)
    kind = 'm.type' if store == 'main' else 'm.memory_kind'
    cte = f"""
        WITH active AS (
            SELECT m.id, substr(m.content, 1, 120) AS preview, {kind} AS kind,
                   m.created_at, m.source_start_ts
            FROM {table} m WHERE {active}
        ),
        valid_stats AS (
            SELECT s.* FROM memory_recall_stats s
            INNER JOIN active a ON a.id=s.memory_id WHERE s.store=?
        ),
        cards AS (
            SELECT a.*, COALESCE(s.matched_count, 0) AS matched_count,
                   COALESCE(s.injected_count, 0) AS injected_count,
                   COALESCE(s.session_deduped_count, 0) AS session_deduped_count,
                   s.last_matched_at, s.last_injected_at
            FROM active a LEFT JOIN valid_stats s ON a.id=s.memory_id
        )
    """
    cutoff = time.time() - dormant_days * 86400
    verdicts = recent_verdicts(store)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute('BEGIN')
        summary = await (await db.execute(cte + """
            SELECT COUNT(*) AS active_total,
                   COUNT(NULLIF(matched_count, 0)) AS ever_matched,
                   COUNT(NULLIF(injected_count, 0)) AS ever_injected,
                   COUNT(CASE WHEN matched_count=0 AND created_at<? THEN 1 END) AS dormant_count,
                   COALESCE(SUM(matched_count), 0) AS total_matched,
                   COALESCE(SUM(injected_count), 0) AS total_injected,
                   COALESCE(SUM(session_deduped_count), 0) AS total_session_deduped
            FROM cards
        """, (store, cutoff))).fetchone()

        async def section(predicate, order, args=()):
            rows = await (await db.execute(
                cte + f'SELECT * FROM cards WHERE {predicate} ORDER BY {order}, id LIMIT ?',
                (store, *args, limit),
            )).fetchall()
            items = [dict(row) for row in rows]
            for item in items:
                raw_kind = item.pop('kind')
                item['memory_kind'] = memory_kind_for_type(raw_kind) if store == 'main' else raw_kind or 'long_term'
            return items

        frequent = await section('injected_count>0', 'injected_count DESC, last_injected_at DESC')
        runner_up = await section(
            'matched_count>=2 AND matched_count>injected_count',
            '(matched_count-injected_count) DESC, 1.0*injected_count/matched_count ASC, last_matched_at DESC',
        )
        dormant = await section('matched_count=0 AND created_at<?', 'created_at ASC', (cutoff,))
        ids = sorted({item['id'] for v in verdicts for item in v['entries']})
        if ids:
            marks = ','.join('?' for _ in ids)
            rows = await (await db.execute(
                f'SELECT m.id FROM {table} m WHERE {active} AND m.id IN ({marks})', ids,
            )).fetchall()
            valid_ids = {row['id'] for row in rows}
            for verdict in verdicts:
                # 汇总保留当时的结果，但不再显示已删除或已归档的卡片正文。
                verdict['entries'] = [item for item in verdict['entries'] if item['id'] in valid_ids]
    return {
        'summary': dict(summary), 'frequent': frequent, 'runner_up': runner_up,
        'dormant': dormant, 'dormant_days': dormant_days, 'recent_verdicts': verdicts,
    }


@router.get('/{store}')
async def list_library(store: Store, view: Literal['memories', 'atoms', 'unresolved'] = 'memories',
                       state: Literal['all', 'active', 'cold'] = 'all',
                       kind: Literal['all', 'daily', 'long_term', 'friend', 'lan_thought', 'lumi_thought', 'unresolved'] = 'all',
                       q: str = Query('', max_length=200), start: Date | None = None,
                       end: Date | None = None, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100)):
    if start and end and start > end:
        raise HTTPException(400, '开始日期不能晚于结束日期')
    where, args = [_scope(store)], []
    unresolved_only = view == 'unresolved' or kind == 'unresolved'
    if unresolved_only:
        where.append('unresolved=1')
    if view == 'memories' and not unresolved_only:
        where.append("COALESCE(archive_state,'active')='active'")
    elif view == 'atoms':
        # Durable facts distilled by compression have stage=0 too, but aren't originals.
        where.extend(["COALESCE(compression_stage,0)=0", "COALESCE(compression_batch_id,'')=''",
                      "COALESCE(source_memory_ids,'[]') IN ('[]','')"])
        if state != 'all':
            where.append("COALESCE(archive_state,'active')=?")
            args.append(state)
    if kind not in ('all', 'unresolved'):
        if store == 'main':
            if kind == 'friend':
                where.append("LOWER(type)='friend'")
            elif kind == 'lan_thought':
                where.append("LOWER(type)='lan_thought'")
            else:
                where.append("LOWER(type) " + ('IN' if kind == 'daily' else 'NOT IN') + " ('daily','digest','seeky_digest','seeky_compressed')")
                if kind == 'long_term':
                    where.append("LOWER(type) NOT IN ('friend','lan_thought')")
        else:
            where.append("COALESCE(memory_kind,'long_term')=?")
            args.append(kind)
    if q.strip():
        # Search literals rather than treating user-entered % and _ as wildcards.
        needle = '%' + q.strip().lower().replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        where.append("(LOWER(content) LIKE ? ESCAPE '!' OR LOWER(COALESCE(keywords,'')) LIKE ? ESCAPE '!')")
        args.extend([needle, needle])
    if start:
        where.append(f'{OCCURRED}>=?')
        args.append(datetime.combine(start, datetime.min.time()).timestamp())
    if end:
        where.append('COALESCE(source_start_ts,source_end_ts,created_at)<?')
        args.append(datetime.combine(end + timedelta(days=1), datetime.min.time()).timestamp())
    clause = ' AND '.join(where)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        total = (await (await db.execute(f'SELECT COUNT(*) FROM {_table(store)} WHERE {clause}', args)).fetchone())[0]
        page = min(page, max(1, (total + limit - 1) // limit))
        rows = await (await db.execute(f'SELECT {_fields(store)} FROM {_table(store)} WHERE {clause} '
                                     f'ORDER BY {OCCURRED} DESC,id DESC LIMIT ? OFFSET ?', (*args, limit, (page-1)*limit))).fetchall()
        linked_map = await linked_topics_for_memories(db, store, [str(r['id']) for r in rows])
    items = []
    for row in rows:
        serialized = _item(row, store)
        serialized['linked_topics'] = linked_map.get(serialized['id'], [])
        items.append(serialized)
    return {'items': items, 'total': total, 'page': page, 'limit': limit}


@router.get('/{store}/mailbox')
async def list_mailbox(store: Store, status: Literal['pending', 'confirmed', 'all'] = 'pending',
                       category: Literal['all', 'week', 'month', 'fact', 'important'] = 'all',
                       q: str = Query('', max_length=200), page: int = Query(1, ge=1),
                       limit: int = Query(20, ge=1, le=100)):
    clause, args = _mailbox_where(store, status=status, category=category, q=q)
    order_by = f'COALESCE(reviewed_at,created_at) DESC,{OCCURRED} DESC,id DESC' if status == 'confirmed' else f'{OCCURRED} DESC,id DESC'
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        total = (await (await db.execute(f'SELECT COUNT(*) FROM {_table(store)} WHERE {clause}', args)).fetchone())[0]
        page = min(page, max(1, (total + limit - 1) // limit))
        rows = await (await db.execute(
            f'SELECT {_fields(store)} FROM {_table(store)} WHERE {clause} ORDER BY {order_by} LIMIT ? OFFSET ?',
            (*args, limit, (page - 1) * limit),
        )).fetchall()
        pending_clause, pending_args = _mailbox_where(store, status='pending', category='all')
        pending_total = (await (await db.execute(f'SELECT COUNT(*) FROM {_table(store)} WHERE {pending_clause}', pending_args)).fetchone())[0]
        confirmed_clause, confirmed_args = _mailbox_where(store, status='confirmed', category='all')
        confirmed_total = (await (await db.execute(f'SELECT COUNT(*) FROM {_table(store)} WHERE {confirmed_clause}', confirmed_args)).fetchone())[0]
        counts = {}
        for cat in ('week', 'month', 'fact', 'important'):
            c_clause, c_args = _mailbox_where(store, status=status, category=cat, q=q)
            counts[cat] = int((await (await db.execute(f'SELECT COUNT(*) FROM {_table(store)} WHERE {c_clause}', c_args)).fetchone())[0] or 0)
    return {
        'items': [_item(row, store) for row in rows],
        'total': total,
        'page': page,
        'limit': limit,
        'pending_total': int(pending_total or 0),
        'confirmed_total': int(confirmed_total or 0),
        'counts': counts,
    }


@router.post('/{store}/{mem_id}/mailbox-action')
async def mailbox_action(store: Store, mem_id: str, body: MailboxAction):
    now = time.time()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        await _get(db, store, mem_id)
        if body.action == 'confirm':
            await db.execute(
                f"UPDATE {_table(store)} SET review_state='confirmed', reviewed_at=? WHERE id=? AND {_scope(store)}",
                (now, mem_id),
            )
        elif body.action == 'downgrade_daily':
            kind_col = "type='daily'" if store == 'main' else "memory_kind='daily'"
            await db.execute(
                f"UPDATE {_table(store)} SET {kind_col}, "
                "compression_stage = CASE WHEN COALESCE(compression_stage,0)<1 THEN 1 ELSE compression_stage END, "
                "period_kind='day', "
                f"review_state='confirmed', reviewed_at=? WHERE id=? AND {_scope(store)}",
                (now, mem_id),
            )
        elif body.action == 'cold_archive':
            from memory_vectors import clear_pending_vector

            await db.execute(
                f"UPDATE {_table(store)} SET archive_state='cold', embedding=NULL, embedding_model='', "
                f"review_state='confirmed', reviewed_at=? WHERE id=? AND {_scope(store)}",
                (now, mem_id),
            )
            await clear_pending_vector(db, store, mem_id)
        await db.commit()
        item = await _get(db, store, mem_id)
    await _broadcast(store, 'memory_updated', item)
    return {'ok': True, 'item': item}


@router.get('/{store}/{mem_id}/supersede-candidates')
async def supersede_candidates(store: Store, mem_id: str):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        new_item = await _get(db, store, mem_id)
        emb_row = await (await db.execute(
            f'SELECT embedding, embedding_model FROM {_table(store)} WHERE id=? AND {_scope(store)}',
            (mem_id,),
        )).fetchone()
        rows = await (await db.execute(
            f"SELECT {_fields(store)}, embedding, embedding_model FROM {_table(store)} "
            f"WHERE id != ? AND {_scope(store)} AND COALESCE(archive_state,'active')='active' "
            f"AND COALESCE(superseded_by,'')=''",
            (mem_id,),
        )).fetchall()
        exclude_en = _MAIN_SELF_EN_TOKENS if store == 'main' else _CHATROOM_SELF_EN_TOKENS
        new_kws = _parse_memory_keywords(new_item.get('keywords') or '')
        fts_query = sanitize_fts_query_for_recall(
            str(new_item.get('content') or '')[:160],
            new_kws,
            exclude_en_tokens=exclude_en,
        )
        fts_scores: dict[str, float] = {}
        if fts_query and rows:
            try:
                fts_scores = await search_records_fts(
                    db, store, fts_query, archive_state='active', limit=40, sync_budget_s=0.4
                )
            except Exception:
                fts_scores = {}

    if not rows:
        return {'item': new_item, 'candidates': []}

    model_key = current_embedding_model_key()
    new_vec = None
    if emb_row and emb_row['embedding'] and embedding_model_compatible(emb_row['embedding_model'], model_key):
        new_vec = _unpack_embedding(emb_row['embedding'])
    if not new_vec and new_item.get('content'):
        try:
            new_vec = await get_embedding(new_item['content'], timeout=2)
            if new_vec:
                model_key = embedding_model_of(new_vec, model_key)
        except Exception:
            new_vec = None

    compat_blobs = [
        row['embedding'] if embedding_model_compatible(row['embedding_model'], model_key) else None
        for row in rows
    ]
    vec_sims = batch_cosine_similarities(new_vec, compat_blobs) if new_vec else [0.0] * len(rows)
    row_dicts = [dict(r) for r in rows]
    corpus_size, kw_df = _build_keyword_df(row_dicts)

    scored_candidates: list[dict] = []
    for idx, row in enumerate(rows):
        vec_sim = max(0.0, float(vec_sims[idx]))
        kw_score = _keyword_match_score(
            new_kws,
            row['keywords'] or '',
            query_text=new_item.get('content') or '',
            mem_content=row['content'] or '',
            exclude_en_tokens=exclude_en,
            kw_df=kw_df,
            corpus_size=corpus_size,
        )
        fts_score = float(fts_scores.get(row['id'], 0.0))
        lex = max(kw_score, fts_score * 0.85)
        overlap = memories_content_overlap(new_item.get('content') or '', row['content'] or '')
        score = max(vec_sim * 0.72 + lex * 0.28, lex * 0.85, overlap * 0.90)
        if score < 0.28:
            continue
        if overlap >= 0.35:
            reason = '内容高度相似'
        elif vec_sim >= 0.50 and lex >= 0.30:
            reason = '主题与关键词重合'
        elif lex >= 0.35:
            reason = '关键词／主题命中'
        else:
            reason = '语义接近'
        cand = _item(row, store)
        cand['candidate_score'] = round(score, 4)
        cand['match_reason'] = reason
        scored_candidates.append(cand)

    scored_candidates.sort(key=lambda c: c['candidate_score'], reverse=True)
    return {'item': new_item, 'candidates': scored_candidates[:8]}


@router.post('/{store}/{mem_id}/supersede')
async def supersede_memories(store: Store, mem_id: str, body: SupersedeRequest):
    clean_old_ids = list(dict.fromkeys(str(oid).strip() for oid in body.old_ids if str(oid or '').strip()))
    if not clean_old_ids:
        raise HTTPException(400, '请至少选择一条要替代的旧记忆')
    if mem_id in clean_old_ids:
        raise HTTPException(400, '不能把记忆标成替代自己')

    now = time.time()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        await db.execute('BEGIN IMMEDIATE')
        try:
            new_item = await _get(db, store, mem_id)
            if new_item.get('archive_state') == 'cold':
                raise HTTPException(409, '已归档的记忆不能作为新事实去替代其他记忆')
            for old_id in clean_old_ids:
                await _get(db, store, old_id)

            # 顺着新记忆已有的 superseded_by 链检查，防止形成 A -> B -> A 循环替代
            cur_sup = str(new_item.get('superseded_by') or '').strip()
            visited = {mem_id}
            for _ in range(32):
                if not cur_sup or cur_sup == DELETED_SUPERSEDE_SENTINEL or cur_sup in visited:
                    break
                if cur_sup in clean_old_ids:
                    raise HTTPException(409, '检测到循环替代关系，已取消操作')
                visited.add(cur_sup)
                hop = await (await db.execute(
                    f'SELECT superseded_by FROM {_table(store)} WHERE id=? AND {_scope(store)}',
                    (cur_sup,),
                )).fetchone()
                cur_sup = str(hop['superseded_by'] or '').strip() if hop else ''
            if str(new_item.get('superseded_by') or '').strip():
                raise HTTPException(409, '已被替代的过期记忆不能作为新事实去替代其他记忆')

            for old_id in clean_old_ids:
                await db.execute(
                    f"UPDATE {_table(store)} SET archive_state='cold', superseded_by=?, unresolved=0, "
                    "embedding=NULL, embedding_model='', archived_at=COALESCE(archived_at, ?), "
                    "review_state=CASE WHEN review_state='pending' THEN 'confirmed' ELSE review_state END, "
                    "reviewed_at=CASE WHEN review_state='pending' THEN COALESCE(reviewed_at, ?) ELSE reviewed_at END "
                    f'WHERE id=? AND {_scope(store)}',
                    (mem_id, now, now, old_id),
                )
                await clear_pending_vector(db, store, old_id)

            if body.confirm_new:
                await db.execute(
                    f"UPDATE {_table(store)} SET review_state='confirmed', reviewed_at=? "
                    f'WHERE id=? AND {_scope(store)}',
                    (now, mem_id),
                )

            updated_new = await _get(db, store, mem_id)
            archived_items = [await _get(db, store, oid) for oid in clean_old_ids]
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    await _broadcast(store, 'memory_updated', updated_new)
    for arch in archived_items:
        await _broadcast(store, 'memory_updated', arch)
    return {
        'ok': True,
        'item': updated_new,
        'superseded_ids': clean_old_ids,
        'archived': archived_items,
    }


@router.get('/{store}/{mem_id}')
async def memory_detail(store: Store, mem_id: str):
    scope_sql = " AND scope='connor'" if store == 'chatroom' else ''
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        item = await _get(db, store, mem_id)
        item['recall_stats'] = await _detail_recall_stats(db, store, mem_id)
        related = await _related(db, store, mem_id)
        sup_id = str(item.get('superseded_by') or '').strip()
        sup_info = await resolve_supersede_chain(
            db, _table(store), mem_id, sup_id, scope_sql=scope_sql,
        )
        superseded_by_item = None
        if sup_info['status'] == 'resolved' and sup_info['latest_id']:
            for _attempt in range(3):
                sup_row = await (await db.execute(
                    f'SELECT {_fields(store)} FROM {_table(store)} WHERE id=? AND {_scope(store)}',
                    (sup_info['latest_id'],),
                )).fetchone()
                if (
                    sup_row
                    and str(sup_row['archive_state'] or 'active') == 'active'
                    and not str(sup_row['superseded_by'] or '').strip()
                ):
                    superseded_by_item = _item(sup_row, store)
                    break
                sup_info = await resolve_supersede_chain(
                    db, _table(store), mem_id, sup_id, scope_sql=scope_sql,
                )
                if sup_info['status'] != 'resolved' or not sup_info['latest_id']:
                    break
            if superseded_by_item is None and sup_info['status'] == 'resolved':
                sup_info = {**sup_info, 'status': 'archived_end', 'latest_row': None, 'latest_id': ''}
        sup_rows = await (await db.execute(
            f'SELECT {_fields(store)} FROM {_table(store)} '
            f'WHERE superseded_by=? AND {_scope(store)} ORDER BY {OCCURRED} DESC, id DESC',
            (mem_id,),
        )).fetchall()
        supersedes = [_item(row, store) for row in sup_rows]
        linked_topics = (await linked_topics_for_memories(db, store, [mem_id])).get(mem_id, [])
    originals = await resolve_source_memories(store, mem_id) if not item['is_atom'] else []
    return {
        'item': item,
        'related': related,
        'originals': [{**_item(row, store), 'lineage_exact': row.get('lineage_exact', True)} for row in originals],
        'is_superseded': bool(sup_info['is_superseded']),
        'supersede_status': sup_info['status'],
        'superseded_by_item': superseded_by_item,
        'supersedes': supersedes,
        'linked_topics': linked_topics,
    }


@router.post('/{store}')
async def create_memory(store: Store, body: MemoryWrite):
    if store == 'chatroom' and body.memory_kind == 'lan_thought':
        raise HTTPException(400, '岚的想法只属于主 AI 记忆库')
    if store == 'main' and body.memory_kind == 'lumi_thought':
        raise HTTPException(400, 'Lumi 的想法只属于 Lumi 记忆库')
    mem_id = 'mem_' + uuid.uuid4().hex
    pre_model = current_embedding_model_key()
    vec = await get_embedding(body.content)
    emb_model = embedding_model_of(vec, pre_model) if vec else ''
    is_thought = body.memory_kind in ('lan_thought', 'lumi_thought')
    now = time.time()
    occurred = None if is_thought else (datetime.combine(body.date, datetime.min.time()).timestamp() if body.date else None)
    values = dict(
        id=mem_id,
        content=body.content,
        keywords=body.keywords,
        importance=body.importance,
        unresolved=int(body.unresolved),
        evidence_summary=body.evidence_summary,
        created_at=now,
        source_start_ts=now if is_thought else occurred,
        source_end_ts=now if is_thought else occurred,
        source_msg_id='[]',
        embedding=_pack_embedding(vec) if vec else None,
    )
    if is_thought:
        values['thought_edit_times'] = '[]'
    if store == 'main':
        values['type'] = {'daily':'daily','friend':'friend','long_term':'important','lan_thought':'lan_thought'}[body.memory_kind]
    else:
        values.update(memory_kind=body.memory_kind, scope='connor', room_id='connor_unified')
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        values['embedding_model'] = emb_model
        await db.execute(f'INSERT INTO {_table(store)} ({",".join(values)}) VALUES ({",".join("?" for _ in values)})', tuple(values.values()))
        from memory_vectors import clear_pending_vector, record_pending_vector

        if not vec:
            await record_pending_vector(db, store, mem_id, 'write_time_unavailable')
        else:
            await clear_pending_vector(db, store, mem_id)
        await db.commit()
        item = await _get(db, store, mem_id)
    await _broadcast(store, 'memory_added', item)
    return {'ok': True, 'id': mem_id, 'embedding_ready': bool(vec)}


@router.put('/{store}/{mem_id}')
async def update_memory(store: Store, mem_id: str, body: MemoryWrite):
    if store == 'chatroom' and body.memory_kind == 'lan_thought':
        raise HTTPException(400, '岚的想法只属于主 AI 记忆库')
    if store == 'main' and body.memory_kind == 'lumi_thought':
        raise HTTPException(400, 'Lumi 的想法只属于 Lumi 记忆库')
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        old = await _get(db, store, mem_id)
    values = dict(content=body.content, keywords=body.keywords, importance=body.importance,
                  unresolved=int(body.unresolved), evidence_summary=body.evidence_summary,
                  review_state='confirmed', reviewed_at=time.time())
    embedding_ready = True
    vec = None
    if old['content'] != body.content:
        pre_model = current_embedding_model_key()
        vec = await get_embedding(body.content)
        values['embedding'] = _pack_embedding(vec) if vec else None
        values['embedding_model'] = embedding_model_of(vec, pre_model) if vec else ''
        embedding_ready = bool(vec)  # Never leave a vector for the old content attached.
    if store == 'main':
        if body.memory_kind != old['memory_kind']:
            values['type'] = {'daily':'daily','friend':'friend','long_term':'important','lan_thought':'lan_thought'}[body.memory_kind]
    else:
        values['memory_kind'] = body.memory_kind

    from recent_thoughts import ThoughtCardConflictError, apply_thought_card_update_in_tx, thought_row_version

    old_is_thought = old.get('memory_kind') in ('lan_thought', 'lumi_thought')
    target_is_thought = body.memory_kind in ('lan_thought', 'lumi_thought')
    expected_version = thought_row_version(old, store)

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        await db.execute('BEGIN IMMEDIATE')
        live = await _get(db, store, mem_id)
        live_active = str(live.get('archive_state') or 'active') == 'active'
        if old['content'] != body.content and not live_active:
            values['embedding'] = None
            values['embedding_model'] = ''
            embedding_ready = False
        if body.memory_kind == 'long_term':
            promotion = await long_term_promotion_review(db, _table(store), mem_id)
            if promotion:
                values.update(promotion)
                if store == 'main':
                    values['type'] = 'important'
            elif not body.confirm_review:
                # 记忆库重存同分类的卡，不改变签收状态或时间。
                if live['review_state'] == 'confirmed':
                    values.pop('review_state')
                    values.pop('reviewed_at')
                else:
                    values.update(review_state='pending', reviewed_at=None)
        if target_is_thought or old_is_thought:
            extra_updates = dict(values)
            extra_updates.pop('content', None)
            try:
                res = await apply_thought_card_update_in_tx(
                    db,
                    store=store,
                    card_id=mem_id,
                    expected_content=old['content'],
                    new_content=body.content,
                    new_memory_kind=body.memory_kind,
                    extra_updates=extra_updates,
                    expected_version=expected_version,
                    require_thought_row=False,
                )
            except ThoughtCardConflictError as exc:
                await db.rollback()
                raise HTTPException(409, str(exc))
            if not res:
                await db.rollback()
                raise HTTPException(404, '这条记忆不存在或已被删除')
        else:
            if body.date:
                values['source_start_ts'] = values['source_end_ts'] = datetime.combine(body.date, datetime.min.time()).timestamp()
            if live.get('memory_kind') in ('lan_thought', 'lumi_thought'):
                await db.rollback()
                raise HTTPException(409, '这条记忆刚被修改为长期想法，请刷新后重试')
            await db.execute(f'UPDATE {_table(store)} SET {",".join(k+"=?" for k in values)} WHERE id=? AND {_scope(store)}', (*values.values(), mem_id))
        if body.memory_kind == 'daily':
            await normalize_downgraded_fact(db, _table(store), mem_id)
        if old['content'] != body.content:
            from memory_vectors import clear_pending_vector, record_pending_vector

            if not live_active or embedding_ready:
                await clear_pending_vector(db, store, mem_id)
            else:
                await record_pending_vector(db, store, mem_id, 'write_time_unavailable')
        await db.commit()
        item = await _get(db, store, mem_id)
    await _broadcast(store, 'memory_updated', item)
    return {'ok': True, 'embedding_ready': embedding_ready, 'review_state': item['review_state']}


@router.delete('/{store}/{mem_id}')
async def delete_memory(store: Store, mem_id: str, confirm_related: bool = False):
    from memory_vectors import clear_pending_vector

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await _ensure_review_columns(db, _table(store))
        await db.execute('BEGIN IMMEDIATE')
        target = await _get(db, store, mem_id)
        related = await _related(db, store, mem_id)
        if related and not confirm_related:
            await db.rollback()
            raise HTTPException(409, '这条记忆被其他记忆引用，请查看关联后确认删除')
        for row in related:
            if row['source_memory_ids'] is not None:
                parents = [p for p in _list(row['source_memory_ids']) if p != mem_id]
                await db.execute(f'UPDATE {_table(store)} SET source_memory_ids=? WHERE id=?', (json.dumps(parents), row['id']))
        raw_next = str(target.get('superseded_by') or '').strip()
        forward_target = DELETED_SUPERSEDE_SENTINEL
        if raw_next and raw_next != DELETED_SUPERSEDE_SENTINEL and raw_next != mem_id:
            next_exists = await (await db.execute(
                f'SELECT id FROM {_table(store)} WHERE id=? AND {_scope(store)}',
                (raw_next,),
            )).fetchone()
            if next_exists:
                forward_target = raw_next
        if forward_target == DELETED_SUPERSEDE_SENTINEL:
            await db.execute(
                f'UPDATE {_table(store)} SET superseded_by=? WHERE superseded_by=? AND {_scope(store)}',
                (DELETED_SUPERSEDE_SENTINEL, mem_id),
            )
        else:
            await db.execute(
                f'UPDATE {_table(store)} SET superseded_by = CASE WHEN id=? THEN ? ELSE ? END '
                f'WHERE superseded_by=? AND {_scope(store)}',
                (forward_target, DELETED_SUPERSEDE_SENTINEL, forward_target, mem_id),
            )
        await clear_pending_vector(db, store, mem_id)
        await db.execute('DELETE FROM memory_compression_batch_inputs WHERE store=? AND memory_id=?', (store, mem_id))
        await db.execute(f'DELETE FROM {_table(store)} WHERE id=? AND {_scope(store)}', (mem_id,))
        await db.commit()
    await _broadcast(store, 'memory_deleted', {'id': mem_id})
    return {'ok': True}


@router.get('/{store}/{mem_id}/sources')
async def memory_sources(store: Store, mem_id: str, page: int = Query(1, ge=1), limit: int = Query(50, ge=1, le=100)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        item = await _get(db, store, mem_id)
    originals = await resolve_source_memories(store, mem_id)
    ids = []
    for original in originals:
        source = {**original, 'source_conv': 'chatroom:unified'} if store == 'chatroom' else original
        ids.extend(_source_ids_for_memory(source))
    # An explicitly empty selection must stay empty, not resurrect date candidates.
    explicit = item.get('source_msg_id') is not None
    exact = all(row.get('lineage_exact', True) for row in originals)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if ids or explicit or not item['is_atom']:
            rows, total = await source_rows(db, store, ids=list(dict.fromkeys(ids)), page=page, limit=limit)
        elif item.get('source_start_ts') is not None and item.get('source_end_ts') is not None:
            rows, total = await source_rows(db, store, start=item['source_start_ts'], end=item['source_end_ts'], page=page, limit=limit)
            exact = False
        else:
            rows, total = [], 0
    user, main, companion = _names()
    names = {'user': user, 'assistant': main, 'aion': main, 'connor': companion, 'system': '系统消息'}
    for row in rows:
        # 信箱按 sender_label / speaker / role 的顺序取显示名：给出显示名，免得露出稳定 ID。
        row['name'] = row['speaker'] = residents.display_name(row['role'], names)
    return {'messages': rows, 'total': total, 'page': page,
            'exact': exact, 'has_more': page*limit < total}


class SourceSelection(BaseModel):
    source_message_ids: list[str]


@router.put('/{store}/{mem_id}/sources')
async def save_sources(store: Store, mem_id: str, body: SourceSelection):
    ids = list(dict.fromkeys(body.source_message_ids))
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        db.row_factory = aiosqlite.Row
        item = await _get(db, store, mem_id)
        if not item['is_atom']:
            raise HTTPException(400, '摘要的来源请在对应原子记忆中编辑')
        rows = await source_rows(db, store, ids=ids)
        if {row['id'] for row in rows} != set(ids):
            raise HTTPException(400, '原文不存在或不属于当前记忆库')
        await db.execute(f'UPDATE {_table(store)} SET source_msg_id=? WHERE id=? AND {_scope(store)}', (json.dumps(ids), mem_id))
        await db.commit()
    await _broadcast(store, 'memory_updated', {'id': mem_id, 'source_msg_id': json.dumps(ids)})
    return {'ok': True}


@router.get('/{store}/maintenance/anchor')
async def get_anchor(store: Store):
    if store == 'main':
        from config import load_digest_anchor
        ts = load_digest_anchor()
    else:
        async with get_db() as db:
            row = await (await db.execute("SELECT anchor_ts FROM chatroom_digest_anchors WHERE room_id='connor_unified'")).fetchone()
            ts = row[0] if row else 0
    return {'anchor_ts': ts}


class AnchorWrite(BaseModel):
    date: Date


@router.put('/{store}/maintenance/anchor')
async def set_anchor(store: Store, body: AnchorWrite):
    ts = datetime.combine(body.date, datetime.min.time()).timestamp()
    if store == 'main':
        from config import save_digest_anchor
        save_digest_anchor(ts)
    else:
        async with get_db() as db:
            await db.execute("INSERT OR REPLACE INTO chatroom_digest_anchors (room_id,anchor_ts) VALUES ('connor_unified',?)", (ts,))
            await db.commit()
    return {'ok': True, 'anchor_ts': ts}


@router.post('/{store}/maintenance/digest')
async def digest(store: Store):
    if store == 'main':
        from memory import manual_digest
        return await manual_digest()
    from chatroom import digest_chatroom, load_chatroom_config
    return await digest_chatroom(model_key=load_chatroom_config().get('connor_model') or 'Codex')


@router.post('/{store}/maintenance/rebuild')
async def rebuild(store: Store):
    from memory_vectors import (
        _row_is_active_for_store,
        clear_pending_vector,
        current_embedding_model_key,
        embedding_model_of,
        record_pending_vector,
        update_memory_embedding,
    )

    req_scope = 'connor' if store == 'chatroom' else None
    async with get_db() as db:
        await _ensure_review_columns(db, _table(store))
        rows = await (await db.execute(
            f"SELECT id,content FROM {_table(store)} WHERE {_scope(store)} AND COALESCE(archive_state,'active')='active'"
        )).fetchall()
    success = 0
    for mem_id, content in rows:
        pre_model = current_embedding_model_key()
        vec = await get_embedding(content)
        async with get_db() as db:
            await db.execute('BEGIN IMMEDIATE')
            try:
                if vec:
                    actual_model = embedding_model_of(vec, pre_model)
                    # An edit made while rebuilding must not receive the old content's vector, nor write back a cold card.
                    updated = await update_memory_embedding(
                        db, _table(store), mem_id, vec,
                        expected_content=content,
                        model_key=actual_model,
                        require_active=True,
                        required_scope=req_scope,
                    )
                    if updated or not await _row_is_active_for_store(db, store, mem_id):
                        await clear_pending_vector(db, store, mem_id)
                    success += updated
                else:
                    await record_pending_vector(db, store, mem_id, 'rebuild_unavailable', require_active=True)
                await db.commit()
            except Exception:
                if getattr(db, 'in_transaction', False):
                    await db.rollback()
                raise
    return {'ok': True, 'total': len(rows), 'success': success, 'failed': len(rows)-success}
