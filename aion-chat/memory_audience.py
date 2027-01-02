"""派生内容带进某个窗口前的受众核对：记忆召回、来源原文、目录章节与主动检索共用一条规则。

规则与跨窗时间线一致（resident_scenes.destination_filter）：
- 原消息按发生时受众：读者本人当时在场，作者写下时也在场；
- 目的地是读者与主人的私聊（room_id 为空）时，读者见过的都能带；
- 目的地是聊天室时，本房消息按读者规则；别的群聊消息要目的房现有成员（主人与读者除外）当时都在场；
  私聊来源（岚的私聊、单聊、实验室）只在原获准共享范围内带，即只有主人与原两人的房间，或只有
  主人与读者本人的房间（新居民的单聊记忆因此只回到他自己的单聊里）；
- 记忆要每条来源都能带；没有精确来源（或来源已删）的记忆按它的时间范围核对，没有时间范围就看
  写下之前：这段时间里只要有一条读者见过、而目的房现有成员缺席的别房群聊消息，就不带。
"""
from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import dataclass

import resident_scenes as scenes
import residents
from database import get_db


@dataclass(frozen=True)
class Destination:
    room_id: str | None = None
    # 私聊来源能否带入：读者自己的私聊，只有主人与原两人的房间，或只有主人与读者本人的房间。
    shared: bool = True


PRIVATE = Destination()


async def destination(db, room_id: str | None, reader: str) -> Destination:
    """目的窗口对这位读者的受众。只有主人与读者本人的房间（读者自己的单聊）也能带私聊来源：读者能
    读到的私聊来源只有自己在场的单聊（history_filter），带进只有主人和读者的窗口不会多出任何读者。
    与原两人房同一条“目的房现有成员”规则，群聊若只剩主人和读者也一样。"""
    # 成员表还没建的旧库谈不上扩员或缺席，与读者私聊一样不加限制（同 resident_scenes.expanded）。
    if not room_id or not await scenes.has_members(db):
        return PRIVATE
    members = set((await scenes.roster(db, room_id)).ids)
    return Destination(room_id, members <= set(scenes.SCENE_BASE) or members <= {scenes.OWNER, reader})


def message_sql(reader: str, dest: Destination = PRIVATE) -> tuple[str, tuple]:
    """m/r 别名的聊天室消息条件与按顺序绑定的参数：读者当时在场，且能带进目的地。"""
    base = scenes.history_filter(reader)
    if dest.room_id is None:
        return base, ()
    private = f"r.type='{scenes.DIRECT}'" if dest.shared else "0"
    return (f"({base} AND ((r.type='{scenes.GROUP}' AND {scenes.destination_filter(reader)}) OR {private}))",
            (dest.room_id, dest.room_id))


async def visible_ids(db, reader: str, message_ids, dest: Destination = PRIVATE) -> set[str]:
    """这些聊天室消息 ID 里，读者当时可见、且能带进目的地的。"""
    ids = [str(i) for i in dict.fromkeys(message_ids) if i]
    if not ids:
        return set()
    where, params = message_sql(reader, dest)
    rows = await (await db.execute(
        "SELECT m.id FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
        f"WHERE m.id IN (SELECT value FROM json_each(?)) AND {where}", (json.dumps(ids), *params))).fetchall()
    return {str(row[0]) for row in rows}


def source_ids(reader: str, memory: dict) -> list[str]:
    """带前缀的来源 ID；岚的主记忆库未写前缀的按 source_conv 判断，其余记忆库默认是聊天室消息。"""
    if reader == residents.PRIMARY:
        from memory import _source_ids_for_memory
        return _source_ids_for_memory(memory)
    from chatroom import _source_ids_for_chatroom_memory
    return _source_ids_for_chatroom_memory(memory)


