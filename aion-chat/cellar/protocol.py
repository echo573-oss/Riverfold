"""不知归酒窖动作协议：酒桌上下文渲染、全线路文本指令解析执行与闭门隐私保护。

设计要点：
- 采用小家全线路（HTTP API / Codex CLI / AGY / Kiro）通用的方括号文本协议；
- 仅在当前聊天空间存在活跃酒局时才向指令通道注入酒窖能力块，普通聊天提到“喝酒/微醺”等词
  绝不动态改动能力提示词，避免触发 CLI 热会话重建；
- V1 饮酒严格引用酒柜中已有饮品及其系统维护参数，不开放模型自填醉意增量旁路；
- 闭门双人交流互动仅在当次任务内存流转，绝不落库公开事件或广播。
"""

from __future__ import annotations

import json
import re
from typing import Any

from .service import (
    actor_labels,
    consume_drink,
    decline_offer,
    get_active_session_for_space,
    leave_seat,
    list_drinks,
    offer_drink,
    resolve_actor_token,
    toast_actors,
)
from .state import (
    CellarStateError,
    V1_RESIDENT_IDS,
    get_actor_profile,
    is_cellar_enabled,
    update_actor_profile,
)

CELLAR_ACTION_RE = re.compile(
    r"\[\s*CELLAR\s*[：:]\s*([^\]]+)\]",
    re.IGNORECASE,
)
CELLAR_PROFILE_UPDATE_RE = re.compile(
    r"\[\s*CELLAR_PROFILE_UPDATE\s*\]([\s\S]*?)\[\s*/\s*CELLAR_PROFILE_UPDATE\s*\]",
    re.IGNORECASE,
)
CELLAR_PROFILE_READ_RE = re.compile(
    r"\[\s*CELLAR_PROFILE_READ\s*\]",
    re.IGNORECASE,
)


