"""新居民的私有记忆：显式记下、按来源批次整理、带进房间前的来源核对。

归属只由规范 ID 决定（memory_store.owner_binding / coverage_key），不看房间、名字或模型输出；
能带进哪里只看来源：群聊来源按目的房成员当时在场核对，单聊来源只回到只有本人与主人的房间
（memory_audience）。写入前在同一事务里重查授权，记忆与覆盖登记一起提交，同样的输入重放不会多写。
整理的模型计算在事务外；提交时若竞争者已登记了同一批来源，就丢弃这次结果、按剩余来源重算。
原两人沿用各自原有的记忆写口与整理，不经过这里。
"""
from __future__ import annotations

import hashlib
import json
import time

import aiosqlite

import memory_audience
import memory_store
import resident_runtime
import resident_scenes as scenes
import residents
from database import get_db
from memory import _pack_embedding, get_embedding
from memory_coverage import covered_message_ids, ensure_coverage_schema, mark_covered
from memory_vectors import current_embedding_model_key, embedding_model_of

BATCH_LIMIT = 40
AUTO_MINIMUM = 20
ATTEMPTS = 3


class DigestError(RuntimeError):
    """整理没有拿到可用结果：不登记、不推进，可以重试。"""


def _new_resident(actor: str) -> str:
    residents.DIRECTORY.require(actor)
    if actor in residents.LEGACY_IDS:
        raise residents.IdentityError()
    return actor


def _memory_id(actor: str, origin: str, sources, content: str, index: int) -> str:
    payload = json.dumps([actor, origin, sorted(sources), content, index], ensure_ascii=False)
    return "rm_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


async def _vector(content: str) -> tuple[bytes | None, str]:
    expected = current_embedding_model_key()
    vec = await get_embedding(content)
    return (_pack_embedding(vec), embedding_model_of(vec, expected)) if vec else (None, "")


async def _visible(db, actor: str, message_ids, destination: str | None = None) -> set[str]:
    """这些聊天室消息里本人当时可见的（群聊与本人的单聊）；给了目的房时还要能带进目的房：
    群聊来源要目的房现有成员当时都在场（本房历史除外），单聊来源只带进只有本人与主人的房间。"""
    dest = await memory_audience.destination(db, destination, actor) if destination else memory_audience.PRIVATE
    return await memory_audience.visible_ids(db, actor, message_ids, dest)


def _chatroom_ids(source_ids) -> list[str]:
    return [sid.split(":", 1)[1] for sid in source_ids if isinstance(sid, str) and sid.startswith("chatroom:")]


