"""B6b：新居民单聊接入既有记忆机制，与双向隐私金丝雀。

沿用 B6a 的单聊夹具（test_resident_direct._DirectCase）：小满、阿澈各有自己的单聊房，d 是 Lumi 单聊，
g 是原两人群聊；这里再开一间圆桌 r（原两人 + 小满 + 阿澈）和岚的主私聊 p。
- 记忆：单聊里显式记下与来源批次整理都写进本人作用域，覆盖按 resident:<id> 登记；一批只取一种场景，
  一边攒不够不压住另一边；单聊来源的记忆只回到本人的单聊，群聊来源的记忆也能带进本人单聊。
- 金丝雀：单聊原文与记忆不进圆桌、原群聊、Lumi 单聊和另一位居民的提示词，也不进原两人的时间线、
  记忆受众、画像受众、哨兵记录、朋友圈上下文、人格演化、正式私聊来源、搜索的 Lumi 私聊筛选、
  Lumi 的整理和生活日记；反方向，岚的私聊、Lumi 单聊、另一位居民的单聊与本人不在的群聊不进本人单聊。
不联网、不调用模型；向量用固定替身，召回只剩作用域与受众两道筛。
"""
import json
import re
import time
import unittest
from unittest.mock import AsyncMock, patch

import aiosqlite

import camera
import chat_branching
import chatroom
import context_builder
import database
import life_diary
import memory
import memory_audience
import memory_store
import persona_evolution
import profile_audience
import resident_memory
import resident_scenes as scenes
import residents
import scene_migration
from routes import chatroom as room_routes
from routes import moments, search
from test_resident_direct import CHE, MAN, _DirectCase

VECTOR = [1.0, 0.0]
AION, CONNOR = residents.LEGACY_IDS


def digest_model(log: list):
    """确定性的替身整理：整批记成一条，正文抄批内原文，来源是整批；记下每次看到的来源。"""
    async def call(route, prompt):
        lines = re.findall(r"\[id=(chatroom:[^\]]+)\] [^:\n]+: ([^\n]*)", prompt)
        log.append({"route": route, "ids": [sid for sid, _ in lines]})
        item = {"content": "记得：" + "；".join(text for _, text in lines), "type": "daily", "keywords": ["记得"],
                "importance": 0.5, "unresolved": False, "source_message_ids": [sid for sid, _ in lines]}
        return json.dumps({"memories": [item], "discard_summary": ""}, ensure_ascii=False)
    return call


class _MemoryCase(_DirectCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.round = (await room_routes.create_room(room_routes.RoomCreate(title="圆桌", type=scenes.GROUP)))["id"]
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            for member in (MAN, CHE):
                await scenes.join(db, self.round, member)
            await db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES('p','岚的私聊',1,1)")
            await db.commit()
        self.said = 0
        vectors = AsyncMock(return_value=VECTOR)
        for target in (resident_memory, chatroom):
            self.enterContext(patch.object(target, "get_embedding", vectors))

    async def say(self, room_id, sender, content):
        """直接落一条聊天室消息：成员核对照常，序号按全局排队。"""
        self.said += 1
        msg_id, now = f"said-{self.said}", time.time()
        async with self.connect() as db:
            await scenes.check_room(db, room_id, sender)
            await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)",
                             (msg_id, room_id, sender, content, now))
            await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (now, room_id))
            await db.commit()
        return msg_id

    async def lan_says(self, content):
        self.said += 1
        async with self.connect() as db:
            await db.execute("INSERT INTO messages(id,conv_id,role,content,created_at) VALUES (?,?,?,?,?)",
                             (f"lan-{self.said}", "p", "user", content, time.time()))
            await db.commit()

    async def note(self, actor, room_id, trigger, reply, text):
        async with self.connect() as db:
            version = (await scenes.roster(db, room_id)).version
        await resident_memory.write_explicit(actor, room_id, version=version, reply_msg_id=reply,
                                             trigger_msg_id=trigger, items=[("daily", text)])

    async def memories(self, scope):
        return [tuple(row) for row in await self.rows(
            "SELECT room_id, content, source_msg_id FROM chatroom_memories WHERE scope=? ORDER BY created_at, id",
            (scope,))]

    async def coverage(self, actor):
        return {row[0] for row in await self.rows(
            "SELECT message_id FROM memory_message_coverage WHERE owner_id=?", (memory_store.coverage_key(actor),))}

    async def recalled(self, actor, room_id):
        return sorted(m["content"] for m in await resident_memory.scene_memories(actor, room_id, "记得"))