def strip_cellar_commands(text: str) -> str:
    """从对外展示或朗读的文本中剥离酒窖协议标签。"""
    if not text:
        return ""
    cleaned = CELLAR_PROFILE_UPDATE_RE.sub("", str(text))
    cleaned = CELLAR_PROFILE_READ_RE.sub("", cleaned)
    cleaned = CELLAR_ACTION_RE.sub("", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _parse_action_spec(raw: str) -> tuple[str, list[str]]:
    parts = [p.strip() for p in re.split(r"[|｜]", str(raw or "").strip())]
    action = (parts[0].lower() if parts else "").strip()
    args = [p for p in parts[1:] if p]
    return action, args


def _format_compact_menu(drinks: list[dict[str, Any]]) -> str:
    groups: dict[str, list[str]] = {
        "酒类": [],
        "无酒精": [],
        "醒酒": [],
    }
    for d in drinks:
        std = float(d.get("std_units") or 0.0)
        name = str(d.get("name") or "").strip()
        if not name:
            continue
        if std < 0:
            groups["醒酒"].append(f"{name}({std:g}杯)")
        elif d.get("is_alcoholic") or std > 0:
            groups["酒类"].append(f"{name}(+{std:g}杯)")
        else:
            groups["无酒精"].append(name)
    lines = []
    for label, items in groups.items():
        if items:
            lines.append(f"  - {label}：{'、'.join(items[:24])}")
    return "\n".join(lines)


def _format_profile_summary(profile: dict[str, Any]) -> str:
    parts = [
        f"耐受度={profile['tolerance']}，代谢={profile['decay_per_hour']}/小时，上限={profile['max_level']}",
    ]
    for tier in profile.get("tiers") or []:
        if float(tier.get("threshold") or 0.0) <= 0.0:
            continue
        desc = str(tier.get("description") or "").strip()
        shown = desc[:120] + ("…" if len(desc) > 120 else "") if desc else "（尚未亲笔填写）"
        parts.append(f"  - {tier['label']}(>={tier['threshold']}): {shown}")
    return "\n".join(parts)


async def build_space_context_blocks(
    actor_id: str,
    *,
    space_type: str,
    space_id: str,
    query_text: str = "",
) -> tuple[str, str]:
    """构建当前聊天空间的酒窖能力说明（CTX_ABILITY）与实时酒桌现况（CTX_RUNTIME）。

    明确启用条件：仅当酒窖已开启且当前聊天空间存在进行中的活跃酒局时注入；
    普通聊天提及喝酒/微醺等词绝不改动能力块，避免打断 CLI 热会话。
    """
    del query_text  # 明确不按关键词动态切换能力提示词
    if not is_cellar_enabled():
        return "", ""
    actor = str(actor_id or "").strip()
    if actor not in V1_RESIDENT_IDS:
        return "", ""
    if not space_type or not space_id:
        return "", ""

    session = await get_active_session_for_space(space_type, space_id)
    if session is None:
        return "", ""

    ability_parts: list[str] = []
    runtime_parts: list[str] = []
    labels = actor_labels()

    my_cup = next((c for c in session["cups"] if c["actor_id"] == actor), None)
    if my_cup and my_cup["in_seat"]:
        ability_parts.append(
            "【不知归酒窖 · 酒桌动作协议】\n"
            "你现在正在「不知归」酒窖酒局中。喝不喝、喝什么、是否拒绝或换杯完全由你自主决定，系统绝不替你喝酒。\n"
            "当你决定执行酒桌动作时，可在回复末尾附带以下方括号指令（系统会自动执行并对界面隐藏标签）：\n"
            "- 喝一杯（酒柜中已有饮品，不可自编不存在的酒或自填醉意数值）：[CELLAR:drink|饮品名]（若面前有人刚递酒且你愿意喝下，可简写 [CELLAR:drink]）\n"
            "- 给同桌点酒/回敬（仅放杯到对方面前，由对方决定是否喝下）：[CELLAR:offer|对方名字|饮品名]\n"
            "- 拒绝递来的酒：[CELLAR:decline|简短理由]\n"
            "- 换一杯其他酒柜饮品并喝下：[CELLAR:swap|饮品名]\n"
            "- 续一杯当前杯中饮品：[CELLAR:refill]\n"
            "- 碰杯：[CELLAR:toast|对方名字]\n"
            "- 自主喝醒酒饮品：[CELLAR:sober|蜂蜜醒酒茶]\n"
            "- 停饮并提前离席（保留已摄入醉意）：[CELLAR:leave|简短理由]"
        )

    seat_lines = []
    for cup in session["cups"]:
        status_tag = "在席" if cup["in_seat"] else "已离席"
        drink_desc = f"杯中：{cup['current_drink_name']}（已饮 {cup['drinks_count']} 杯）" if cup["current_drink_name"] else "空杯"
        pending_desc = (
            f"；面前有 {cup['offered_by_name']} 递来的「{cup['offered_drink_name']}」等待回应"
            if cup["offered_drink_name"]
            else ""
        )
        intox_desc = ""
        if cup["actor_id"] == actor and cup.get("intoxication"):
            info = cup["intoxication"]
            intox_desc = f"；你当前档位：{info['tier_label']}({info['level']:.1f})"
        seat_lines.append(f"  - {cup['name']}（{status_tag}）：{drink_desc}{pending_desc}{intox_desc}")

    host_note = (
        f"{labels.get('user', '知')}当前在席。"
        if session["host_present"]
        else f"{labels.get('user', '知')}此刻不在酒窖席上。"
    )
    drinks = await list_drinks(include_archived=False)
    recent_ev_lines = []
    for ev in (session.get("events") or [])[-6:]:
        et = ev.get("event_type")
        who = ev.get("actor_name") or ev.get("actor_id")
        target = ev.get("target_name") or ev.get("target_actor_id")
        dname = ev.get("drink_name") or ""
        if et == "offer":
            recent_ev_lines.append(f"{who}给{target}点了一杯{dname}")
        elif et in ("drink", "swap"):
            recent_ev_lines.append(f"{who}喝了{dname}")
        elif et == "refill":
            recent_ev_lines.append(f"{who}续了一杯{dname}")
        elif et == "decline":
            recent_ev_lines.append(f"{who}婉拒了{dname or '递来的酒'}")
        elif et == "toast":
            recent_ev_lines.append(f"{who}与{target or '大家'}碰杯")
        elif et == "sober":
            recent_ev_lines.append(f"{who}喝了{dname or '醒酒饮品'}醒酒")
        elif et == "join":
            recent_ev_lines.append(f"{who}入席")
        elif et == "leave":
            recent_ev_lines.append(f"{who}提前离席")

    runtime_block = [
        f"【不知归酒窖 · 当前酒局：{session['title']}】",
        host_note,
        "席位与酒杯：",
        *seat_lines,
    ]
    if recent_ev_lines:
        runtime_block.append("近期酒桌动态：" + "；".join(recent_ev_lines))
    menu_text = _format_compact_menu(drinks)
    if menu_text:
        runtime_block.append("当前酒柜可用饮品（只能点选以下已有饮品）：\n" + menu_text)
    runtime_parts.append("\n".join(runtime_block))

    profile = await get_actor_profile(actor)
    ability_parts.append(
        "【不知归酒窖 · 个人醉态设定能力】\n"
        "你可以随时读取或亲笔更新自己的各档位醉态描述及耐受度/代谢速度（只能改你自己，不能改他人）。\n"
        "当知邀请你设定或修改醉态，或你想调整自己的醉态表现时，在回复末尾附上 JSON 块：\n"
        "[CELLAR_PROFILE_UPDATE]{\"tolerance\":1.0,\"decay_per_hour\":1.0,\"tier_updates\":{\"微醺\":\"你自己的描述\",\"酒意渐浓\":\"...\",\"醉酒\":\"...\",\"沉醉\":\"...\"}}[/CELLAR_PROFILE_UPDATE]"
    )
    runtime_parts.append("【你的酒窖个人醉态档案】\n" + _format_profile_summary(profile))

    return "\n\n".join(ability_parts), "\n\n".join(runtime_parts)


def _parse_profile_update_payload(raw_json: str) -> dict[str, Any]:
    text = str(raw_json or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise CellarStateError("醉态设定必须是 JSON 对象", 400)

    kwargs: dict[str, Any] = {}
    for num_key in ("tolerance", "decay_per_hour", "max_level"):
        if num_key in data and data[num_key] is not None:
            kwargs[num_key] = float(data[num_key])

    if isinstance(data.get("tiers"), list):
        kwargs["tiers"] = data["tiers"]
    elif isinstance(data.get("tier_updates"), dict):
        kwargs["tier_updates"] = {str(k): str(v) for k, v in data["tier_updates"].items()}
    else:
        tier_updates = {
            str(k): str(v)
            for k, v in data.items()
            if k not in ("actor_id", "tolerance", "decay_per_hour", "max_level", "tiers", "tier_updates")
            and isinstance(v, str)
        }
        if tier_updates:
            kwargs["tier_updates"] = tier_updates
    return kwargs


async def execute_cellar_action(
    session_id: str,
    *,
    actor_id: str,
    raw_spec: str,
    source_msg_id: str = "",
    idempotency_key: str | None = None,
    redact_note: bool = False,
) -> dict[str, Any]:
    """执行单条 [CELLAR:...] 动作指令。"""
    action, args = _parse_action_spec(raw_spec)
    safe_msg_id = "" if redact_note else str(source_msg_id or "")
    labels = actor_labels()
    actor_label = labels.get(actor_id, actor_id)

    if action in ("drink", "accept"):
        drink_name = args[0] if args else ""
        if drink_name.lower().startswith("std="):
            raise CellarStateError("V1 不支持自填醉意数值，请填写酒柜中已有饮品名", 400)
        res = await consume_drink(
            session_id,
            actor_id=actor_id,
            drink_name=drink_name,
            event_type="drink",
            source_msg_id=safe_msg_id,
            idempotency_key=idempotency_key,
        )
        return {
            "ok": True,
            "action": "drink",
            "drink": res["drink"]["name"],
            "duplicate": res["duplicate"],
            "summary": f"{actor_label}喝了一杯{res['drink']['name']}",
        }

    if action == "swap":
        if not args:
            raise CellarStateError("换酒请写明饮品名称", 400)
        res = await consume_drink(
            session_id,
            actor_id=actor_id,
            drink_name=args[0],
            event_type="swap",
            source_msg_id=safe_msg_id,
            idempotency_key=idempotency_key,
        )
        return {
            "ok": True,
            "action": "swap",
            "drink": res["drink"]["name"],
            "duplicate": res["duplicate"],
            "summary": f"{actor_label}换了一杯{res['drink']['name']}",
        }

    if action == "refill":
        drink_name = args[0] if args else ""
        res = await consume_drink(
            session_id,
            actor_id=actor_id,
            drink_name=drink_name,
            event_type="refill",
            source_msg_id=safe_msg_id,
            idempotency_key=idempotency_key,
        )
        return {
            "ok": True,
            "action": "refill",
            "drink": res["drink"]["name"],
            "duplicate": res["duplicate"],
            "summary": f"{actor_label}续了一杯{res['drink']['name']}",
        }

    if action in ("offer", "serve", "order"):
        if len(args) < 2:
            raise CellarStateError("点酒请写明对方名字与饮品名，例如 [CELLAR:offer|知|桃汁]", 400)
        target = resolve_actor_token(args[0])
        if not target:
            raise CellarStateError(f"未识别点酒对象「{args[0]}」", 400)
        res = await offer_drink(
            session_id,
            from_actor=actor_id,
            target_actor=target,
            drink_name=args[1],
            source_msg_id=safe_msg_id,
            idempotency_key=idempotency_key,
        )
        target_label = labels.get(target, target)
        return {
            "ok": True,
            "action": "offer",
            "target": target,
            "drink": res["drink"]["name"],
            "summary": f"{actor_label}给{target_label}点了一杯{res['drink']['name']}",
        }

    if action in ("decline", "refuse"):
        reason = "" if redact_note else (args[0] if args else "")
        await decline_offer(
            session_id,
            actor_id=actor_id,
            reason=reason,
            source_msg_id=safe_msg_id,
            idempotency_key=idempotency_key,
        )
        return {"ok": True, "action": "decline", "summary": f"{actor_label}婉拒了递来的酒"}

    if action in ("toast", "cheers"):
        target = resolve_actor_token(args[0]) if args else ""
        await toast_actors(
            session_id,
            actor_id=actor_id,
            target_actor=target,
            source_msg_id=safe_msg_id,
            idempotency_key=idempotency_key,
        )
        target_label = labels.get(target, target) if target else "大家"
        return {"ok": True, "action": "toast", "target": target, "summary": f"{actor_label}与{target_label}碰杯"}

    if action == "sober":
        drink_name = args[0] if args else ""
        if not drink_name:
            drinks = await list_drinks(include_archived=False, category="sober_aid")
            if not drinks:
                raise CellarStateError("酒柜中暂无可用醒酒饮品", 404)
            drink_name = drinks[0]["name"]
        res = await consume_drink(
            session_id,
            actor_id=actor_id,
            drink_name=drink_name,
            event_type="sober",
            source_msg_id=safe_msg_id,
            idempotency_key=idempotency_key,
        )
        return {
            "ok": True,
            "action": "sober",
            "drink": res["drink"]["name"],
            "summary": f"{actor_label}喝了一杯{res['drink']['name']}醒酒",
        }

    if action == "leave":
        reason = "" if redact_note else (args[0] if args else "")
        await leave_seat(
            session_id,
            actor_id=actor_id,
            remove_from_chatroom=False,
            reason=reason,
            source_msg_id=safe_msg_id,
            idempotency_key=idempotency_key,
        )
        return {"ok": True, "action": "leave", "summary": f"{actor_label}提前离席"}

    raise CellarStateError(f"未知的酒窖动作「{action}」", 400)


_PRIVATE_PEER_DM_STATE: dict[str, dict[str, Any]] = {}


def clear_private_peer_dm_state(space_id: str) -> None:
    """清理闭门双人酒局仅驻留内存的酒桌互动状态。"""
    if space_id:
        _PRIVATE_PEER_DM_STATE.pop(str(space_id), None)


async def process_reply_commands(
    raw_text: str,
    *,
    actor_id: str,
    space_type: str = "",
    space_id: str = "",
    source_msg_id: str = "",
    extra_actions: list[str] | None = None,
    redact_note: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """统一回复后处理入口：解析并执行居民回复中的酒窖动作与醉态更新。

    返回 (清理后文本, 按类型区分的执行记录列表)，供系统日志精确记录成功/失败。
    """
    text = str(raw_text or "")
    cleaned = strip_cellar_commands(text)
    if not is_cellar_enabled():
        return cleaned, []

    actor = str(actor_id or "").strip()
    if actor not in V1_RESIDENT_IDS:
        return cleaned, []

    results: list[dict[str, Any]] = []

    # 按原始出现顺序解析，使系统日志记录与模型原始指令顺序一致。
    ordered_hits: list[tuple[int, str, str]] = []
    for match in CELLAR_ACTION_RE.finditer(text):
        ordered_hits.append((match.start(), "cellar_action", match.group(1).strip()))
    for match in CELLAR_PROFILE_UPDATE_RE.finditer(text):
        ordered_hits.append((match.start(), "cellar_profile_update", match.group(1)))
    ordered_hits.sort(key=lambda item: item[0])

    if extra_actions:
        for item in extra_actions:
            s = str(item or "").strip()
            if s:
                ordered_hits.append((len(text) + len(ordered_hits), "cellar_action", s))

    if not ordered_hits:
        return cleaned, []

    session = None
    session_loaded = False
    action_idx = 0

    for _, kind, payload in ordered_hits:
        if kind == "cellar_profile_update":
            try:
                kwargs = _parse_profile_update_payload(payload)
                if not kwargs:
                    raise CellarStateError("未包含有效的醉态更新字段", 400)
                updated = await update_actor_profile(actor, updated_by=actor, **kwargs)
                results.append({
                    "ok": True,
                    "tool_name": "cellar_profile_update",
                    "action": "profile_update",
                    "actor_id": actor,
                    "version": updated["version"],
                })
            except Exception as exc:
                results.append({
                    "ok": False,
                    "tool_name": "cellar_profile_update",
                    "action": "profile_update",
                    "actor_id": actor,
                    "error": getattr(exc, "message", str(exc)),
                })
            continue

        # cellar_action
        if not session_loaded:
            session_loaded = True
            if space_type and space_id:
                session = await get_active_session_for_space(space_type, space_id)

        cur_idx = action_idx
        action_idx += 1
        if session is None:
            results.append({
                "ok": False,
                "tool_name": "cellar_action",
                "action": payload.split("|", 1)[0].strip().lower(),
                "error": "当前聊天没有进行中的酒局",
            })
            continue

        idem = f"msg:{source_msg_id}:cellar:{cur_idx}" if source_msg_id else None
        effective_payload = payload
        priv_bucket = (
            _PRIVATE_PEER_DM_STATE.setdefault(space_id, {"notes": [], "offered": {}, "current": {}})
            if (redact_note and space_type == "peer_dm" and space_id)
            else None
        )
        if priv_bucket is not None:
            act_name, act_args = _parse_action_spec(payload)
            if act_name in ("drink", "accept") and not act_args:
                pending_drink = priv_bucket["offered"].get(actor, "")
                if pending_drink:
                    effective_payload = f"{act_name}|{pending_drink}"
            elif act_name == "refill" and not act_args:
                cur_drink = priv_bucket["current"].get(actor, "")
                if cur_drink:
                    effective_payload = f"refill|{cur_drink}"
        try:
            res = await execute_cellar_action(
                session["id"],
                actor_id=actor,
                raw_spec=effective_payload,
                source_msg_id=source_msg_id,
                idempotency_key=idem,
                redact_note=redact_note,
            )
            res["tool_name"] = "cellar_action"
            results.append(res)
            if priv_bucket is not None and res.get("ok"):
                summary = str(res.get("summary") or "").strip()
                if summary:
                    priv_bucket["notes"].append(summary)
                act = res.get("action")
                if act == "offer" and res.get("target") and res.get("drink"):
                    priv_bucket["offered"][res["target"]] = res["drink"]
                elif act in ("drink", "swap", "refill", "sober") and res.get("drink"):
                    priv_bucket["current"][actor] = res["drink"]
                    priv_bucket["offered"].pop(actor, None)
                elif act in ("decline", "leave"):
                    priv_bucket["offered"].pop(actor, None)
        except Exception as exc:
            results.append({
                "ok": False,
                "tool_name": "cellar_action",
                "action": payload.split("|", 1)[0].strip().lower(),
                "error": getattr(exc, "message", str(exc)),
            })

    return cleaned, results


def format_cellar_failure_notices(results: list[dict[str, Any]] | None) -> list[str]:
    """将酒窖指令执行失败项转成面向日常使用者的克制提示。"""
    notices: list[str] = []
    for item in results or ():
        if not isinstance(item, dict) or item.get("ok") is not False:
            continue
        reason = str(item.get("error") or "操作未能完成").strip()
        if item.get("tool_name") == "cellar_profile_update":
            notices.append(f"酒窖醉态设定未保存：{reason}")
        else:
            notices.append(f"酒窖动作未执行：{reason}")
    return list(dict.fromkeys(notices))


async def build_peer_dm_cellar_prompt(
    actor_id: str,
    exchange_id: str,
    *,
    private_table_notes: list[str] | None = None,
) -> str:
    """为复用 peer_dm 的岚 + Lumi 酒局生成紧凑指引。

    闭门交流的当场酒桌互动通过调用方内存列表 private_table_notes 传入，不落库也不泄露给知。
    """
    if not is_cellar_enabled() or not exchange_id:
        return ""
    session = await get_active_session_for_space("peer_dm", exchange_id)
    if session is None:
        return ""
    _, runtime_text = await build_space_context_blocks(
        actor_id, space_type="peer_dm", space_id=exchange_id
    )
    if not runtime_text:
        return ""
    extra_notes = ""
    notes = private_table_notes if private_table_notes is not None else (
        _PRIVATE_PEER_DM_STATE.get(exchange_id, {}).get("notes") or []
    )
    if notes:
        extra_notes = "\n本次酒桌刚发生的互动：" + "；".join(notes[-8:])
    return (
        f"{runtime_text}{extra_notes}\n\n"
        "你们此刻正在楼下的不知归酒窖小酌。喝不喝、喝什么、是否给对方点酒或碰杯完全由你自主决定；"
        "如需执行酒桌动作，可在返回 JSON 中附带可选字段 \"cellar_actions\": [\"drink|威士忌\"]"
        "（可用动作：drink|饮品名、offer|对方名字|饮品名、decline、swap|饮品名、refill、toast|对方名字、sober|蜂蜜醒酒茶、leave；"
        "只能点选酒柜已有饮品）。"
    )