async def write_explicit(actor: str, room_id: str, *, version: int, reply_msg_id: str,
                         trigger_msg_id: str | None, items, now: float | None = None) -> list[str]:
    """一位新居民在群聊或自己的单聊里显式记下的事：写前重查本人仍在房且成员未变，记忆与覆盖同一事务。"""
    _new_resident(actor)
    items = [(kind, content.strip()) for kind, content in items if content and content.strip()]
    if not items:
        return []
    from steward import actor as steward_actor
    if actor == steward_actor():
        async with get_db() as db:
            if (await scenes.roster(db, room_id)).kind == scenes.DIRECT:
                return []
    sources = [f"chatroom:{mid}" for mid in (trigger_msg_id, reply_msg_id) if mid]
    stamp = float(now or time.time())
    vectors = [await _vector(content) for _, content in items]
    written = []
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            kind = await scenes.check_room(db, room_id, actor, version=version)
            if kind == scenes.DIRECT and actor == steward_actor():
                await db.rollback()
                return []
            if _chatroom_ids(sources) and await _visible(db, actor, _chatroom_ids(sources)) != set(_chatroom_ids(sources)):
                raise residents.IdentityError()
            span = await (await db.execute(
                "SELECT MIN(created_at), MAX(created_at) FROM chatroom_messages WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(_chatroom_ids(sources)),))).fetchone()
            start, end = (span[0], span[1]) if span and span[0] is not None else (stamp, stamp)
            await ensure_coverage_schema(db)
            for index, ((kind, content), (blob, model)) in enumerate(zip(items, vectors)):
                memory_id = _memory_id(actor, "explicit", sources, content, index)
                await memory_store.insert_room_memory(
                    db, actor, memory_id=memory_id, room_id=room_id, content=content, created_at=stamp,
                    source_msg_id=json.dumps(sources), memory_kind=kind, embedding=blob, embedding_model=model,
                    source_start_ts=start, source_end_ts=end,
                )
                written.append(memory_id)
            await mark_covered(db, memory_store.coverage_key(actor), sources, memory_id=written[0],
                               origin="explicit", now=stamp)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
    return written


_UNCOVERED = ("m.sender != 'system' AND NOT EXISTS (SELECT 1 FROM memory_message_coverage c "
              "WHERE c.owner_id = ? AND c.message_id = 'chatroom:' || m.id)")


async def _pending(db, actor: str, owner: str, limit: int, minimum: int = 1) -> list[dict]:
    """本人在场期间、尚未登记整理过的聊天室消息（群聊与本人的单聊），按全局序号排队。

    一批只取同一种场景：单聊整理出的记忆只回到本人的单聊，和群聊混在一批里，整理出的群聊记忆
    会因为带着单聊来源而回不到群聊。最早有待整理消息的场景先排；它攒不够 minimum 条时看另一种，
    不让一边压住另一边。都不够时返回空。
    """
    await ensure_coverage_schema(db)
    db.row_factory = aiosqlite.Row
    from steward import actor as steward_actor
    history = scenes.history_filter(actor, scenes.GROUP if actor == steward_actor() else None)
    heads = await (await db.execute(
        "SELECT r.type AS kind, MIN(m.seq) AS head FROM chatroom_messages m JOIN chatroom_rooms r ON r.id = m.room_id "
        f"WHERE {history} AND {_UNCOVERED} GROUP BY r.type ORDER BY head", (owner,))).fetchall()
    for head in heads:
        rows = await (await db.execute(
            "SELECT m.id, m.room_id, m.sender, m.content, m.created_at, m.seq FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id "
            f"WHERE {scenes.history_filter(actor, head['kind'])} AND {_UNCOVERED} "
            "ORDER BY m.seq LIMIT ?", (owner, limit))).fetchall()
        if len(rows) < minimum:
            continue
        batch = []
        for row in rows:
            item = dict(row)
            # 未登记的作者整批中止：既不越权读入，也不跳过它推进。
            scenes.require_known_author(item["sender"])
            item["_source_id"] = f"chatroom:{item['id']}"
            batch.append(item)
        return batch
    return []


def _prompt(actor: str, batch: list[dict]) -> str:
    from datetime import datetime

    from chatroom import display_name_for_sender, get_chatroom_names
    from memory import _atomic_digest_prompt
    user_name, ai_name, connor_name = get_chatroom_names()
    name = residents.display_name(actor)
    persona = residents.persona_text(actor)
    lines = [
        f"[{datetime.fromtimestamp(m['created_at']).strftime('%m-%d %H:%M')}][id={m['_source_id']}] "
        f"{display_name_for_sender(m['sender'])}: {m['content']}"
        for m in batch
    ]
    return _atomic_digest_prompt(
        actor_name=name, user_name=user_name,
        persona_block=f"[{name}的人设]\n{persona}\n\n" if persona else "",
        messages_text="\n".join(lines), ai_name=ai_name, companion_name=connor_name,
    )


async def _call(route: str, prompt: str) -> str:
    from ai_providers import simple_ai_call
    return await simple_ai_call(
        [{"role": "user", "content": prompt}], route,
        trace_label="resident_digest", include_device_context=False,
        usage={"_isolated_companion": True, "_ephemeral_session": True},
    )


def _items(raw: str, batch: list[dict]) -> list[dict]:
    from memory import LONG_TERM_MEMORY_TYPE, _normalize_digest_memory_items, _parse_json_response
    result = _parse_json_response(raw or "")
    if not isinstance(result, dict) or not isinstance(result.get("memories"), list):
        raise DigestError("整理没有返回可用的结果")
    items, unsourced = [], 0
    for item in _normalize_digest_memory_items(result, batch):
        if not item["source_message_ids"]:
            unsourced += 1
            continue
        item["memory_kind"] = "long_term" if item["memory_type"] == LONG_TERM_MEMORY_TYPE else "daily"
        items.append(item)
    if unsourced:
        # 有内容却没有可核对的来源：既判断不了能带进哪些房间，也不能当作已整理。整批不登记，下次重试。
        raise DigestError(f"整理结果里有 {unsourced} 条记忆没有写明来自哪几条消息，这批没有登记，稍后重试")
    return items


async def _commit(actor: str, owner: str, batch: list[dict], items: list[dict], vectors) -> int | None:
    """结果、覆盖同一事务。竞争者已登记或来源已不可见时返回 None，由调用方重算剩余来源。"""
    sources = [m["_source_id"] for m in batch]
    rooms = {m["_source_id"]: m["room_id"] for m in batch}
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            residents.DIRECTORY.require(actor)
            from steward import actor as steward_actor
            if (actor == steward_actor()
                    and (await scenes.roster(db, batch[0]["room_id"])).kind == scenes.DIRECT):
                await db.rollback()
                return None
            if await covered_message_ids(db, owner, sources) or \
                    await _visible(db, actor, [m["id"] for m in batch]) != {m["id"] for m in batch}:
                await db.rollback()
                return None
            now = time.time()
            created = 0
            for index, (item, (blob, model)) in enumerate(zip(items, vectors)):
                memory_id = _memory_id(actor, "digest", sources, item["content"], index)
                created += await memory_store.insert_room_memory(
                    db, actor, memory_id=memory_id, room_id=rooms[item["source_message_ids"][0]],
                    content=item["content"], created_at=now, source_msg_id=json.dumps(item["source_message_ids"]),
                    keywords=json.dumps(item["keywords"], ensure_ascii=False), importance=item["importance"],
                    memory_kind=item["memory_kind"], embedding=blob, embedding_model=model,
                    source_start_ts=item.get("source_start_ts"), source_end_ts=item.get("source_end_ts"),
                )
                await mark_covered(db, owner, item["source_message_ids"], memory_id=memory_id, origin="digest", now=now)
            # 整批来源（含判断不值得记的）都登记为已整理；下一批从剩余来源开始。
            await mark_covered(db, owner, sources, origin="digest", now=now)
            await db.commit()
            return created
        except BaseException:
            await db.rollback()
            raise


async def digest(actor: str, *, minimum: int = AUTO_MINIMUM, call_model=None) -> dict:
    """一位新居民的一次来源批次整理。空输出、解析失败、查覆盖失败都不算成功，也不推进。"""
    _new_resident(actor)
    owner = memory_store.coverage_key(actor)
    route = resident_runtime.binding_route(actor)
    for _ in range(ATTEMPTS):
        async with get_db() as db:
            batch = await _pending(db, actor, owner, BATCH_LIMIT, max(1, minimum))
        if not batch:
            return {"ok": True, "processed": 0, "created": 0, "message": "没有足够的新消息需要整理"}
        raw = await (call_model or _call)(route, _prompt(actor, batch))
        items = _items(raw, batch)
        vectors = [await _vector(item["content"]) for item in items]
        created = await _commit(actor, owner, batch, items, vectors)
        if created is not None:
            return {"ok": True, "processed": len(batch), "created": created}
    return {"ok": False, "processed": 0, "created": 0, "message": "整理被同时进行的另一次抢先，稍后再试"}


async def scene_memories(actor: str, room_id: str, query_text: str, *, limit: int = 6) -> list[dict]:
    """本人记忆里能带进这个房间的几条：每条来源都要本人当时可见、目的房现有成员当时也都在场，
    单聊来源只带进只有本人与主人的房间。

    缺来源的不带；本房的历史按读者规则（与时间线一致）。
    """
    _new_resident(actor)
    if not str(query_text or "").strip():
        return []
    from chatroom import _source_ids_for_chatroom_memory, recall_chatroom_memories
    found = await recall_chatroom_memories(query_text, room_id, actor, top_k=limit * 2, min_results=0)
    wanted = {id(m): _chatroom_ids(_source_ids_for_chatroom_memory(m)) for m in found}
    async with get_db() as db:
        allowed = await _visible(db, actor, [i for ids in wanted.values() for i in ids], destination=room_id)
    return [m for m in found if wanted[id(m)] and set(wanted[id(m)]) <= allowed][:limit]