class DirectMemoryTests(_MemoryCase):
    async def test_a_note_in_a_direct_room_stays_with_the_resident(self):
        self.script[MAN] = "好，我记住了[MEMORY:小满单聊金丝雀：蓝鲸钥匙扣藏在花盆下]"
        events = await self.send(self.man, "帮我记住：蓝鲸钥匙扣藏在花盆下")
        (user_id, _, _), (reply_id, sender, content) = await self.messages(self.man)
        self.assertEqual((sender, content), (MAN, "好，我记住了"))
        [(room, text, sources)] = await self.memories(MAN)
        self.assertEqual(room, self.man)
        self.assertIn("小满单聊金丝雀", text)
        self.assertEqual(json.loads(sources), [f"chatroom:{user_id}", f"chatroom:{reply_id}"])
        self.assertEqual(await self.coverage(MAN), {f"chatroom:{user_id}", f"chatroom:{reply_id}"})
        self.assertEqual(await self.rows("SELECT scope, COUNT(*) FROM chatroom_memories GROUP BY scope"), [(MAN, 1)])
        # 记下的内容不在窗口里公布，也不随流事件、广播或同步事件外发。
        self.assertNotIn("金丝雀", json.dumps(events, ensure_ascii=False))
        self.assertNotIn("金丝雀", json.dumps(self.socket.frames, ensure_ascii=False, default=str))
        self.assertEqual(await self.rows("SELECT COUNT(*) FROM sync_events WHERE payload LIKE '%金丝雀%'"), [(0,)])
        # 单聊来源只回到本人的单聊：有他在的圆桌、阿澈和 Lumi 都召回不到。
        self.assertEqual(await self.recalled(MAN, self.man), [text])
        self.assertEqual(await self.recalled(MAN, self.round), [])
        self.assertEqual(await self.recalled(CHE, self.che), [])
        self.assertEqual(await chatroom.recall_chatroom_memories("金丝雀", "d", CONNOR, top_k=10, min_results=10), [])

    async def test_digest_takes_one_scene_per_batch(self):
        dm1 = await self.say(self.man, "user", "单聊第一句：想去看灯塔")
        g1 = await self.say(self.round, "user", "圆桌第一句：周末野餐")
        g2 = await self.say(self.round, MAN, "圆桌第二句：我带三明治")
        dm2 = await self.say(self.man, MAN, "单聊第二句：灯塔在北边")
        g3 = await self.say(self.round, CHE, "圆桌第三句：我带果汁")
        log = []
        outcomes = [await resident_memory.digest(MAN, minimum=1, call_model=digest_model(log)) for _ in range(3)]
        self.assertEqual([(o["processed"], o["created"]) for o in outcomes], [(2, 1), (3, 1), (0, 0)])
        # 最早待整理的是单聊：先整单聊（跳过中间的圆桌消息），再整圆桌；整理走本人登记的线路。
        self.assertEqual([entry["ids"] for entry in log],
                         [[f"chatroom:{dm1}", f"chatroom:{dm2}"], [f"chatroom:{g}" for g in (g1, g2, g3)]])
        self.assertEqual({entry["route"] for entry in log}, {"api-man"})
        self.assertEqual(await self.coverage(MAN), {f"chatroom:{m}" for m in (dm1, dm2, g1, g2, g3)})
        (dm_room, dm_text, _), (group_room, group_text, _) = await self.memories(MAN)
        self.assertEqual((dm_room, group_room), (self.man, self.round))
        # 单聊记忆只回本人单聊；群聊记忆的来源主人与本人当时都在，也能带进本人单聊。
        self.assertEqual(await self.recalled(MAN, self.man), sorted([dm_text, group_text]))
        self.assertEqual(await self.recalled(MAN, self.round), [group_text])
        # 同在圆桌的阿澈、Lumi 都读不到小满的记忆：作用域只按规范 ID。
        self.assertEqual(await self.recalled(CHE, self.round), [])
        self.assertEqual(await chatroom.recall_chatroom_memories("记得", self.round, CONNOR, top_k=10, min_results=10), [])
        self.assertEqual(await self.memories(CONNOR), [])

    async def test_a_scene_short_of_the_minimum_does_not_hold_back_the_other(self):
        dm = await self.say(self.man, "user", "单聊只有一句")
        group = [await self.say(self.round, "user", f"圆桌第{n}句") for n in range(3)]
        log = []
        self.assertEqual((await resident_memory.digest(MAN, minimum=3, call_model=digest_model(log)))["processed"], 3)
        self.assertEqual(log[0]["ids"], [f"chatroom:{g}" for g in group])
        self.assertEqual((await resident_memory.digest(MAN, minimum=3, call_model=digest_model(log)))["processed"], 0)
        self.assertEqual((await resident_memory.digest(MAN, minimum=1, call_model=digest_model(log)))["processed"], 1)
        self.assertEqual([entry["ids"] for entry in log[1:]], [[f"chatroom:{dm}"]])

    async def test_digest_button_in_a_direct_room_runs_only_that_resident(self):
        await self.say(self.man, "user", "单聊里说的一句")
        lumi = AsyncMock(return_value={"ok": True})
        with patch.object(room_routes, "digest_chatroom", lumi), patch.object(resident_memory, "_call", digest_model([])):
            result = await room_routes.trigger_digest(self.man)
        lumi.assert_not_awaited()
        self.assertEqual(set(result["residents"]), {MAN})
        self.assertEqual((result["residents"][MAN]["processed"], result["residents"][MAN]["created"]), (1, 1))
        self.assertEqual(await self.memories(CHE), [])


