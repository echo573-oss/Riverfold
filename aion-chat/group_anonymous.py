"""群聊匿名模式：覆盖知本人与全部在场居民的稳定匿名代号、上下文防泄露掩码与揭晓流程。

核心原则：
1. 数据库 chatroom_messages.sender 始终保存真实参与者 ID，不改变消息归属、权限或记忆归属。
2. 匿名会话由房间配置中的 (active, session_id, started_seq, aliases) 唯一定义；
   开启时随机打乱全部当前成员（含 "user"）分配代号，同次匿名内稳定不变，新加入成员补配未用代号。
3. 匿名期间：模型上下文与前端投影均隐藏真实姓名、头像、模型标识与“用户”特殊标签，
   同时保留居民自身人格与独立记忆；结束匿名后揭晓对照并恢复真实身份展示。
"""
from __future__ import annotations

import secrets
import time
import uuid
from typing import Any

import group_room_options as opts
import residents

_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _alias_at(index: int) -> str:
    n = int(index)
    if n < len(_ALPHABET):
        return f"匿名{_ALPHABET[n]}"
    first = (n // len(_ALPHABET)) - 1
    second = n % len(_ALPHABET)
    return f"匿名{_ALPHABET[first % len(_ALPHABET)]}{_ALPHABET[second]}"


def _next_unused_alias(existing: dict[str, str]) -> str:
    used = set(existing.values())
    idx = 0
    while True:
        candidate = _alias_at(idx)
        if candidate not in used:
            return candidate
        idx += 1


def get_active_session(room_id: str) -> dict[str, Any] | None:
    room_opt = opts.get_room_options(room_id)
    anon = room_opt.get("anonymous")
    if isinstance(anon, dict) and anon.get("active"):
        return anon
    return None


def start_anonymous(
    room_id: str,
    participant_ids: tuple[str, ...] | list[str],
    current_max_seq: int,
) -> dict[str, Any]:
    """开启匿名讨论：随机打乱包含知本人在内的全部当前成员并分配稳定代号。"""
    unique_ids = list(dict.fromkeys(str(pid).strip() for pid in participant_ids if str(pid).strip()))
    if "user" not in unique_ids:
        unique_ids.insert(0, "user")
    if len(unique_ids) < 2:
        raise ValueError("匿名模式至少需要你和一位在场居民")

    def _mutate(entry: dict[str, Any]) -> dict[str, Any]:
        current = entry.get("anonymous")
        if isinstance(current, dict) and current.get("active"):
            aliases = dict(current.get("aliases") or {})
            for pid in unique_ids:
                if pid not in aliases:
                    aliases[pid] = _next_unused_alias(aliases)
            current["aliases"] = aliases
            entry["anonymous"] = current
            return entry

        shuffled = list(unique_ids)
        secrets.SystemRandom().shuffle(shuffled)
        aliases = {pid: _alias_at(i) for i, pid in enumerate(shuffled)}
        entry["anonymous"] = {
            "active": True,
            "session_id": uuid.uuid4().hex[:12],
            "started_seq": max(0, int(current_max_seq)) + 1,
            "started_at": time.time(),
            "aliases": aliases,
        }
        return entry

    updated = opts.mutate_room_options(room_id, _mutate)
    return updated["anonymous"]


def ensure_member_alias(room_id: str, member_id: str) -> str | None:
    """匿名进行中若有新成员加入，为其补配未使用的匿名代号，不改动已有代号。"""
    mid = str(member_id or "").strip()
    if not mid:
        return None
    assigned: list[str | None] = [None]

    def _mutate(entry: dict[str, Any]) -> dict[str, Any]:
        current = entry.get("anonymous")
        if not isinstance(current, dict) or not current.get("active"):
            return entry
        aliases = dict(current.get("aliases") or {})
        if mid not in aliases:
            aliases[mid] = _next_unused_alias(aliases)
            current["aliases"] = aliases
            entry["anonymous"] = current
        assigned[0] = aliases[mid]
        return entry

    opts.mutate_room_options(room_id, _mutate)
    return assigned[0]


def reveal_anonymous(room_id: str, current_max_seq: int) -> dict[str, Any]:
    """结束匿名模式并归档本场代号对照，供前端揭晓真实身份。"""
    revealed: list[dict[str, Any]] = []

    def _mutate(entry: dict[str, Any]) -> dict[str, Any]:
        current = entry.get("anonymous")
        if not isinstance(current, dict) or not current.get("active"):
            raise ValueError("当前群聊未开启匿名模式")
        started_seq = max(0, int(current.get("started_seq") or 0))
        ended_seq = max(started_seq, int(current_max_seq or 0))
        record = {
            "session_id": str(current.get("session_id") or ""),
            "started_seq": started_seq,
            "ended_seq": ended_seq,
            "revealed_at": time.time(),
            "aliases": dict(current.get("aliases") or {}),
        }
        history = list(entry.get("anonymous_history") or [])
        history.append(record)
        entry["anonymous_history"] = history[-opts.MAX_ANONYMOUS_HISTORY:]
        entry["anonymous"] = None
        revealed.append(record)
        return entry

    opts.mutate_room_options(room_id, _mutate)
    return revealed[0]


def _in_active_window(anon: dict[str, Any], seq: Any, created_at: Any) -> bool:
    """消息是否落在当前未揭晓的匿名区间：有 seq 按 seq 判；刚写入、还没回读 seq 的实时消息按写入时间判。"""
    if seq is not None:
        try:
            return int(seq) >= int(anon.get("started_seq") or 0)
        except (TypeError, ValueError):
            pass
    started_at = float(anon.get("started_at") or 0.0)
    if created_at is not None and started_at > 0:
        try:
            return float(created_at) >= started_at
        except (TypeError, ValueError):
            pass
    # 无从判断时按匿名处理，宁可多遮一条也不在盲测期间露出真实身份。
    return True


def alias_for_seq(
    room_options: dict[str, Any] | None,
    sender: str,
    seq: int | None,
    created_at: float | None = None,
) -> str | None:
    """若该条消息处于当前未揭晓的匿名区间，返回其匿名代号；否则返回 None。"""
    if not isinstance(room_options, dict) or sender == "system":
        return None
    anon = room_options.get("anonymous")
    if not isinstance(anon, dict) or not anon.get("active"):
        return None
    if seq is None and created_at is None:
        return None
    if not _in_active_window(anon, seq, created_at):
        return None
    aliases = anon.get("aliases") or {}
    return str(aliases.get(sender) or "匿名成员")


def revealed_alias_for_seq(
    room_options: dict[str, Any] | None,
    sender: str,
    seq: int | None,
) -> str | None:
    """若该条消息属于已揭晓的历史匿名场次，返回其当时的匿名代号（用于界面轻标示）。"""
    if not isinstance(room_options, dict) or sender == "system" or seq is None:
        return None
    val = int(seq)
    for rec in reversed(room_options.get("anonymous_history") or []):
        if int(rec.get("started_seq") or 0) <= val <= int(rec.get("ended_seq") or 0):
            alias = (rec.get("aliases") or {}).get(sender)
            if alias:
                return str(alias)
    return None


def mask_message_for_client(
    msg: dict[str, Any],
    room_options: dict[str, Any] | None,
) -> dict[str, Any]:
    """生成前端可见的消息投影：匿名未揭晓期间隐藏其他参与者的真实身份，数据库底层不变。"""
    out = dict(msg)
    sender = str(out.get("sender") or "")
    seq = out.get("seq")
    active_alias = alias_for_seq(room_options, sender, seq, out.get("created_at"))
    if active_alias:
        out["anonymous"] = True
        out["anonymous_alias"] = active_alias
        if sender != "user":
            # 非用户消息在前端掩码为匿名占位，防止在盲测期间通过 sender/头像/模型/提醒署名泄漏身份。
            masked_sender = f"anon:{active_alias}"
            out["sender"] = masked_sender
            out["anonymous_masked"] = True
            if "sender_name" in out:
                out["sender_name"] = active_alias
            atts = out.get("attachments")
            if isinstance(atts, list):
                out["attachments"] = [
                    {**a, "sender": masked_sender} if isinstance(a, dict) and "sender" in a else a
                    for a in atts
                ]
        return out
    past_alias = revealed_alias_for_seq(room_options, sender, seq)
    if past_alias:
        out["revealed_anonymous_alias"] = past_alias
    return out


_ROOM_MESSAGE_EVENTS = ("chatroom_msg_created", "chatroom_msg_updated")


def mask_outbound_event(event: Any) -> Any:
    """WebSocket 实时帧与 /api/sync/changes 补读的统一出口：匿名未揭晓房间的消息事件换成匿名投影。

    只处理聊天室消息的新建/更新事件，其余事件原样返回；不修改传入对象（库里与补读日志仍存真实署名）。
    """
    if not isinstance(event, dict) or event.get("type") not in _ROOM_MESSAGE_EVENTS:
        return event
    data = event.get("data")
    if not isinstance(data, dict):
        return event
    room_id = str(data.get("room_id") or "").strip()
    if not room_id:
        return event
    room_options = opts.get_room_options(room_id)
    anon = room_options.get("anonymous")
    if not isinstance(anon, dict) or not anon.get("active"):
        return event
    masked = mask_message_for_client(data, room_options)
    return {**event, "data": masked}


def public_anonymous_state(
    room_options: dict[str, Any] | None,
    participant_ids: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any] | None:
    """返回前端展示用的匿名状态：不暴露他人真实 ID 到代号的映射（盲测友好），只给本人代号与在场代号列表。"""
    if not isinstance(room_options, dict):
        return None
    anon = room_options.get("anonymous")
    if not isinstance(anon, dict) or not anon.get("active"):
        return None
    aliases = dict(anon.get("aliases") or {})
    if participant_ids is not None:
        visible_aliases = sorted(
            str(aliases[pid]) for pid in participant_ids if pid in aliases
        )
    else:
        visible_aliases = sorted(set(str(v) for v in aliases.values()))
    return {
        "active": True,
        "session_id": str(anon.get("session_id") or ""),
        "started_seq": int(anon.get("started_seq") or 0),
        "started_at": float(anon.get("started_at") or 0.0),
        "self_alias": str(aliases.get("user") or ""),
        "participant_aliases": visible_aliases,
    }


def anonymous_group_note(
    actor: str,
    participant_ids: tuple[str, ...] | list[str],
    aliases: dict[str, str],
) -> str:
    """构建零身份泄露的匿名群聊系统说明：按代号字典序排列，绝不按成员表顺序暴露用户位置。"""
    present = list(dict.fromkeys(str(pid) for pid in participant_ids if str(pid)))
    if "user" not in present:
        present.append("user")
    if actor not in present:
        present.append(actor)
    my_alias = str(aliases.get(actor) or "匿名成员")
    all_aliases = sorted({str(aliases.get(pid) or "匿名成员") for pid in present})
    others = [a for a in all_aliases if a != my_alias]
    others_text = "、".join(others) if others else "其他匿名参与者"
    return (
        "[群聊说明 - 匿名讨论]\n"
        f"当前群聊正在进行匿名讨论，共有 {len(all_aliases)} 位参与者，代号分别为：{'、'.join(all_aliases)}。\n"
        f"你在这场匿名讨论中的代号是「{my_alias}」；其他参与者的代号为：{others_text}。\n"
        "重要规则：所有参与者（包括人类参与者与其他 AI 居民）都以匿名代号发言，系统不会告诉你其他代号分别对应谁。\n"
        "请保留你自己的性格、独立思考和表达习惯，自然地阅读、认同、补充、质疑或反驳其他匿名参与者的观点；"
        "凭语言风格或观点猜测谁是谁属于正常互动，但不要假装系统告诉了你答案。\n"
        "回复时直接说话即可，不需要在开头加代号前缀。"
    )


def resolve_alias_mentions(
    text: str,
    aliases: dict[str, str],
    speakers: tuple[str, ...] | list[str],
) -> list[str]:
    """匿名模式下仅按 @匿名X 解析点名，绝不按真实姓名路由（避免通过响应者反推真实身份）。"""
    if not text or "@" not in text:
        return []
    speaker_set = set(speakers)
    alias_to_actor = {
        str(alias): pid
        for pid, alias in aliases.items()
        if pid in speaker_set and str(alias).strip()
    }
    if not alias_to_actor:
        return []
    hits: list[tuple[int, str]] = []
    lowered = text.casefold()
    for alias, pid in alias_to_actor.items():
        token = f"@{alias}".casefold()
        pos = lowered.find(token)
        if pos != -1:
            hits.append((pos, pid))
    hits.sort(key=lambda item: item[0])
    seen: list[str] = []
    for _, pid in hits:
        if pid not in seen:
            seen.append(pid)
    return seen


def format_reveal_summary(aliases: dict[str, str], labels: dict[str, str]) -> str:
    """格式化揭晓后的系统提示文本。"""
    items = sorted(aliases.items(), key=lambda kv: str(kv[1]))
    parts = []
    for pid, alias in items:
        name = labels.get(pid)
        if not name:
            try:
                name = residents.display_name(pid)
            except Exception:
                name = pid
        parts.append(f"{alias} = {name}")
    return "🎭 匿名讨论已揭晓：" + " · ".join(parts)
