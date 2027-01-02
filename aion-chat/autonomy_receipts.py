"""闲时行动的收尾与角色自己的当天行动索引。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from database import get_db


_BEIJING = ZoneInfo("Asia/Shanghai")

ACTION_NAMES = {
    "rest": "休息",
    "private_chat": "给用户发私聊",
    "role_chat": "和另一位家人单独聊聊",
    "billiards_play": "约台球",
    "home_dynamics": "看家庭动态",
    "study_visit": "去书房",
    "memory_browse": "翻记忆库",
    "room_visit": "回房间",
    "diary_browse": "翻旧日记",
    "river_browse": "读《河》",
    "nebula_browse": "读《记忆星云》",
    "album_browse": "翻相册",
    "web_roam": "上网冲浪",
    "wish_pool": "看许愿池",
    "xhs_roam": "逛小红书",
    "taobao_roam": "逛淘宝",
    "friend_visit": "拜访好友",
    "board_check": "看自己的留言板",
    "board_visit": "看朋友家的留言板",
    "seeky_interaction": "进心树",
}

_OUTCOME_LABELS = {
    "finished": "已完成",
    "rested": "自己选了休息",
    "no_action": "没有可选动作",
    "decision_failed": "没选出动作",
    "cancelled": "没有执行",
    "unavailable": "条件不满足，没有执行",
    "no_results": "没搜到匹配的记忆",
    "interrupted": "中途结束",
    "partial": "只完成了一部分",
    "started": "当时已开场",
    "failed": "未完成",
    "round_limit": "到轮次上限，未完成",
    "no_direction": "没有找到方向",
    "tool_failed": "工具没能完成",
    "finish_failed": "聊完了，收尾未完成",
    "summary_save_failed": "聊完了，摘要没存上",
    "takeaway_failed": "聊完了，有内容没带走",
}

_DELIVERY_LABELS = {
    "private": "已发私聊",
    "group": "已发群聊",
    "active_chat": "已发到聊天窗口",
    "moment": "已发朋友圈或评论",
    "external": "已对外留言",
}


def action_outcome(action: str, result: object) -> str:
    """把动作真实返回的状态对齐；没有凭据时，不把跳过或开始当成完成。"""
    if not isinstance(result, dict):
        return getattr(result, "outcome", "finished")
    if result.get("outcome"):
        return str(result["outcome"])
    if result.get("cancelled"):
        return "cancelled"
    if result.get("ok") is False:
        return "failed"
    if action == "friend_visit" and result.get("status") == "interrupted":
        return "interrupted"
    if action == "billiards_play":
        return "started" if result.get("accepted") and result.get("billiards_id") else "unavailable"
    if action == "wish_pool" and result.get("completed") is False:
        return "partial" if result.get("viewed_event") else "unavailable"
    if action in {"board_check", "board_visit"} and result.get("status") in {"busy", "nothing_new", "no_friend"}:
        return "unavailable"
    if action == "board_check" and any(
        entry.get("status") == "closed_during_read" for entry in result.get("results", []) if isinstance(entry, dict)
    ):
        return "partial"
    if action == "xhs_roam":
        xhs = result.get("xhs") or {}
        if xhs.get("status") in {"commented", "replied"} and not xhs.get("wrote"):
            return "partial"
    if action == "taobao_roam" and not result.get("keyword"):
        return "unavailable"
    if action == "album_browse":
        if not result.get("photos"):
            return "unavailable"
        if result.get("share_error"):
            return "partial"
    return "finished"


def action_deliveries(action: str, result: object) -> set[str]:
    """只用实际写入或已确认的发送结果，不把提示语、草稿和计划算进去。"""
    fields = result if isinstance(result, dict) else {}
    message = fields.get("message") if isinstance(result, dict) else getattr(result, "message", None)
    sent = set()
    if isinstance(message, dict) and message.get("id"):
        sent.add(
            "private" if action in {"private_chat", "memory_browse", "home_dynamics"} or message.get("conv_id")
            else "active_chat"
        )
    if (fields.get("group_tease") or {}).get("message"):
        sent.add("group")
    if fields.get("delivered_private"):
        sent.add("private")
    if fields.get("moment") or fields.get("comment"):
        sent.add("moment")
    if action == "xhs_roam" and (fields.get("xhs") or {}).get("wrote"):
        sent.add("external")
    if action == "board_visit" and fields.get("status") in {"replied", "started"}:
        sent.add("external")
    if action == "board_check":
        if fields.get("shared"):
            sent.add("active_chat")
        if any(
            entry.get("status") == "replied" for entry in fields.get("results", []) if isinstance(entry, dict)
        ):
            sent.add("external")
    return sent


def memory_browse_summary(actor: str, outcome: str, result: dict) -> tuple[str, list[str]]:
    opened = result.get("read_count", 0)
    ending = {
        "cancelled": "这次没有开始翻记忆库",
        "interrupted": "中途结束了记忆探索",
        "failed": "这次没能完成记忆探索",
        "tool_failed": "这次没能查完记忆库",
        "no_results": "这次没有搜到匹配的记忆",
        "partial": "翻看了记忆，没能完成后续行动",
        "finished": "翻看了记忆库" if opened else "这次没有打开记忆正文",
    }.get(outcome, "这次没有打开记忆正文")
    details = []
    for key, label in (("read_count", "读了 {} 处正文"), ("empty_searches", "{} 次搜索无匹配"),
                       ("tool_failures", "{} 次查询没能完成")):
        if count := result.get(key):
            details.append(label.format(count))
    return f"{actor}{ending}", details


async def today_wake_context(actor: str, *, now: float) -> str:
    """读取本人当天已存的收尾，不带理由、正文、资料标题或另一位的活动。"""
    today = datetime.fromtimestamp(now, _BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    async with get_db() as db:
        cur = await db.execute(
            "SELECT created_at, metadata FROM idle_events "
            "WHERE actor=? AND action='wake_summary' AND created_at>=? AND created_at<? AND created_at<=? "
            "ORDER BY created_at, id",
            (actor, today.timestamp(), (today + timedelta(days=1)).timestamp(), now),
        )
        rows = await cur.fetchall()
    lines = []
    for created_at, raw_meta in rows:
        try:
            meta = json.loads(raw_meta or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        action = meta.get("selected_action")
        modes = meta.get("deliveries")
        label = ACTION_NAMES.get(action, "唤醒") if isinstance(action, str) else "唤醒"
        if action == "role_chat" and isinstance(modes, list) and "group" in modes:
            label = "在群聊里找另一位家人"
        outcome = meta.get("outcome")
        status = _OUTCOME_LABELS.get(outcome, "结果未记录") if isinstance(outcome, str) else "结果未记录"
        current_receipt = meta.get("receipt_version") == 1
        if outcome == "finished" and not current_receipt:
            status = "旧记录标为完成，未核验实际结果"
        sent = [
            label for mode, label in _DELIVERY_LABELS.items() if mode in modes
        ] if current_receipt and isinstance(modes, list) else []
        moment = datetime.fromtimestamp(created_at, _BEIJING).strftime("%H:%M")
        lines.append(f"- {moment}〔测试〕{label}：{status}" if meta.get("manual") else f"- {moment} {label}：{status}")
        if sent:
            lines[-1] += "；" + "、".join(sent)
    if not lines:
        return ""
    return (
        "\n\n[你今天已做过的闲时行动]\n"
        "以下仅供你接续或避开无意的重复；想接着做还是换一件事，由你决定。\n"
        + "\n".join(lines)
    )