async def can_read_owned_card(db, reader: str, memory: dict) -> bool:
    """卡片已按主人取出；仍要核对尚存的已知来源，旧卡缺失来源不等同于越权。"""
    ids = source_ids(reader, memory)
    if not ids and memory.get("source_memory_ids") not in (None, "", "[]"):
        from memory_compression import resolve_source_memories
        from memory_store import owner_binding

        store, _ = owner_binding(reader)
        lineage = await resolve_source_memories(store, memory["id"], db_getter=lambda: nullcontext(db))
        ids = [sid for card in lineage if card["lineage_exact"] for sid in source_ids(reader, card)]
    if reader != residents.PRIMARY and any(sid.startswith("private:") for sid in ids):
        return False
    chat_ids = [sid.split(":", 1)[1] for sid in ids if sid.startswith("chatroom:")]
    if not chat_ids or not await scenes.has_members(db):
        return True
    rows = await (await db.execute(
        "SELECT id FROM chatroom_messages WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(chat_ids),),
    )).fetchall()
    present = {str(row[0]) for row in rows}
    return await visible_ids(db, reader, present) == present


def _window(memory: dict) -> tuple[float | None, float | None]:
    start, end = memory.get("source_start_ts"), memory.get("source_end_ts")
    if start and end:
        return float(start), float(end)
    created = memory.get("created_at")
    return None, (float(created) if created else None)


async def _window_clear(db, reader: str, dest: Destination, start, end) -> bool:
    """这段时间里没有读者见过、而目的房现有成员缺席的别房群聊消息。"""
    clause = scenes.destination_filter(reader)
    # 现有成员从建房起一直在场（默认名单）的房间不可能缺席，先排除，免得逐条扫全部历史。
    sql = ("SELECT 1 FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
           f"WHERE {scenes.history_filter(reader, scenes.GROUP)} AND NOT {clause} "
           "AND m.room_id IN (SELECT r2.id FROM chatroom_rooms r2 WHERE EXISTS (SELECT 1 FROM chatroom_members dm "
           f"WHERE dm.room_id=? AND dm.left_seq IS NULL AND dm.member_id NOT IN ('{scenes.OWNER}', {reader!r}) "
           "AND NOT EXISTS (SELECT 1 FROM chatroom_members f WHERE f.room_id=r2.id AND f.member_id=dm.member_id "
           "AND f.joined_seq=0 AND f.left_seq IS NULL)))")
    params: list = [dest.room_id, dest.room_id, dest.room_id]
    if start is not None:
        sql += " AND m.created_at>=?"
        params.append(start)
    if end is not None:
        sql += " AND m.created_at<=?"
        params.append(end)
    return await (await db.execute(sql + " LIMIT 1", params)).fetchone() is None


async def admits(db, reader: str, memory: dict, dest: Destination) -> bool:
    """一条记忆（或它的原文）能否带进目的地。"""
    if dest.room_id is None:
        return True
    ids = source_ids(reader, memory)
    chat = [sid.split(":", 1)[1] for sid in ids if sid.startswith("chatroom:")]
    private = [sid for sid in ids if not sid.startswith("chatroom:")]
    present: set[str] = set()
    if chat:
        rows = await (await db.execute(
            "SELECT id FROM chatroom_messages WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(chat),))).fetchall()
        present = {str(row[0]) for row in rows}
        if await visible_ids(db, reader, present, dest) != present:
            return False
    # 来源都还在才算精确；已删的来源无从核对，按时间范围补核。
    exact = bool(ids) and present == set(chat)
    if not dest.shared and (private or not exact):
        return False
    if exact:
        return True
    return await _window_clear(db, reader, dest, *_window(memory))


async def admit(reader: str, memories, room_id: str | None, *, db=None) -> list:
    """按目的地筛记忆列表，保持原顺序；room_id 为空（读者自己的私聊）时原样返回。"""
    memories = list(memories or [])
    if not room_id or not memories:
        return memories
    if db is None:
        async with get_db() as own:
            return await admit(reader, memories, room_id, db=own)
    dest = await destination(db, room_id, reader)
    return [m for m in memories if await admits(db, reader, m, dest)]
