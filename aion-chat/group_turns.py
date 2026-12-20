"""群聊谁接话：只从当前可发言的成员里选，点名优先；没点名时最多两位按房内顺序轮换；
全员互聊单独限轮。原两人同房时仍走原有的回复顺序，不经过这里。"""
from __future__ import annotations

UNMENTIONED_LIMIT = 2
AI_CHAT_MAX_ROUNDS = 4
# 轮换起点只在本进程内记着；重启后从房内第一位重新开始，不影响谁能发言。
_rotation: dict[str, int] = {}


def _rotated(room_id: str, speakers) -> tuple[str, ...]:
    speakers = tuple(speakers)
    if not speakers:
        return ()
    start = _rotation.get(room_id, 0) % len(speakers)
    _rotation[room_id] = start + 1
    return speakers[start:] + speakers[:start]


def unmentioned(room_id: str, speakers) -> tuple[str, ...]:
    """没点名：这一轮最多两位，起点每轮顺延一位。"""
    return _rotated(room_id, speakers)[:UNMENTIONED_LIMIT]


def ai_chat_order(room_id: str, speakers) -> tuple[str, ...]:
    """互聊的一轮：每位可发言成员各说一次，起点每轮顺延一位。"""
    return _rotated(room_id, speakers)


def ai_chat_rounds(requested) -> int:
    try:
        rounds = int(requested or 1)
    except (TypeError, ValueError):
        rounds = 1
    return max(1, min(rounds, AI_CHAT_MAX_ROUNDS))


def reset(room_id: str | None = None) -> None:
    if room_id is None:
        _rotation.clear()
    else:
        _rotation.pop(room_id, None)
