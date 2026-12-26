"""聊天室成员的唯一权威：成员表按全局消息序号记录每位成员的在场区间。

房型只决定场景形态（群聊 / 单聊），不再推导成员：单聊房里是哪位居民也只看成员表
（direct_partner）。成员缺失、半套、未登记或与场景形态不符一律拒绝，不回落旧规则；
旧房型的默认成员只在建房与版本迁移时写入（见 scene_migration）。消息作者、读者都
必须在该消息序号落在自己的在场区间内。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

import residents
from residents import COMPANION, IdentityError, require_actor

PRIVATE_MEMBERS = ("user", residents.PRIMARY)
CONTEXT_LIMIT = 50
PRIVATE_HISTORY = "m.role IN ('user','assistant','system')"
# 单聊房型的存储值沿用旧名 connor_1v1（兼容边界，不改名）；房里是哪位居民只看成员表。
GROUP, DIRECT = "group", "connor_1v1"
KINDS = (GROUP, DIRECT)
OWNER = "user"
# 第一次写出偏离旧房型默认名单的成员时，库的最低读者提升到这一结构版本。
MEMBER_CHANGE_READER = 4
# 只有登记过的稳定 ID 才能内联进查询条件：旧槽位是小写字母，新居民是规范 UUID。
_SAFE_ID = re.compile(r"[a-z]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class RosterChanged(IdentityError):
    """生成期间成员变了：旧输出作废，不落库。"""

    def __init__(self, message="成员已变化，这次回复没有保存"):
        super().__init__(message)


@dataclass(frozen=True)
class Stint:
    """一段在场区间：joined_seq 起（含）到 left_seq 止（不含）；left_seq 为空表示仍在房内。"""
    member: str
    position: int
    joined_seq: int
    left_seq: int | None = None
    persona: str = ""
    model: str = ""
    updated_at: float = 0

    @property
    def current(self) -> bool:
        return self.left_seq is None

    def covers(self, seq) -> bool:
        return (isinstance(seq, int) and seq >= self.joined_seq
                and (self.left_seq is None or seq < self.left_seq))


@dataclass(frozen=True)
class Roster:
    room_id: str
    kind: str
    version: int
    stints: tuple[Stint, ...]

    @property
    def current(self) -> tuple[Stint, ...]:
        return tuple(sorted((s for s in self.stints if s.current), key=lambda s: (s.position, s.member)))

    @property
    def ids(self) -> tuple[str, ...]:
        """当前成员，主人在前，其余按房内顺序。"""
        return tuple(s.member for s in self.current)

    @property
    def speakers(self) -> tuple[str, ...]:
        """当前在房且仍在住、可以发言的居民，按房内顺序。"""
        result = []
        for stint in self.current:
            if stint.member == OWNER:
                continue
            try:
                residents.DIRECTORY.require(stint.member)
            except IdentityError:
                continue
            result.append(stint.member)
        return tuple(result)

    def stint(self, member: str) -> Stint:
        for stint in self.current:
            if stint.member == member:
                return stint
        raise IdentityError()

    def require(self, member: str) -> str:
        """现在能以该身份在本房写入：主人，或仍在住且当前在场的居民。"""
        if member != OWNER:
            residents.DIRECTORY.require(member)
        self.stint(member)
        return member

    def present(self, member: str, seq) -> bool:
        return any(s.member == member and s.covers(seq) for s in self.stints)

    def require_author(self, sender: str, seq) -> str:
        """历史消息的作者在写下它时必须在场；停用的居民仍按原身份署名。"""
        if sender == "system":
            return sender
        if sender != OWNER:
            residents.DIRECTORY.history(sender)
        if not self.present(sender, seq):
            raise IdentityError()
        return sender

    def visible(self, reader: str, message: dict) -> bool:
        seq = message.get("seq")
        return self.present(reader, seq) and (
            message.get("sender") == "system" or self.present(message.get("sender"), seq))


def _check_shape(current: Roster) -> Roster:
    owner = [s for s in current.stints if s.member == OWNER]
    if len(owner) != 1 or not owner[0].current or owner[0].joined_seq != 0:
        raise IdentityError()
    for stint in current.stints:
        if stint.member != OWNER:
            residents.DIRECTORY.history(stint.member)
    if current.kind == DIRECT:
        # 单聊房只有主人和一位居民（原第二槽或新居民），建房后成员不变（join/leave 只接受群聊）。
        # 原主槽的私聊在主私聊里，不借房型开单聊。
        members = {s.member for s in current.stints}
        order = [s.member for s in current.current]
        if len(order) != 2 or order[0] != OWNER or members != set(order) or order[1] == residents.PRIMARY:
            raise IdentityError()
    return current


def direct_partner(current: Roster) -> str:
    """单聊房里的那位居民。房型只说明这是单聊，是谁以成员表为准（形态已由 roster 核过）。"""
    if current.kind != DIRECT:
        raise IdentityError()
    return current.ids[1]


async def roster(db, room_id: str) -> Roster:
    row = await (await db.execute(
        "SELECT type, member_version FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
    if not row or row[0] not in KINDS:
        raise IdentityError()
    rows = await (await db.execute(
        "SELECT member_id, position, joined_seq, left_seq, persona, model, updated_at "
        "FROM chatroom_members WHERE room_id=?", (room_id,))).fetchall()
    stints = tuple(Stint(r[0], int(r[1]), int(r[2]), None if r[3] is None else int(r[3]),
                         r[4] or "", r[5] or "", r[6]) for r in rows)
    return _check_shape(Roster(room_id, row[0], int(row[1] or 0), stints))


async def check_room(db, room_id: str, sender: str, *, expected: str | None = None,
                     version: int | None = None) -> str:
    """写入前在调用方事务里核对：房间与场景形态、写入者当前在场；给了 version 时成员不得在期间变化。"""
    current = await roster(db, room_id)
    if expected is not None and current.kind != expected:
        raise IdentityError()
    if sender != "system":
        current.require(sender)
    if version is not None and current.version != version:
        raise RosterChanged()
    return current.kind


async def check_history(db, room_id: str, *, recent_only: bool = False) -> Roster:
    """普通发言核对即将加载的上下文；改发、重生可能删除长历史，须在写事务内检查全房。"""
    current = await roster(db, room_id)
    sql = "SELECT sender, seq FROM chatroom_messages WHERE room_id=?"
    if recent_only:
        sql += f" ORDER BY created_at DESC LIMIT {CONTEXT_LIMIT}"
    for sender, seq in await (await db.execute(sql, (room_id,))).fetchall():
        current.require_author(sender, seq)
    return current


async def unattributed_messages(db) -> int:
    """聊天室里作者在写下时不在场的消息条数（系统事件除外）；用于导出与迁移核对。"""
    row = await (await db.execute(
        "SELECT COUNT(*) FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
        f"WHERE r.type IN ({','.join(repr(k) for k in KINDS)}) AND m.sender != 'system' "
        f"AND NOT {_present_sql('sa', 'm.sender')}")).fetchone()
    return int(row[0])


def require_known_author(sender: str) -> str:
    """按游标推进的整理读到未登记作者时整批中止：既不越权读入，也不跳过它推进锚点。"""
    if sender not in (OWNER, "system"):
        residents.DIRECTORY.history(sender)
    return sender


def _reader(actor: str) -> str:
    residents.DIRECTORY.require(actor)
    if not isinstance(actor, str) or not _SAFE_ID.fullmatch(actor):
        raise IdentityError()
    return actor


def _present_sql(alias: str, member_sql: str) -> str:
    return (f"EXISTS (SELECT 1 FROM chatroom_members {alias} WHERE {alias}.room_id=m.room_id "
            f"AND {alias}.member_id={member_sql} AND m.seq>={alias}.joined_seq "
            f"AND ({alias}.left_seq IS NULL OR m.seq<{alias}.left_seq))")


def history_filter(actor: str, room_type: str | None = None) -> str:
    """生成 m/r 查询条件：读者在消息序号所在区间在场，作者写下时也在场。"""
    reader = _reader(actor)
    kinds = KINDS if room_type is None else (room_type,)
    if any(kind not in KINDS for kind in kinds):
        raise IdentityError()
    kind_sql = ",".join(f"'{kind}'" for kind in kinds)
    return (f"(r.type IN ({kind_sql}) AND {_present_sql('sv', repr(reader))} "
            f"AND (m.sender='system' OR {_present_sql('sa', 'm.sender')}))")


def source_filter(actor: str) -> str:
    """精确 ID 和时间段溯源使用相同的作者、房型和读取者限制。"""
    return ("EXISTS (SELECT 1 FROM chatroom_rooms r WHERE r.id=m.room_id AND "
            + history_filter(actor) + ")")


def destination_filter(reader: str) -> str:
    """把别的房间的历史带进目的房时：目的房现有成员（主人与读者本人除外）当时都在场才带。

    本房历史仍按读者规则读，不受此限。生成 m 别名的条件，需按顺序绑定两次目的房 ID。
    """
    reader = _reader(reader)
    return ("(m.room_id=? OR NOT EXISTS (SELECT 1 FROM chatroom_members dm WHERE dm.room_id=? "
            f"AND dm.left_seq IS NULL AND dm.member_id NOT IN ('{OWNER}', {reader!r}) "
            "AND NOT EXISTS (SELECT 1 FROM chatroom_members ds WHERE ds.room_id=m.room_id "
            "AND ds.member_id=dm.member_id AND m.seq>=ds.joined_seq "
            "AND (ds.left_seq IS NULL OR m.seq<ds.left_seq))))")


# 只有主人与原两人的房间沿用原获准共享范围；其余组合都是扩员场景。
SCENE_BASE = (OWNER, *residents.LEGACY_IDS)


async def expanded(db, room_id: str) -> bool:
    """房里现有主人与原两人之外的成员（含停用但未离开的）。

    成员表还没建的旧库没有任何成员行，谈不上扩员；它的读写会在成员核对时拒绝。
    """
    if not await has_members(db):
        return False
    marks = ",".join("?" for _ in SCENE_BASE)
    row = await (await db.execute(
        f"SELECT 1 FROM chatroom_members WHERE room_id=? AND left_seq IS NULL AND member_id NOT IN ({marks}) LIMIT 1",
        (room_id, *SCENE_BASE))).fetchone()
    return row is not None


async def has_members(db) -> bool:
    return await (await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatroom_members'")).fetchone() is not None


_BASE_SQL = ",".join(f"'{key}'" for key in SCENE_BASE)


def present_sql(member: str) -> str:
    """m 别名的消息写下时该居民在本房在场（SQL 布尔表达式）。"""
    return _present_sql("pm", repr(_reader(member)))


def outsider_present_sql() -> str:
    """m 别名的消息写下时，本房有主人与原两人之外的成员在场。"""
    return (f"EXISTS (SELECT 1 FROM chatroom_members po WHERE po.room_id=m.room_id AND po.member_id NOT IN ({_BASE_SQL}) "
            "AND m.seq>=po.joined_seq AND (po.left_seq IS NULL OR m.seq<po.left_seq))")


def direct_room_sql(actor: str) -> str:
    """r 别名的房间是这位居民的单聊：单聊房型，且本人是当前成员（单聊房建房后成员不变）。

    按房型挑“某人的单聊房”时一律经由这里，不再把单聊房型当成原第二槽。
    """
    member = _reader(actor)
    if member == residents.PRIMARY:
        raise IdentityError()
    return (f"(r.type='{DIRECT}' AND EXISTS (SELECT 1 FROM chatroom_members dm WHERE dm.room_id=r.id "
            f"AND dm.member_id={member!r} AND dm.left_seq IS NULL))")


async def direct_room_filter(db, actor: str) -> str:
    """同 direct_room_sql；成员表还没建的旧库里单聊房都属于原第二槽（旧规则）。"""
    if await has_members(db):
        return direct_room_sql(actor)
    return f"r.type='{DIRECT}'" if actor == COMPANION else "0"


async def owns_direct(db, room_id: str, actor: str) -> bool:
    """这个房间是这位居民自己的单聊（同 direct_room_filter）；原主槽的私聊在主私聊里，没有单聊房。"""
    if actor == residents.PRIMARY:
        return False
    mine = await direct_room_filter(db, actor)
    return await (await db.execute(
        f"SELECT 1 FROM chatroom_rooms r WHERE r.id=? AND {mine}", (room_id,))).fetchone() is not None


# 生活功能（主动联系、日程、相机、位置、牌局战报、购物回执、厨房、串门、愿望）可以署名的写入者。
LIFE_SENDERS = (OWNER, "system", *residents.LEGACY_IDS)


class ExpandedRoom(IdentityError):
    """房里有主人与原两人之外的成员：生活功能不写进去，调用方可以改投本人的私密窗口。"""


def life_room_sql(*actors: str) -> str:
    """r 别名的房间能接生活功能：没有主人与原两人之外的当前成员；给出的原两人现在都在场。

    不给居民时（系统卡片、主人发出的愿望）只要求没有其他居民。
    """
    if any(actor not in residents.LEGACY_IDS for actor in actors):
        raise IdentityError()
    parts = [f"EXISTS (SELECT 1 FROM chatroom_members lm WHERE lm.room_id=r.id AND lm.member_id={actor!r} "
             "AND lm.left_seq IS NULL)" for actor in actors]
    parts.append("NOT EXISTS (SELECT 1 FROM chatroom_members lx WHERE lx.room_id=r.id "
                 f"AND lx.left_seq IS NULL AND lx.member_id NOT IN ({_BASE_SQL}))")
    return "(" + " AND ".join(parts) + ")"


async def life_room_filter(db, *actors: str) -> str:
    """同 life_room_sql；成员表还没建的旧库谈不上扩员，不加限制。"""
    sql = life_room_sql(*actors)
    return sql if await has_members(db) else "1=1"


async def life_room(db, room_id: str, sender: str) -> bool:
    if sender in LIFE_SENDERS and not await has_members(db):
        return True
    try:
        await require_life_room(db, room_id, sender)
    except IdentityError:
        return False
    return True


async def require_life_room(db, room_id: str, sender: str) -> str:
    """生活功能的消息只落到没有其他居民的房间；署名的原两人之一本人还要在场。

    写入方须在自己的写事务里、紧挨着写入调用它（先 BEGIN IMMEDIATE），生成期间有人加入也在这里拦下；
    扩员房只接群聊发言。本人已离开（撤权）抛 IdentityError，房里有其他居民抛其子类 ExpandedRoom。
    """
    if sender not in LIFE_SENDERS:
        raise IdentityError()
    current = await roster(db, room_id)
    if sender != "system":
        current.require(sender)
    # 与 expanded 同一口径：当前成员（含停用但未离开的）只能是主人与原两人。
    if any(member not in SCENE_BASE for member in current.ids):
        raise ExpandedRoom()
    return current.kind


async def _boundary(db) -> int:
    """下一条消息将取得的序号：加入从它起可见，离开从它起不可见。"""
    row = await (await db.execute("SELECT value FROM chatroom_message_seq WHERE id = 1")).fetchone()
    if row is None:
        raise IdentityError()
    return int(row[0]) + 1


async def _changed(db, room_id: str) -> None:
    import schema_meta
    await db.execute("UPDATE chatroom_rooms SET member_version = member_version + 1 WHERE id=?", (room_id,))
    # 从此刻起成员偏离旧房型的默认名单，旧版本代码不得再打开这份库。
    await schema_meta.raise_min_reader(db, MEMBER_CHANGE_READER)


async def join(db, room_id: str, member: str, *, model: str = "", persona: str = "") -> Roster:
    """在调用方写事务内加入群聊：从下一条消息起可见，不补看加入前或离开期间的历史。"""
    current = await roster(db, room_id)
    if current.kind != GROUP or member == OWNER or member in current.ids:
        raise IdentityError()
    residents.DIRECTORY.require(member)
    _reader(member)
    boundary = await _boundary(db)
    previous = max((s for s in current.stints if s.member == member), key=lambda s: s.joined_seq, default=None)
    now = time.time()
    if previous is not None and previous.left_seq == boundary:
        # 离开后还没有新消息就回来：等于没离开过，重新打开原区间。
        await db.execute("UPDATE chatroom_members SET left_seq=NULL, updated_at=? "
                         "WHERE room_id=? AND member_id=? AND joined_seq=?",
                         (now, room_id, member, previous.joined_seq))
    else:
        position = previous.position if previous else 1 + max((s.position for s in current.stints), default=0)
        await db.execute(
            "INSERT INTO chatroom_members(room_id, member_id, position, joined_seq, left_seq, persona, model, "
            "created_at, updated_at) VALUES (?,?,?,?,NULL,?,?,?,?)",
            (room_id, member, position, boundary, persona, str(model).strip(), now, now))
    await _changed(db, room_id)
    return await roster(db, room_id)


async def leave(db, room_id: str, member: str) -> Roster:
    """在调用方写事务内离开群聊：此后的消息不可见；已有署名和离开前的共同历史不变。"""
    current = await roster(db, room_id)
    if current.kind != GROUP or member == OWNER:
        raise IdentityError()
    stint = current.stint(member)
    boundary = await _boundary(db)
    if stint.joined_seq == boundary:
        # 加入后没有任何消息就离开：区间为空，直接撤回。
        await db.execute("DELETE FROM chatroom_members WHERE room_id=? AND member_id=? AND joined_seq=?",
                         (room_id, member, stint.joined_seq))
    else:
        await db.execute("UPDATE chatroom_members SET left_seq=?, updated_at=? "
                         "WHERE room_id=? AND member_id=? AND left_seq IS NULL",
                         (boundary, time.time(), room_id, member))
    await _changed(db, room_id)
    return await roster(db, room_id)


async def open_direct(db, room_id: str, member: str) -> Roster:
    """在调用方写事务内给刚建好的单聊房定下单聊对象。

    建房触发器按旧房型写入的默认对象是原第二槽（scene_migration）；对象是别的在住居民时换成他，
    并提升最低读者版本：从此库里有了旧版本代码按房型认不出的单聊房。只接受还没有消息的单聊房；
    原主槽的私聊在主私聊里，不借房型开单聊。
    """
    current = await roster(db, room_id)
    if current.kind != DIRECT or member in (OWNER, residents.PRIMARY):
        raise IdentityError()
    residents.DIRECTORY.require(member)
    _reader(member)
    previous = direct_partner(current)
    if member == previous:
        return current
    if await (await db.execute("SELECT 1 FROM chatroom_messages WHERE room_id=? LIMIT 1", (room_id,))).fetchone():
        raise IdentityError()
    position = current.stint(previous).position
    now = time.time()
    await db.execute("DELETE FROM chatroom_members WHERE room_id=? AND member_id=?", (room_id, previous))
    await db.execute(
        "INSERT INTO chatroom_members(room_id, member_id, position, joined_seq, left_seq, persona, model, "
        "created_at, updated_at) VALUES (?,?,?,0,NULL,'','',?,?)",
        (room_id, member, position, now, now))
    import schema_meta
    await schema_meta.raise_min_reader(db, MEMBER_CHANGE_READER)
    return await roster(db, room_id)


async def open_group(db, room_id: str, members) -> Roster:
    """在调用方写事务内给刚建好的群聊定下初始居民名单（主人始终在 position=0）。

    只接受还没有消息的群聊；与旧默认名单（原两人）完全一致时不改写也不提升最低读者版本。
    """
    current = await roster(db, room_id)
    if current.kind != GROUP:
        raise IdentityError()
    chosen: list[str] = []
    for raw in members or ():
        member = str(raw or "").strip()
        if not member or member == OWNER:
            raise IdentityError("群聊成员需为在住居民")
        if member in chosen:
            continue
        residents.DIRECTORY.require(member)
        _reader(member)
        chosen.append(member)
    if not chosen:
        raise IdentityError("群聊至少需要选择一位居民")
    if tuple(chosen) == residents.LEGACY_IDS:
        return current
    if await (await db.execute("SELECT 1 FROM chatroom_messages WHERE room_id=? LIMIT 1", (room_id,))).fetchone():
        raise IdentityError()
    now = time.time()
    await db.execute("DELETE FROM chatroom_members WHERE room_id=? AND member_id != ?", (room_id, OWNER))
    for position, member in enumerate(chosen, start=1):
        await db.execute(
            "INSERT INTO chatroom_members(room_id, member_id, position, joined_seq, left_seq, persona, model, "
            "created_at, updated_at) VALUES (?,?,?,0,NULL,'','',?,?)",
            (room_id, member, position, now, now),
        )
    await _changed(db, room_id)
    return await roster(db, room_id)


def legacy_room_fields(current: Roster | None) -> dict:
    """旧客户端仍按成对字段读写房间覆盖：在接口边缘从成员表翻译，冻结的旧列不再参与。"""
    fields = {}
    for member in residents.LEGACY_IDS:
        stint = next((s for s in current.current if s.member == member), None) if current else None
        fields[f"{member}_model"] = stint.model if stint else ""
        fields[f"{member}_persona"] = stint.persona if stint else ""
    return fields


async def set_override(db, room_id: str, member: str, *, model: str | None = None,
                       persona: str | None = None) -> None:
    """改当前成员的房间覆盖（线路、人格）；不改变谁在场，也不提升最低读者版本。"""
    (await roster(db, room_id)).stint(member)
    sets, values = [], []
    if model is not None:
        sets.append("model=?")
        values.append(str(model).strip())
    if persona is not None:
        sets.append("persona=?")
        values.append(str(persona))
    if sets:
        await db.execute(
            f"UPDATE chatroom_members SET {', '.join(sets)}, updated_at=? "
            "WHERE room_id=? AND member_id=? AND left_seq IS NULL",
            (*values, time.time(), room_id, member))


async def resequence(db, message_id: str) -> None:
    """改发等于重新发出：给消息取新的全局序号（计数只增不减，不复用已删消息的序号）。"""
    await db.execute("UPDATE chatroom_message_seq SET value = value + 1 WHERE id = 1")
    await db.execute(
        "UPDATE chatroom_messages SET seq = (SELECT value FROM chatroom_message_seq WHERE id = 1) WHERE id=?",
        (message_id,))


class TransferError(IdentityError):
    """收款人无法确认，不等于发言者失去发言权限。"""


def transfer_recipient(name: str, labels: dict, audience: tuple, *, sender: str = OWNER) -> str:
    """用户只能转给本房居民，居民只能转给用户；指定名字必须在房内唯一。

    audience 是调用方读到的当前成员，labels 把成员 ID 映射到房内显示名。
    钱包只为原有两个槽位开设，新成员即使在房内也不能收款。
    """
    if sender not in audience:
        raise IdentityError()
    if sender != OWNER:
        require_actor(sender)
    allowed = tuple(key for key in audience if key != OWNER) if sender == OWNER else (OWNER,)
    candidates = allowed
    if name:
        label = name.strip().casefold()
        if not label:
            raise TransferError("请在转账窗口选择收款人。")
        candidates = [key for key in audience if str(labels.get(key) or "").strip().casefold() == label]
    if not name and len(allowed) > 1:
        raise TransferError("群聊转账需要指定收款人，请从转账窗口选择。")
    if len(candidates) > 1:
        raise TransferError("有成员同名，无法确认收款人，请先区分名字。")
    if not candidates or candidates[0] not in allowed:
        raise TransferError("收款人不在当前聊天的可选范围内，请重新选择。")
    if candidates[0] != OWNER and candidates[0] not in residents.LEGACY_IDS:
        raise TransferError("这位成员暂时不能收转账。")
    return candidates[0]
