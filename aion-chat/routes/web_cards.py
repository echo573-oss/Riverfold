"""即兴互动 SVG 小动画卡片的改名、原地修改与上下文辅助接口。"""
from __future__ import annotations

import residents
import resident_scenes as scenes
import asyncio
import json
import re
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from chat_web_cards import (
    EDIT_PROMPT,
    EDIT_REQUEST,
    load_card_svg_source,
    save_interactive_svg_card,
)
from database import get_db
from private_messages import update_private_message

router = APIRouter(prefix='/api/web-cards', tags=['web-cards'])
TABLES = {
    'private': ('messages', 'conv_id', 'role'),
    'chatroom': ('chatroom_messages', 'room_id', 'sender'),
}


def _parse_attachments(raw) -> list:
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return list(parsed) if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


async def revision_context(scope: str, parent_id: str, query: str, actor: str = 'aion') -> str:
    """当用户在聊天里顺口要求修改最近的互动小动画时，自动注入原独立 SVG 源码。"""
    if scope not in TABLES or not EDIT_REQUEST.search(query or ''):
        return ''
    table, parent_col, role_col = TABLES[scope]
    author = 'assistant' if scope == 'private' else actor
    async with get_db() as db:
        rows = await (await db.execute(
            f'SELECT attachments FROM {table} WHERE {parent_col}=? AND {role_col}=? ORDER BY created_at DESC LIMIT 12',
            (parent_id, author),
        )).fetchall()
    for index, row in enumerate(rows):
        raw = row[0] if not isinstance(row, dict) else row.get('attachments')
        for card in _parse_attachments(raw):
            if not isinstance(card, dict) or card.get('type') != 'web_card' or card.get('format') != 'svg':
                continue
            title = str(card.get('title') or '')
            named = (title and title in query) or bool(re.search(r'动画|小画|卡片|这个互动', query))
            followup = index == 0 and bool(re.search(
                r'点不动|没反应|打不开|把.{0,25}(改|换|变)成|^(?:再)?(?:改一下|换个颜色|加个按钮)',
                query,
            ))
            if named or followup:
                source = load_card_svg_source(card)
                if source:
                    return '本轮提到的原动画如下，请按刚才的要求修改，在回复中给出完整的新版 <svg>。\n' + source
    return ''


class CardChange(BaseModel):
    revision: int = Field(ge=1)
    instruction: str = Field(default='', max_length=600)
    title: str | None = Field(default=None, max_length=60)


@router.post('/{scope}/{msg_id}/{card_id}')
async def change_card(scope: Literal['private', 'chatroom'], msg_id: str, card_id: str, body: CardChange):
    from ai_providers import simple_ai_call
    from capabilities import is_capability_enabled
    from config import DEFAULT_MODEL
    from chatroom import load_chatroom_config
    from ws import manager

    rename = body.title is not None
    if not rename and not is_capability_enabled('web_cards'):
        raise HTTPException(409, '即兴互动动画已关闭')
    if rename and not body.title.strip():
        raise HTTPException(422, '请填写标题')
    if not rename and not body.instruction.strip():
        raise HTTPException(422, '请填写修改内容')

    table, parent_col, role_col = TABLES[scope]
    async with get_db() as db:
        row = await (await db.execute(
            f'SELECT {parent_col}, {role_col}, attachments FROM {table} WHERE id=?',
            (msg_id,),
        )).fetchone()
        if not row:
            raise HTTPException(404, '未找到对应消息')
        parent_id, sender, raw_atts = row[0], row[1], row[2]
        actor = residents.require_actor(residents.private_author(sender) if scope == "private" else sender)
        if scope == "chatroom":
            await scenes.check_room(db, parent_id, actor)
    atts = _parse_attachments(raw_atts)
    card_idx = next(
        (i for i, a in enumerate(atts) if isinstance(a, dict) and a.get('type') == 'web_card' and a.get('id') == card_id),
        -1,
    )
    if card_idx < 0:
        raise HTTPException(404, '未找到对应小动画卡片')
    current_card = dict(atts[card_idx])
    cur_rev = int(current_card.get('revision') or 1)
    if body.revision != cur_rev:
        raise HTTPException(409, '卡片已被更新，请刷新后重试')

    if rename:
        updated_card = {
            **current_card,
            'title': body.title.strip()[:60],
            'revision': cur_rev + 1,
        }
    else:
        source = load_card_svg_source(current_card)
        if not source:
            raise HTTPException(404, '原动画文件不存在，无法修改')
        model_key = DEFAULT_MODEL
        if scope == 'chatroom':
            cr_cfg = load_chatroom_config()
            model_key = cr_cfg.get(f'{actor}_model') or DEFAULT_MODEL
        prompt_messages = [
            {'role': 'system', 'content': EDIT_PROMPT},
            {
                'role': 'user',
                'content': f'原动画：\n{source}\n\n修改要求：{body.instruction.strip()}',
            },
        ]
        reply = await simple_ai_call(prompt_messages, model=model_key)

    async with get_db() as db:
        await db.execute('BEGIN IMMEDIATE')
        fresh = await (await db.execute(
            f'SELECT attachments FROM {table} WHERE id=? AND {parent_col}=? AND {role_col}=?',
            (msg_id, parent_id, sender),
        )).fetchone()
        if not fresh:
            raise HTTPException(404, '未找到对应消息')
        fresh_atts = _parse_attachments(fresh[0])
        fresh_idx = next(
            (i for i, a in enumerate(fresh_atts) if isinstance(a, dict) and a.get('type') == 'web_card' and a.get('id') == card_id),
            -1,
        )
        if fresh_idx < 0:
            raise HTTPException(404, '未找到对应小动画卡片')
        if int(fresh_atts[fresh_idx].get('revision') or 1) != cur_rev:
            raise HTTPException(409, '卡片已被并发更新，请重试')
        if scope == "chatroom":
            await scenes.check_room(db, parent_id, actor)
        else:
            residents.private_author(sender)
        if not rename:
            try:
                updated_card = save_interactive_svg_card(reply, card_id=card_id, revision=cur_rev + 1)
            except ValueError as exc:
                raise HTTPException(422, f'修改后的动画未通过校验：{exc}') from exc
        fresh_atts[fresh_idx] = updated_card
        if scope == 'private':
            event = await update_private_message(db, msg_id, attachments=fresh_atts)
        else:
            await db.execute(
                'UPDATE chatroom_messages SET attachments=? WHERE id=?',
                (json.dumps(fresh_atts, ensure_ascii=False), msg_id),
            )
            event = {'type': 'chatroom_msg_updated', 'data': {
                'id': msg_id, parent_col: parent_id, 'attachments': fresh_atts,
            }}
        await db.commit()
    if not rename:
        from chat_svg_attachments import archive_chat_svgs_to_album
        await asyncio.to_thread(archive_chat_svgs_to_album, [], [updated_card], actor=actor)
    await manager.broadcast(event)
    return {'ok': True, 'card': updated_card}
