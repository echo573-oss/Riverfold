"""自主唤醒的磁盘回放和消息送达说明。"""

import json
import logging
import math
import re
import time
import uuid
from threading import Lock

from autonomy_receipts import _DELIVERY_LABELS

_MAX_FILE_BYTES = 2 * 1024 * 1024
_FILE_LOCK = Lock()
_LOG = logging.getLogger(__name__)


def new_trace_id(actor: str) -> str:
    return f"wake_{actor}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"


def build_delivery_explanation(
    *, action: str, outcome: str, deliveries: set[str] | list[str],
    skipped: str = "", followup_chat: str = "", error: str = "",
) -> str:
    if deliveries:
        labels = [_DELIVERY_LABELS.get(channel, "已发往其他渠道") for channel in sorted(set(deliveries))]
        return "、".join(labels) + ("；行动结束后还顺便聊了起来" if followup_chat else "")
    skip_reason = {
        "user_active": "刚刚有新消息，用户正在活跃对话中，为免打扰取消主动发消息",
        "disabled": "自主唤醒已关闭，本次停止发送消息",
        "action_disabled": "对应的聊天动作开关未开启，本次没有发消息",
        "stale_after_sleep": "电脑休眠期间唤醒已过期，未继续执行",
    }.get(skipped)
    if skip_reason:
        return skip_reason
    if outcome in {"finished", "partial", "started", "interrupted"}:
        return "本次属于静默完成或内部探索（或模型未选择顺便分享），没有向你发消息"
    return {
        "rested": "本次角色自主选择了休息，没有发消息",
        "no_action": "当前没有满足条件的可用动作，没有触发消息",
        "decision_failed": "动作决策时模型调用失败，未能执行或发消息",
        "unavailable": "所选动作前提条件不满足，未执行也不发消息",
        "no_results": "没有找到匹配的记忆，本次未发消息",
        "cancelled": "本次行动被取消，未发送消息",
        "failed": "本次执行异常失败，未发送消息",
    }.get(outcome, "本次行动没有完成，没有向你发消息")


def _trace_filename(actor: str) -> str:
    safe_actor = re.sub(r"[^a-zA-Z0-9_-]", "", actor) or "unknown"
    return f"{safe_actor}.jsonl"


def append_wake_trace(record: dict) -> dict:
    import config

    directory = config.DATA_DIR / "autonomy_traces"
    path = directory / _trace_filename(str(record.get("actor") or ""))
    try:
        line = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        with _FILE_LOCK:
            directory.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size >= _MAX_FILE_BYTES:
                path.replace(path.with_suffix(".jsonl.1"))
            with path.open("a+b") as stream:
                if stream.seek(0, 2):
                    stream.seek(-1, 2)
                    if stream.read(1) != b"\n":
                        # 上次写入若中断，新记录也必须独占一行。
                        line = b"\n" + line
                stream.write(line)
    except (OSError, ValueError, TypeError) as exc:
        _LOG.warning("自主唤醒回放写入失败：%s", type(exc).__name__)
    return record


def _read_records(actor: str | None = None):
    import config

    directory = config.DATA_DIR / "autonomy_traces"
    if actor is None:
        paths = [*directory.glob("*.jsonl"), *directory.glob("*.jsonl.1")]
    else:
        path = directory / _trace_filename(actor)
        paths = [path, path.with_suffix(".jsonl.1")]
    for path in paths:
        try:
            with path.open("rb") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(record, dict):
                        yield record
        except FileNotFoundError:
            continue
        except OSError as exc:
            _LOG.warning("自主唤醒回放读取失败：%s", type(exc).__name__)


def list_wake_traces(
    actor: str | None = None, *, limit: int = 50, outcome: str = "", since_ts: float | None = None,
) -> list[dict]:
    items = []
    with _FILE_LOCK:
        for record in _read_records(actor):
            if actor is not None and record.get("actor") != actor:
                continue
            execution = record.get("execution")
            status = execution.get("outcome") if isinstance(execution, dict) else None
            if outcome and (status or record.get("outcome")) != outcome:
                continue
            try:
                created_at = float(record["created_at"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(created_at) or (since_ts is not None and created_at < since_ts):
                continue
            items.append((created_at, record))
    items.sort(key=lambda item: item[0], reverse=True)
    return [record for _, record in items[:max(1, min(int(limit or 50), 200))]]


def get_wake_trace(trace_id: str) -> dict | None:
    if not trace_id:
        return None
    with _FILE_LOCK:
        return next((record for record in _read_records() if record.get("trace_id") == trace_id), None)
