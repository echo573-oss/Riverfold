"""给系统日志提供有界的自动任务状态；不负责调度。"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

from config import DATA_DIR, atomic_write_json

STATUS_PATH = DATA_DIR / 'automatic_task_status.json'
log = logging.getLogger(__name__)
_lock = threading.Lock()
_tasks = {
    'backup': ('聊天数据备份', '失败后不会立即重试；仍按原规则定时备份或在启动时补备。'),
    'backup_nas': ('聊天备份同步到 NAS', '不会自动重传这份备份；下一次本地备份成功后会再次尝试同步。'),
    'calendar_main': ('记忆压缩 · 主记忆', '每个记忆日失败后最多再试一次。'),
    'calendar_chatroom': ('记忆压缩 · 聊天室', '每个记忆日失败后最多再试一次。'),
    'window_toc': ('窗口目录 · 空闲压缩', '每 5 分钟巡检；失败的窗口等冷却结束后再按条件检查。'),
    'wake_aion': ('岚的自主醒来', '不会补跑这一次；服务会继续检查下一次醒来时间。'),
    'wake_connor': ('Lumi 的自主醒来', '不会补跑这一次；服务会继续检查下一次醒来时间。'),
    'recent_life': ('知的近期生活', '一般失败有限次重试；模型限流时保留消息，等恢复后再整理。'),
    'life_diary': ('生活日记', '每条消息最多尝试 6 次；限流或连续失败后，从次日整理时间起每天再试一次。'),
}
_states = {'success', 'skipped', 'failed', 'waiting', 'partial'}


def _load() -> dict:
    try:
        data = json.loads(STATUS_PATH.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return data
    except (FileNotFoundError, ValueError):
        pass
    return {}


def _record(task: str, status: str, reason: str, retry: str, retry_at: float | None) -> None:
    with _lock:
        rows = _load()
        old = rows.get(task)
        old = old if isinstance(old, dict) else {}
        fields = {'status': status, 'reason': reason, 'retry': retry, 'retry_at': retry_at}
        # 同一条「没到时间」「没有新增」反复出现时，不重复落盘。
        if status in {'skipped', 'waiting'} and all(old.get(k) == v for k, v in fields.items()):
            return
        fields['recorded_at'] = time.time()
        fields['last_success_at'] = fields['recorded_at'] if status == 'success' else old.get('last_success_at')
        rows[task] = fields
        atomic_write_json(STATUS_PATH, rows)


async def record(task: str, status: str, reason: str, *, retry: str = '', retry_at: float | None = None) -> None:
    """只传固定的运维短句，不传原始异常、消息内容、凭据或路径。"""
    if task not in _tasks or status not in _states:
        return
    try:
        await asyncio.to_thread(_record, task, status, reason, retry, retry_at)
    except Exception as exc:
        log.warning('自动任务状态未能保存（%s）', type(exc).__name__)


def snapshot() -> list[dict]:
    rows = _load()
    result = []
    for task, (label, retry) in _tasks.items():
        stored = rows.get(task)
        row = stored if isinstance(stored, dict) else {}
        result.append({
            'id': task, 'label': label, 'status': row.get('status', 'unrecorded'),
            'reason': row.get('reason', ''), 'retry': row.get('retry') or retry,
            'retry_at': row.get('retry_at'), 'recorded_at': row.get('recorded_at'),
            'last_success_at': row.get('last_success_at'),
        })
    return result