class DirectPrivacyCanaryTests(_MemoryCase):
    LEAKS_INTO_DIRECT = ("岚私聊金丝雀", "Lumi单聊金丝雀", "原群聊金丝雀", "阿澈单聊金丝雀", "圆桌原文",
                         "阿澈记忆金丝雀", "Lumi记忆金丝雀", "岚记忆金丝雀")

    async def plant(self):
        """每个窗口各放一条原文金丝雀与一条记忆金丝雀；小满的单聊最后说，
        按“最近一个单聊房”挑房的旁路都会先撞上它。"""
        await self.lan_says("岚私聊金丝雀")
        lumi = await self.say("d", "user", "Lumi单聊金丝雀")
        await self.say("g", "user", "原群聊金丝雀")
        che = [await self.say(self.che, "user", "阿澈单聊金丝雀"), await self.say(self.che, CHE, "阿澈听到了")]
        round_ = [await self.say(self.round, "user", "圆桌原文"), await self.say(self.round, MAN, "小满在圆桌回话")]
        await chatroom.save_chatroom_memory(room_id="d", scope=CONNOR, content="Lumi记忆金丝雀",
                                            source_msg_id=json.dumps([f"chatroom:{lumi}"]))
        async with self.connect() as db:
            await db.execute("INSERT INTO memories(id,content,type,created_at) VALUES('lan-canary','岚记忆金丝雀','daily',1)")
            await db.commit()
        await self.note(CHE, self.che, *che, "阿澈记忆金丝雀")
        # 对照：小满在圆桌（主人与他当时都在）记下的事，该带进他的单聊。
        await self.note(MAN, self.round, *round_, "小满圆桌记忆")
        self.script[MAN] = "我记下了[MEMORY:小满单聊记忆金丝雀]"
        await self.send(self.man, "小满单聊金丝雀")

    async def test_direct_prompt_reads_only_its_own_window_and_admissible_memories(self):
        await self.plant()
        first = self.call(MAN)["prompt"]
        await self.send(self.man, "还记得吗")
        second = self.call(MAN)["prompt"]
        for prompt in (first, second):
            self.assertIn("小满单聊金丝雀", prompt)
            self.assertIn("小满圆桌记忆", prompt)
            for leaked in self.LEAKS_INTO_DIRECT:
                self.assertNotIn(leaked, prompt)
        self.assertIn("小满单聊记忆金丝雀", second, "本人单聊里记下的事回到本人单聊")

    async def test_direct_canaries_do_not_reach_other_prompts(self):
        await self.plant()
        self.calls.clear()
        # 扩员房没点名时只轮两位：点齐四位，让每位都在圆桌说一次。
        await self.send(self.round, "@甲 @乙 @小满 @阿澈 大家好")
        for room_id in ("g", "d", self.che):
            await self.send(room_id, "大家好")
        spoken = {(c["meta"]["_room_log"]["room_id"], c["actor"]) for c in self.calls}
        self.assertEqual(spoken, {*((self.round, a) for a in (AION, CONNOR, MAN, CHE)),
                                  ("g", AION), ("g", CONNOR), ("d", CONNOR), (self.che, CHE)})
        for call in self.calls:
            self.assertNotIn("小满单聊", call["prompt"], (call["meta"]["_room_log"]["room_id"], call["actor"]))
        # 对照：召回照常在起作用——小满在圆桌带上自己的群聊记忆，阿澈在自己单聊带上自己的。
        self.assertIn("小满圆桌记忆", self.call(MAN)["prompt"])
        self.assertIn("阿澈记忆金丝雀", self.call(CHE)["prompt"])

    async def test_direct_canaries_do_not_reach_side_paths(self):
        await self.plant()
        man_ids = [row[0] for row in await self.rows("SELECT id FROM chatroom_messages WHERE room_id=?", (self.man,))]
        self.assertTrue(man_ids)

        def clean(value, *expected):
            text = json.dumps(value, ensure_ascii=False, default=str)
            self.assertNotIn("小满单聊", text)
            for item in expected:
                self.assertIn(item, text)

        # 原两人的跨窗时间线、朋友圈上下文与哨兵记录。
        clean(await context_builder.fetch_merged_timeline(AION, 200), "岚私聊金丝雀", "原群聊金丝雀")
        clean(await context_builder.fetch_merged_timeline(CONNOR, 200), "Lumi单聊金丝雀", "原群聊金丝雀")
        clean(await moments._get_recent_context_messages(AION), "岚私聊金丝雀")
        clean(await moments._get_recent_context_messages(CONNOR), "Lumi单聊金丝雀")
        clean(await camera.async_get_recent_aion_timeline_text(limit=50), "岚私聊金丝雀", "Lumi单聊金丝雀")
        # 哨兵眼里主人最后一次说话的时间也不算小满单聊里那句（它是全库最新的一句）。
        [(man_said_at,)] = await self.rows(
            "SELECT created_at FROM chatroom_messages WHERE room_id=? AND sender='user'", (self.man,))
        self.assertLess(await camera.async_get_last_aion_timeline_user_msg_time(), man_said_at)
        async with database.get_db() as db:
            # 记忆与原文受众：只有小满本人读得到；画像不收任何有原两人之外居民在场的消息。
            for reader in (AION, CONNOR, CHE):
                self.assertEqual(await memory_audience.visible_ids(db, reader, man_ids), set(), reader)
            self.assertEqual(await memory_audience.visible_ids(db, MAN, man_ids), set(man_ids))
            self.assertEqual(await profile_audience.source_audiences(
                db, [f"chatroom:{i}" for i in man_ids], user_only=False), {})
            db.row_factory = aiosqlite.Row
            # 人格演化里岚叫 main_ai：小满单聊里主人那句最新，但轮不到它。
            for actor in ("main_ai", CONNOR):
                clean(await persona_evolution._timeline_user_context(db, actor, time.time() + 60, "读者"), "圆桌原文")
        # Lumi 的正式私聊来源只有她自己的单聊。
        self.assertEqual([w["window_id"] for w in await chat_branching.list_formal_private_windows(CONNOR)], ["d"])
        with self.assertRaises(ValueError):
            await chat_branching.list_formal_private_messages(CONNOR, self.man)
        # 搜索：主人自己能搜到，但标成小满的私聊，不混进“Lumi 私聊”或“群聊”筛选。
        for source, expected in (("connor_private", []), ("group", []), ("all", [("resident_private", "小满私聊")])):
            items = (await search.search_messages(q="小满单聊金丝雀", limit=60, source=source))["items"]
            self.assertEqual([(i["source"], i["source_label"]) for i in items], expected, source)
        # 生活日记会被岚与 Lumi 读到：新居民单聊里主人的话不记，Lumi 单聊照记。
        await life_diary.ensure_schema()
        with patch.object(life_diary, "enabled", return_value=True), \
                patch.object(life_diary, "diary_root", return_value=self.tmp_root / "diary"):
            for room_id, expected in ((self.man, False), ("d", True)):
                row = (await self.rows("SELECT id, room_id, sender, content, created_at FROM chatroom_messages "
                                       "WHERE room_id=? AND sender='user' ORDER BY seq DESC LIMIT 1", (room_id,)))[0]
                event = {"type": "chatroom_msg_created",
                         "data": dict(zip(("id", "room_id", "sender", "content", "created_at"), row))}
                self.assertEqual(await life_diary.enqueue_event(event, wake=False), expected, room_id)

    async def test_lumis_digest_never_reads_resident_direct_rooms(self):
        await self.plant()
        for n in range(40):
            await self.say("d", "user" if n % 2 == 0 else CONNOR, f"Lumi单聊第{n}句")
        # 小满的单聊最后更新：按“最近更新的单聊房”挑房的写法会把它当成 Lumi 的房间。
        await self.say(self.man, "user", "小满单聊最后一句")
        lumi_first = (await self.rows("SELECT id FROM chatroom_messages WHERE room_id='d' ORDER BY seq LIMIT 1"))[0][0]
        reply = json.dumps({"memories": [{
            "content": "Lumi 整理出的一条", "type": "daily", "keywords": ["整理"], "importance": 0.5,
            "unresolved": False, "source_message_ids": [f"chatroom:{lumi_first}"]}]}, ensure_ascii=False)
        captured, real = [], memory._atomic_digest_prompt

        def capture(**kwargs):
            captured.append(kwargs["messages_text"])
            return real(**kwargs)

        saved = AsyncMock(return_value=None)
        with patch.object(memory, "_atomic_digest_prompt", capture), \
                patch.object(chatroom, "simple_connor_cli_call", AsyncMock(return_value=reply)), \
                patch.object(chatroom, "save_chatroom_memory", saved):
            await chatroom.digest_chatroom()
        self.assertTrue(captured)
        self.assertIn("Lumi单聊金丝雀", captured[0])
        self.assertNotIn("小满单聊", "\n".join(captured))
        self.assertNotIn("阿澈单聊", "\n".join(captured))
        # 整理出的记忆记在 Lumi 自己的单聊名下：小满的单聊最近更新过，也不会被当成她的房间。
        self.assertTrue(saved.await_args_list)
        self.assertEqual({call.kwargs["room_id"] for call in saved.await_args_list}, {"d"})

    async def test_future_letters_never_sample_or_expand_resident_direct_rooms(self):
        await self.plant()
        from future_letters import aionshome_adapter
        host = aionshome_adapter.AionsHomeFutureLettersHost()
        [(man_msg,)] = await self.rows("SELECT id FROM chatroom_messages WHERE room_id=? AND sender='user'", (self.man,))
        [(lumi_msg,)] = await self.rows("SELECT id FROM chatroom_messages WHERE room_id='d' AND sender='user'")
        async with database.get_db() as db:
            db.row_factory = aiosqlite.Row
            for actor in residents.LEGACY_IDS:
                found = await host._expand_single_chat_source(db, actor_id=actor, kind="chatroom", msg_id=man_msg)
                self.assertEqual(found["status"], "forbidden", actor)
            found = await host._expand_single_chat_source(db, actor_id=CONNOR, kind="chatroom", msg_id=lumi_msg)
            self.assertEqual(found["status"], "resolved")
        # 随机回忆不论抽到第一个还是最后一个窗口，都只会是 Lumi 自己的单聊。
        for pick in (lambda n: 0, lambda n: n - 1):
            with patch.object(aionshome_adapter.secrets, "randbelow", pick):
                try:
                    excerpt = await host.sample_random_memory_excerpt(CONNOR)
                except ValueError as exc:
                    self.fail(f"抽到了不是 Lumi 的单聊：{exc}")
            self.assertEqual(excerpt.source_window_id, "d")
            self.assertNotIn("小满单聊", json.dumps(excerpt.messages, ensure_ascii=False))

    async def test_homecoming_snapshot_refuses_resident_direct_rooms(self):
        """旧归巢协议只能表达原两人的默认名单：有新居民单聊时整包拒绝，不会把它当成 Lumi 单聊导出。"""
        from homecoming.snapshot import build_snapshot_sections
        async with database.get_db() as db:
            self.assertEqual(sorted(await scene_migration.deviating_rooms(db)), sorted([self.man, self.che, self.round]))
            with self.assertRaises(residents.IdentityError):
                await build_snapshot_sections(db, now=10_000, supervision_snapshot={}, worldbook={}, chatroom_config={},
                                              settings={}, location_config={}, location_status={}, camera_config={},
                                              digest_anchor={})

    async def test_sentinel_group_reads_require_aion_presence(self):
        """反例测试：岚离开群聊后的群聊消息，不得进入哨兵最近记录或岚的最后发言时间。"""
        before_leave = await self.say("g", "user", "岚在场时的群聊消息")
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await scenes.leave(db, "g", AION)
            await db.commit()
        after_leave = await self.say("g", "user", "岚离场后的群聊秘密")
        await self.say("g", CONNOR, "乙在岚离场后回应")
        [(before_ts,)] = await self.rows("SELECT created_at FROM chatroom_messages WHERE id=?", (before_leave,))
        [(after_ts,)] = await self.rows("SELECT created_at FROM chatroom_messages WHERE id=?", (after_leave,))
        # 确保离场后的消息时间戳严格更新，能抓住“按房型取最新群聊”的旧缺陷。
        async with self.connect() as db:
            await db.execute("UPDATE chatroom_messages SET created_at=? WHERE id=?", (before_ts + 60.0, after_leave))
            await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id='g'", (before_ts + 60.0,))
            await db.commit()
        text = await camera.async_get_recent_aion_timeline_text(limit=50)
        self.assertIn("岚在场时的群聊消息", text)
        self.assertNotIn("岚离场后的群聊秘密", text)
        self.assertNotIn("乙在岚离场后回应", text)
        self.assertLess(await camera.async_get_last_aion_timeline_user_msg_time(), before_ts + 60.0)

    async def test_future_letters_group_expand_requires_reader_presence(self):
        """反例测试：未来信与《河》展开群聊消息时，必须核对读者在锚点及前后文均在场。"""
        from future_letters import aionshome_adapter
        host = aionshome_adapter.AionsHomeFutureLettersHost()
        msg_both = await self.say("g", "user", "两人都在场时的群聊")
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await scenes.leave(db, "g", AION)
            await db.commit()
        msg_no_aion = await self.say("g", "user", "岚离场后的群聊内容")
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await scenes.leave(db, "g", CONNOR)
            await db.commit()
        msg_neither = await self.say("g", "user", "两人都离场后的群聊内容")
        async with database.get_db() as db:
            db.row_factory = aiosqlite.Row
            # 1. 不在场锚点直接拒绝
            res_aion_absent = await host._expand_single_chat_source(db, actor_id=AION, kind="chatroom", msg_id=msg_no_aion)
            self.assertEqual(res_aion_absent["status"], "forbidden")
            res_connor_absent = await host._expand_single_chat_source(db, actor_id=CONNOR, kind="chatroom", msg_id=msg_neither)
            self.assertEqual(res_connor_absent["status"], "forbidden")
            # 2. 在场锚点可展开，但前后文不得越界带出离场后的消息
            res_aion_ok = await host._expand_single_chat_source(
                db, actor_id=AION, kind="chatroom", msg_id=msg_both, before_n=5, after_n=5)
            self.assertEqual(res_aion_ok["status"], "resolved")
            aion_text = json.dumps(res_aion_ok["messages"], ensure_ascii=False)
            self.assertIn("两人都在场时的群聊", aion_text)
            self.assertNotIn("岚离场后的群聊内容", aion_text)
            self.assertNotIn("两人都离场后的群聊内容", aion_text)
            res_connor_ok = await host._expand_single_chat_source(
                db, actor_id=CONNOR, kind="chatroom", msg_id=msg_no_aion, before_n=5, after_n=5)
            self.assertEqual(res_connor_ok["status"], "resolved")
            connor_text = json.dumps(res_connor_ok["messages"], ensure_ascii=False)
            self.assertIn("岚离场后的群聊内容", connor_text)
            self.assertNotIn("两人都离场后的群聊内容", connor_text)
        # 3. 《河》来源展开同样核对岚的在场资格（锚点与前后文）
        river_res = await host._river_expand_sources({"refs": [f"chatroom:{msg_both}", f"chatroom:{msg_no_aion}"]})
        self.assertTrue(river_res["ok"])
        self.assertIn("两人都在场时的群聊", json.dumps(river_res["resolved_segments"], ensure_ascii=False))
        self.assertNotIn("岚离场后的群聊内容", json.dumps(river_res["resolved_segments"], ensure_ascii=False))
        self.assertEqual(
            [(u["ref"], u["status"]) for u in river_res["unresolved_refs"]],
            [(f"chatroom:{msg_no_aion}", "forbidden")],
        )


if __name__ == "__main__":
    unittest.main()
