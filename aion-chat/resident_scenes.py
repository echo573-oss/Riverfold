"""旧房型的唯一成员规则及查询投影；不把载体、系统消息或显示名当作居民。"""
from residents import (COMPANION, LEGACY_IDS, PRIMARY, IdentityError,
                       legacy_directory, require_actor)

PRIVATE_MEMBERS = ("user", PRIMARY)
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


def transfer_recipient(name: str, names, room_type: str) -> str:
    """仅在本房唯一匹配时翻译旧文本转账；无收款人的旧格式只适用于单聊。"""
    directory = legacy_directory(names)
    candidates = [key for key in members(room_type) if key != "user"]
    if name:
        candidates = [key for key in candidates if directory.history(key).name == name]
    if len(candidates) != 1 or name == names[0]:
        raise IdentityError()
    return require_member(room_type, directory.require(candidates[0]))
