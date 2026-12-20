"""旧房型的唯一成员规则及查询投影；不把载体、系统消息或显示名当作居民。"""
from residents import (COMPANION, LEGACY_IDS, PRIMARY, IdentityError,
                       require_actor)

PRIVATE_MEMBERS = ("user", PRIMARY)
CONTEXT_LIMIT = 50
PRIVATE_HISTORY = "m.role IN ('user','assistant','system')"
GROUP, DIRECT = "group", "connor_1v1"


def members(room_type: str) -> tuple[str, ...]:
    if room_type == GROUP:
        return ("user", *LEGACY_IDS)
    if room_type == DIRECT:
        return ("user", COMPANION)
    raise IdentityError()


def require_member(room_type: str, sender: str) -> str:
    if sender != "user":
        require_actor(sender)
    if sender not in members(room_type):
        raise IdentityError()
    return sender


def require_writer(room_type: str, sender: str) -> None:
    if sender == "system":
        members(room_type)
    else:
        require_member(room_type, sender)


async def check_room(db, room_id: str, sender: str, *, expected: str | None = None) -> str:
    row = await (await db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
    if not row or (expected is not None and row[0] != expected):
        raise IdentityError()
    require_writer(row[0], sender)
    return row[0]


async def check_history(db, room_id: str, room_type: str, *, recent_only: bool = False) -> None:
    """普通发言核对即将加载的上下文；改发、重生可能删除长历史，须在写事务内检查全房。"""
    sql = "SELECT sender FROM chatroom_messages WHERE room_id=?"
    if recent_only:
        sql += f" ORDER BY created_at DESC LIMIT {CONTEXT_LIMIT}"
    for row in await (await db.execute(f"SELECT DISTINCT sender FROM ({sql})", (room_id,))).fetchall():
        require_writer(room_type, row[0])


def history_filter(actor: str, room_type: str | None = None) -> str:
    """仅用本模块的可信常量生成 m/r 查询条件；消息作者和读者必须同时在场。"""
    require_actor(actor)
    branches = []
    for kind in (GROUP, DIRECT):
        audience = members(kind)
        if actor in audience and room_type in (None, kind):
            senders = ", ".join(repr(value) for value in (*audience, "system"))
            branches.append(f"(r.type='{kind}' AND m.sender IN ({senders}))")
    if not branches:
        raise IdentityError()
    return "(" + " OR ".join(branches) + ")"


def source_filter(actor: str) -> str:
    """精确 ID 和时间段溯源使用相同的作者、房型和读取者限制。"""
    return ("EXISTS (SELECT 1 FROM chatroom_rooms r WHERE r.id=m.room_id AND "
            + history_filter(actor) + ")")


class TransferError(IdentityError):
    """收款人无法确认，不等于发言者失去发言权限。"""


def transfer_recipient(name: str, names, room_type: str, *, sender: str = "user") -> str:
    """用户只能转给本房居民，居民只能转给用户；指定名字必须在房内唯一。"""
    require_member(room_type, sender)
    audience = members(room_type)
    allowed = audience[1:] if sender == "user" else ("user",)
    candidates = allowed
    if name:
        label = name.strip().casefold()
        if not label:
            raise TransferError("请在转账窗口选择收款人。")
        candidates = [key for key, display in zip(("user", *LEGACY_IDS), names, strict=True)
                      if key in audience and display.strip().casefold() == label]
    if not name and len(allowed) > 1:
        raise TransferError("群聊转账需要指定收款人，请从转账窗口选择。")
    if len(candidates) > 1:
        raise TransferError("有成员同名，无法确认收款人，请先区分名字。")
    if not candidates or candidates[0] not in allowed:
        raise TransferError("收款人不在当前聊天的可选范围内，请重新选择。")
    return require_member(room_type, candidates[0])
