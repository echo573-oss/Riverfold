"""
设备活动日志 API：上报、查询日期列表、查询指定日期日志、查询最近 N 小时日志
"""

import time

from fastapi import APIRouter
from pydantic import BaseModel
from typing import Literal, Optional

from activity import (
    append_activity_log, read_activity_logs, read_recent_activity,
    get_available_dates, cleanup_old_activity_logs, KEEP_HOURS,
    resolve_app_name, pc_tracker, generate_activity_summary,
    is_activity_tracking_enabled, set_activity_tracking_enabled,
    pc_display_tracker, record_phone_context, record_notification,
    remove_notification_context, get_device_context_snapshot,
    get_device_context_for_prompt, is_device_usage_entry,
)
from ws import manager
from family_events import record_user_event

router = APIRouter()

SEEKY_EVENT_PHRASES = {
    "feed": "投喂了",
    "clean": "清理了",
    "play": "玩耍了",
    "tease": "逗弄了",
    "scare": "吓唬了",
    "tap_glass": "拍打了玻璃",
    "threaten": "威胁了",
}


# ── 上报 ──────────────────────────────────────────

class ActivityReport(BaseModel):
    device: str             # "phone" | "pc"
    app: str                # 应用名 / 进程名
    title: Optional[str] = ""   # 窗口标题 / 额外描述
    timestamp: Optional[float] = None  # 客户端时间戳，不传则用服务端时间


class DeviceContextBody(BaseModel):
    data: dict


class NotificationRemoveBody(BaseModel):
    key: str
    observed_at: Optional[float] = None


class FamilyEventBody(BaseModel):
    kind: Literal["seeky_feed", "seeky_clean"]
    subject_name: str = ""


@router.post("/api/activity/report")
async def report_activity(report: ActivityReport):
    """接收设备活动上报"""
    # 解析 App 名称（包名 → 中文名）
    resolved = resolve_app_name(report.app, report.title or "")
    if resolved is None:
        # 需要过滤的系统应用（桌面、SystemUI 等）
        return {"ok": True, "filtered": True}

    now = time.time()
    ts = report.timestamp or now

    entry = {
        "timestamp": ts,
        "time": time.strftime("%H:%M:%S", time.localtime(ts)),
        "date": time.strftime("%Y-%m-%d", time.localtime(ts)),
        "device": report.device,
        "app": resolved,
        "title": report.title or "",
    }

    append_activity_log(entry)

    # 每次上报后顺带清理过期数据
    try:
        cleanup_old_activity_logs()
    except Exception:
        pass

    # 广播给前端
    await manager.broadcast({
        "type": "activity_log",
        "data": entry
    })

    return {"ok": True}


@router.post("/api/device-context/phone")
async def report_phone_context(body: DeviceContextBody):
    changes = record_phone_context(body.data)
    if changes:
        try:
            cleanup_old_activity_logs()
        except Exception:
            pass
        await manager.broadcast({
            "type": "device_context_changed",
            "data": {"changed": len(changes)},
        })
    return {"ok": True, "changed": len(changes)}


@router.post("/api/device-context/notification")
async def report_notification_context(body: DeviceContextBody):
    event = record_notification(body.data)
    if event:
        try:
            cleanup_old_activity_logs()
        except Exception:
            pass
        await manager.broadcast({
            "type": "device_context_changed",
            "data": {"notification": body.data.get("key", "")},
        })
    return {"ok": True, "accepted": bool(event)}


@router.post("/api/device-context/notification/remove")
async def remove_notification(body: NotificationRemoveBody):
    event = remove_notification_context(body.key, body.observed_at)
    if event:
        await manager.broadcast({
            "type": "device_context_changed",
            "data": {"notification_removed": body.key},
        })
    return {"ok": True, "removed": bool(event)}


@router.post("/api/family-events")
async def report_family_event(body: FamilyEventBody):
    recorded = await record_user_event(
        body.kind,
        metadata={"subject_name": body.subject_name.strip()[:80]},
    )
    if recorded:
        await manager.broadcast({"type": "family_event", "data": {"kind": body.kind}})
    return {"ok": True, "recorded": recorded}


@router.get("/api/device-context/status")
async def device_context_status():
    snapshot = get_device_context_snapshot()
    snapshot["prompt"] = get_device_context_for_prompt()
    snapshot["activity_tracking_enabled"] = is_activity_tracking_enabled()
    return snapshot


# ── 查询 ──────────────────────────────────────────

@router.get("/api/activity/status")
async def activity_tracker_status():
    """PC 采集线程状态诊断"""
    return {
        "pc_tracker_running": pc_tracker._running,
        "thread_alive": pc_tracker._thread is not None and pc_tracker._thread.is_alive(),
        "last_title": pc_tracker._last_title,
        "has_event_loop": pc_tracker._event_loop is not None,
        "interval": pc_tracker.interval,
        "pc_display": pc_display_tracker.get_status(),
    }

def _resolve_entries(entries: list) -> list:
    """对历史条目做名称解析 + 过滤"""
    result = []
    for e in entries:
        if not is_device_usage_entry(e):
            continue
        resolved = resolve_app_name(e.get("app", ""), e.get("title", ""))
        if resolved is None:
            continue  # 过滤系统应用
        result.append({**e, "app": resolved})
    return result


from family_timeline import (
    _idle_event_timeline_title,
    list_family_timeline,
)


@router.get("/api/timeline")
async def get_timeline(hours: int = 24, limit: int = 300):
    return await list_family_timeline(viewer="user", hours=hours, limit=limit)


@router.get("/api/activity/dates")
async def list_activity_dates():
    """返回所有有日志的日期"""
    return {"dates": get_available_dates()}


@router.get("/api/activity/logs/{date_str}")
async def get_activity_logs(date_str: str):
    """返回指定日期的活动日志"""
    entries = read_activity_logs(date_str)
    return {"entries": _resolve_entries(entries), "date": date_str}


@router.post("/api/activity/clear")
async def clear_all_activity_logs():
    """清除所有活动日志"""
    from activity import ACTIVITY_LOGS_DIR
    count = 0
    for f in ACTIVITY_LOGS_DIR.glob("*.jsonl"):
        f.unlink(missing_ok=True)
        count += 1
    return {"ok": True, "deleted": count}


@router.get("/api/activity/recent")
async def get_recent_activity(hours: int = KEEP_HOURS):
    """返回最近 N 小时的活动日志"""
    entries = read_recent_activity(hours)
    return {"entries": _resolve_entries(entries), "hours": hours}


@router.get("/api/activity/summary")
async def get_activity_summary(hours: int = KEEP_HOURS):
    """返回最近 N 小时的 10 分钟窗口活动摘要"""
    summaries = generate_activity_summary(hours)
    return {"summaries": summaries, "hours": hours}


# ── 活动追踪总开关 ──────────────────────────────────

@router.get("/api/activity/config")
async def get_activity_config():
    """获取活动追踪配置"""
    return {"activity_tracking_enabled": is_activity_tracking_enabled()}


class ActivityConfigUpdate(BaseModel):
    activity_tracking_enabled: bool


@router.put("/api/activity/config")
async def update_activity_config(body: ActivityConfigUpdate):
    """更新活动追踪配置"""
    set_activity_tracking_enabled(body.activity_tracking_enabled)
    await manager.broadcast({
        "type": "activity_config_changed",
        "data": {"activity_tracking_enabled": body.activity_tracking_enabled}
    })
    return {"ok": True, "activity_tracking_enabled": body.activity_tracking_enabled}
