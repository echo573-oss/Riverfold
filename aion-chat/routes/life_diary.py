"""生活日记的查询与手动触发接口。"""
from fastapi import APIRouter, HTTPException

import asyncio
from datetime import date as Date

from pydantic import BaseModel, ConfigDict

import daybook
import life_diary
import steward

router = APIRouter(prefix='/api/life-diary', tags=['life-diary'])


@router.get('')
async def read_diary(date: str = ''):
    if date:
        try:
            life_diary.file_for(date)
        except ValueError:
            raise HTTPException(422, '日期不正确')
    return await life_diary.snapshot(date=date)


@router.post('/run')
async def run_now():
    await life_diary.ensure_schema()
    if not life_diary.enabled():
        raise HTTPException(409, '请先开启生活日记')
    ran = await life_diary.maybe_run_batch(force=True)
    return {'ok': ran, **(await life_diary.snapshot())}


@router.get('/pages')
async def pages(start: Date, end: Date, view: str = "day"):
    if start > end or (end - start).days > 365:
        raise HTTPException(422, '一次最多翻阅一年')
    try:
        root = steward.transaction_root() if steward.actor() and view in ('day', 'year') else None
        originals = await steward.receipts.day_links(start) if root and view == 'day' else None
        result = await asyncio.to_thread(daybook.read_range, start.isoformat(), end.isoformat(),
                                         life_diary.diary_root(), root, calendar=view == 'year', originals=originals)
    except (ValueError, OSError):
        raise HTTPException(409, '部分日记无法读取，请检查日期与文件格式')
    return {'days': result, 'sports': daybook.SPORTS, 'empty': daybook.revision('')}


class Edit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str
    changes: dict[str, list[str]]


@router.put('/pages/{day}')
async def edit(day: Date, edit: Edit):
    if not edit.changes or not set(edit.changes) <= set(daybook.FIELDS):
        raise HTTPException(422, '只能修改生活日记')
    try:
        await life_diary._write_diary(dict(date=day.isoformat(), changes=edit.changes,
                                           revision=edit.revision, fields={}, blocks=[], sources=[]), {}, {})
    except life_diary.SourceChanged:
        raise HTTPException(409, '这页已在别处更新，草稿仍保留，请核对后再保存')
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    await life_diary._notify_changed()
    return {'ok': True}
