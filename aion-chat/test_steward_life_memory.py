"""走真实直聊存储、来源变更、专属召回与管理路由，只替换模型和向量服务。"""
import asyncio
from datetime import datetime, timedelta
import json
import os
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

import ai_providers
import chatroom
import life_diary
import memory_store
from memory_vectors import backfill_missing_vectors
import resident_memory
import residents
import resident_scenes as scenes
import steward
import steward_life_memory as life
import window_toc as toc
from window_toc import schedule_check, apply_messages_changed_in_tx
from routes import chatroom as rooms
from routes import steward_life_memory as library
from test_resident_direct import _DirectCase, CHE, MAN

CARD = {
    "title": "天气冷时户外要带手套",
    "category": "生活经验",
    "content": "主人上次冬天逛动物园冻僵了手。天冷时长时间户外活动，准备保暖手套。",
    "scenarios": "爬山、冬季旅游、户外保暖",
    "sources": [0, 1],
}


class NextDay(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(days=1)


class StewardLifeMemoryTests(_DirectCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.dict(os.environ, AIONSHOME_STEWARD_ID=MAN,
                                    AIONSHOME_LIFE_DIARY_ROOT=str(self.tmp_root / "diary")))
        self.enterContext(patch.object(life_diary, "enabled", return_value=True))
        # 合成消息正常写入；只快进生活卡调度的日历，不改消息时间戳与 ID。
        self.enterContext(patch.object(life_diary, "_daily_moment", return_value=(0, 0)))
        self.enterContext(patch.object(life, "datetime", NextDay))
        await life_diary.ensure_schema()

    async def collect(self):
        await self.send(self.man, "冬天在动物园玩了一下午，手冻僵了。", record_only=True)
        await self.send(self.man, "下次寒冷天气出去玩要带手套。", record_only=True)

    async def extract(self, cards):
        with patch.object(life_diary, "_call_model", AsyncMock(return_value={"cards": cards})) as model:
            await life.run_due()
        return model

    async def get_items(self, **kwargs):
        return (await library.list_cards(self.man, q="", **kwargs))["items"]

    async def test_silent_overflow_to_provider_and_live_revision(self):
        # 基类隔离了目录调度与撤回；本例恢复真实队列、整理事务和版本复核，只替换外部模型。
        keep = 6
        async with self.connect() as db:
            await db.execute("UPDATE chatroom_rooms SET context_minutes=? WHERE id=?", (keep, self.man))
            await db.commit()
        count = toc.BATCH_TRIGGER_COUNT
        model = AsyncMock(return_value=json.dumps({"chapters": [
            dict(start_idx=1, end_idx=10, title="冬游记录", summary="旧章暗号青梨，回程乘坐末班车。"),
            dict(start_idx=11, end_idx=count, title="下一站", summary="预订雪松旅馆。"),
        ]}, ensure_ascii=False))
        self.enterContext(patch.object(toc, "_call_toc_model", model))
        self.enterContext(patch.object(toc, "apply_messages_changed_in_tx", apply_messages_changed_in_tx))
        self.enterContext(patch.object(chatroom, "get_embedding", AsyncMock(return_value=[1.0, 0.0])))
        with patch.object(toc, "schedule_check", schedule_check):
            try:
                # send() 会等所有任务退出，常驻目录 worker 在连记期间应保持运行。
                notes = ["冬天在动物园玩了一下午，手冻僵了。", "下次寒冷天气出去玩要带手套。"]
                notes.extend(f"行程编号{i}" for i in range(2, count + keep))
                for note in notes:
                    await self.events(await rooms.send_message(self.man, rooms.MsgSend(content=note, record_only=True)))
                self.assertFalse(self.calls)
                async with asyncio.timeout(12):
                    while toc._pending_scopes or toc._active_scope:
                        if toc._worker_task.done():
                            self.fail("目录任务提前退出")
                        await asyncio.sleep(0.05)
            finally:
                await toc.stop()
        self.assertEqual(model.await_count, 1)
        self.assertIn("手冻僵了", model.call_args.args[0])
        self.assertNotIn(f"行程编号{count + keep - 1}", model.call_args.args[0])
        chapter, other = await self.rows(
            "SELECT id, start_msg_id FROM window_toc_chapters WHERE scope_id=? ORDER BY chapter_no", (self.man,),
        )
        with patch.object(resident_memory, "get_embedding", AsyncMock(return_value=[1.0, 0.0])):
            await self.extract([dict(CARD)])

        # 走真实供应商适配和请求序列化，在 HTTP 出口截取最终输入，不访问外网。
        requests = []

        def respond(request):
            requests.append(json.dumps(json.loads(request.content)["messages"], ensure_ascii=False))
            chunk = {"choices": [{"delta": {"content": "测试答复"}, "finish_reason": "stop"}]}
            return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        def client(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)

        self.enterContext(patch.object(rooms, "stream_ai", ai_providers.stream_ai))
        self.enterContext(patch.object(ai_providers, "get_key", return_value="synthetic"))
        self.enterContext(patch.object(ai_providers, "acquire_http_client", client))

        async def ask(room):
            before = len(requests)
            await self.send(room, f"冬天爬山准备什么？第{before + 1}问")
            self.assertEqual(len(requests), before + 1)
            return requests[-1]

        await toc.set_scope_enabled("chatroom", self.man, False)
        self.assertEqual((await toc.process_scope_incremental("chatroom", self.man, keep_recent=keep))["skipped"],
                         "disabled")
        prompt = await ask(self.man)
        self.assertEqual(prompt.count("旧章暗号青梨"), 1)
        self.assertEqual(prompt.count(CARD["content"]), 1)
        self.assertNotIn("手冻僵了", prompt)
        self.assertIn(f"行程编号{count + keep - 1}", prompt)
        answer = (await self.messages(self.man))[-1]
        original = life.fresh_context

        async def edit_during_prepare(history, actor, room):
            await toc.update_chapter(chapter[0], summary="修订暗号蓝莓，回程改为包车。")
            return await original(history, actor, room)

        with patch.object(life, "fresh_context", edit_during_prepare):
            response = await rooms.regenerate_chatroom_message(answer[0], rooms.MsgRegenerate())
            await asyncio.wait_for(self.events(response), timeout=20)
            await self.settle()
        self.assertEqual(len(requests), 2)
        prompt = requests[-1]
        self.assertNotIn("旧章暗号青梨", prompt)
        self.assertEqual(prompt.count("修订暗号蓝莓"), 1)
        self.assertIn(CARD["content"], prompt)
        self.assertNotIn("修订暗号蓝莓", await ask((await self.open_dm(MAN))["id"]))
        await toc.update_scope_state("chatroom", self.man, inject_mode="off")
        prompt = await ask(self.man)
        self.assertNotIn("修订暗号蓝莓", prompt)
        self.assertIn(CARD["content"], prompt)
        await toc.update_scope_state("chatroom", self.man, inject_mode="detailed")
        prompt = await ask(self.man)
        self.assertIn("修订暗号蓝莓", prompt)
        self.assertIn("雪松旅馆", prompt)

        async def delete_during_prepare(history, actor, room):
            await toc.delete_chapter(other[0])
            await rooms.delete_message(chapter[1])
            return await original(history, actor, room)

        with patch.object(life, "fresh_context", delete_during_prepare):
            prompt = await ask(self.man)
        self.assertNotIn("雪松旅馆", prompt)
        self.assertNotIn("修订暗号蓝莓", prompt)
        self.assertNotIn(CARD["content"], prompt)

    async def test_multisource_route_recall_and_window_isolation(self):
        await self.collect()
        room2 = (await self.open_dm(MAN))["id"]
        await self.send(self.che, "另一位居民的私聊", record_only=False)
        with patch.object(resident_memory, "get_embedding", AsyncMock(return_value=[1.0, 0.0])):
            model = await self.extract([dict(CARD)])
        self.assertEqual(model.await_count, 1)
        self.assertNotIn("另一位居民的私聊", model.call_args.args[0])
        item, = await self.get_items(category="生活经验")
        mid = item["id"]
        detail = await library.detail(self.man, mid)
        self.assertEqual([r["id"] for r in detail["sources"]], [m[0] for m in await self.messages(self.man)])
        self.assertEqual(detail["missing_sources"], 0)
        self.assertEqual((await library.list_cards(self.man, q="爬山"))["total"], 1)

        with patch.object(chatroom, "get_embedding", AsyncMock(return_value=[1.0, 0.0])):
            found = await life.recall(MAN, self.man, "零下两度徒步准备什么？")
            self.assertEqual([m["id"] for m in found], [mid])
            self.assertFalse(await life.recall(MAN, room2, "零下两度徒步"))
            self.assertFalse(await chatroom.recall_chatroom_memories("爬山", self.man, MAN))
            self.assertFalse(await life.recall(MAN, "g", "爬山"))
            self.assertFalse(await life.recall(CHE, self.che, "爬山"))
            await self.send(self.man, "零下两度徒步准备什么？")
            self.assertIn(CARD["content"], self.call(MAN)["prompt"])
            self.assertTrue(self.call(MAN)["meta"]["_ephemeral_session"])
            answer = [message for message in await self.messages(self.man) if message[1] == MAN][-1]
            with patch("steward_tools.prepare", AsyncMock()) as tool:
                response = await rooms.regenerate_chatroom_message(answer[0], rooms.MsgRegenerate())
                await asyncio.wait_for(self.events(response), timeout=20)
                await self.settle()
                self.assertIn(CARD["content"], self.call(MAN)["prompt"])
                tool.assert_not_awaited()
            with patch.dict(os.environ, AIONSHOME_STEWARD_ID=CHE):
                self.assertFalse(await life.recall(MAN, self.man, "爬山"))
                with self.assertRaises(HTTPException):
                    await library.detail(self.man, mid)
        with self.assertRaises(HTTPException):
            await library.detail(room2, mid)
        with self.assertRaises(residents.IdentityError):
            await chatroom.recall_chatroom_memories("爬山", self.man, memory_store.steward_life_scope(MAN, self.man))

    async def test_edit_delete_and_pending_vector(self):
        await self.collect()
        with patch.object(resident_memory, "get_embedding", AsyncMock(return_value=[1.0, 0.0])):
            await self.extract([dict(CARD)])
        item, = await self.get_items()
        mid = item["id"]
        with patch.object(chatroom, "get_embedding", AsyncMock(return_value=[1.0, 0.0])):
            history, _ = await chatroom.scene_group_context(
                MAN, self.man, 30, scene=scenes.DIRECT, participants=(MAN,),
                query_text="冬天要去爬山", steward_turn=True,
            )
        self.assertTrue(any("_steward_life_card" in message for message in history))
        await library.edit_card(self.man, mid, library.CardEdit(
            title="保暖提醒", content="修正：长时间待在寒风中才需要保暖手套。", scenarios="徒步", revision=1,
        ))
        self.assertFalse(any("_steward_life_card" in message for message in
                             await life.fresh_context(history, MAN, self.man)))
        vector, = await self.rows("SELECT embedding FROM chatroom_memories WHERE id=?", (mid,))
        self.assertIsNone(vector[0])
        self.assertTrue(await self.rows("SELECT 1 FROM memory_pending_vectors WHERE memory_id=?", (mid,)))
        async with self.connect() as db:
            await db.execute("UPDATE memory_pending_vectors SET last_attempt_at=0 WHERE memory_id=?", (mid,))
            await db.commit()
        embedder = AsyncMock(return_value=[0.0, 1.0])
        result = await backfill_missing_vectors(self.connect, "chatroom", embed_fn=embedder)
        self.assertEqual(result["filled"], 1)
        embedder.assert_awaited_once_with("修正：长时间待在寒风中才需要保暖手套。")
        with self.assertRaisesRegex(HTTPException, "已在别处修改"):
            await library.remove_card(self.man, mid, revision=1)
        await library.remove_card(self.man, mid, revision=2)
        (await self.extract([])).assert_not_called()
        self.assertEqual(len(await self.messages(self.man)), 2)
        self.assertEqual(await self.get_items(), [])
        self.assertFalse(await self.rows("SELECT 1 FROM memory_pending_vectors WHERE memory_id=?", (mid,)))

    async def test_source_edit_revokes_inflight_and_does_not_resurrect(self):
        await self.collect()
        source, _, original = (await self.messages(self.man))[0]
        started, release = asyncio.Event(), asyncio.Event()

        async def late_answer(prompt):
            started.set()
            await asyncio.wait_for(release.wait(), timeout=8)
            return {"cards": [dict(CARD)]}

        with patch.object(life_diary, "_call_model", late_answer):
            task = asyncio.create_task(life.run_due())
            try:
                await asyncio.wait_for(started.wait(), timeout=8)
                await rooms.update_message(source, rooms.MsgUpdate(original=original, content="原消息写错了。"))
                await rooms.update_message(source, rooms.MsgUpdate(original="原消息写错了。", content=original))
            finally:
                release.set()
                await asyncio.wait_for(task, timeout=8)
        self.assertEqual(await self.get_items(), [])
        self.assertEqual([r[0] for r in await self.rows(
            "SELECT status FROM life_diary_jobs WHERE scope=? ORDER BY source_ts", (life.PREFIX + MAN,)
        )], ["skipped", "pending"])
        await self.extract([dict(CARD, sources=[0])])
        item, = await self.get_items()
        mid = item["id"]
        source2 = (await self.messages(self.man))[1][0]
        await rooms.delete_message(source2)
        detail = await library.detail(self.man, mid)
        self.assertFalse(detail["item"]["valid"])
        self.assertEqual(detail["sources"], [])
        self.assertEqual(detail["missing_sources"], 1)
        self.assertFalse(await life.recall(MAN, self.man, "冬季"))

    async def test_parallel_retry_zero_and_original_tasks_are_separate(self):
        await self.collect()
        bad = await self.extract([dict(CARD, sources=[9])])
        bad.assert_awaited_once()
        self.assertFalse(await self.get_items())
        model = AsyncMock(return_value={"items": [{"i": 0}, {"i": 1}]})
        with patch.object(life_diary, "_call_model", model):
            await steward.daily()
        model.assert_awaited_once()
        self.assertEqual([r[0] for r in await self.rows(
            "SELECT status FROM life_diary_jobs WHERE scope=? ORDER BY source_ts", ("steward:" + MAN,)
        )], ["done", "done"])
        async with self.connect() as db:
            await db.execute("UPDATE life_diary_jobs SET next_attempt_at=0 WHERE scope=?", (life.PREFIX + MAN,))
            await db.commit()
        same_result = {"cards": [dict(CARD)]}
        both_started = asyncio.Event()
        calls = 0

        async def concurrent_models(_prompt):
            nonlocal calls
            calls += 1
            if calls == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=10)
            return same_result

        with patch.object(life_diary, "_call_model", concurrent_models):
            await asyncio.gather(life.run_due(), life.run_due())
        self.assertEqual(same_result, {"cards": [CARD]})
        self.assertEqual(len(await self.get_items()), 1)
        await self.send(self.man, "嗯嗯", record_only=True)
        (await self.extract([])).assert_awaited_once()
        (await self.extract([])).assert_not_awaited()

    async def test_switch_off_and_normal_digest(self):
        with patch.object(life_diary, "enabled", return_value=False):
            await self.send(self.man, "旧消息，不做回填", record_only=True)
            (await self.extract([])).assert_not_awaited()
        preference = "个人偏好：每次住酒店都想要安静的房间。"
        await self.send(self.man, preference, record_only=True,
                        voice_attachments=[{"type": "voice", "url": "/uploads/synthetic.wav",
                                            "duration": 3, "transcript": preference}])
        with patch.object(life_diary, "enabled", return_value=False):
            (await self.extract([])).assert_not_awaited()
        self.assertEqual(len(await self.rows(
            "SELECT 1 FROM life_diary_jobs WHERE scope=?", (life.PREFIX + MAN,)
        )), 1)
        model = await self.extract([])
        self.assertIn(preference, model.call_args.args[0])
        self.assertNotIn("synthetic.wav", model.call_args.args[0])
        self.assertNotIn("旧消息，不做回填", model.call_args.args[0])
        with self.assertRaises(HTTPException):
            await rooms.trigger_digest(self.man)
        generic = AsyncMock()
        result = await resident_memory.digest(MAN, minimum=1, call_model=generic)
        generic.assert_not_called()
        self.assertEqual(result["processed"], 0)
        async with self.connect() as db:
            version = (await scenes.roster(db, self.man)).version
        with patch.object(resident_memory, "get_embedding", AsyncMock()) as normal_embedding:
            written = await resident_memory.write_explicit(
                MAN, self.man, version=version, reply_msg_id="not-a-source", trigger_msg_id=None,
                items=[("long_term", "普通显式记忆不接管家私聊")],
            )
        self.assertEqual(written, [])
        normal_embedding.assert_not_awaited()

    async def test_fact_record_category_recall_prompt_and_diary_coexistence(self):
        note = "今天把厨房净水器滤芯换了，型号 RO-400，花了 320 元，明天提醒我登记保修。"
        await self.send(self.man, note, record_only=True)
        fact_card = {
            "title": "更换厨房净水器滤芯",
            "category": "事务记录",
            "content": "2026-12-20 更换厨房净水器滤芯，型号 RO-400，花费 320 元。",
            "scenarios": "净水器、滤芯、RO-400、换芯记录",
            "sources": [0],
        }
        with patch.object(resident_memory, "get_embedding", AsyncMock(return_value=[1.0, 0.0])):
            model = await self.extract([dict(fact_card)])
        prompt_sent = model.call_args.args[0]
        self.assertIn("事务记录", prompt_sent)
        self.assertIn("不强求提炼经验", prompt_sent)
        self.assertIn("尚未执行的计划", prompt_sent)

        listed = await library.list_cards(self.man, category="事务记录")
        self.assertIn("事务记录", listed["categories"])
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["category"], "事务记录")
        self.assertEqual((await library.list_cards(self.man, q="RO-400"))["total"], 1)

        with patch.object(chatroom, "get_embedding", AsyncMock(return_value=[1.0, 0.0])):
            found = await life.recall(MAN, self.man, "净水器滤芯什么时候换的")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["category"], "事务记录")
            self.assertEqual(found[0]["title"], "更换厨房净水器滤芯")
            history, _ = await chatroom.scene_group_context(
                MAN, self.man, 30, scene=scenes.DIRECT, participants=(MAN,),
                query_text="上次换净水器滤芯花了多少钱？", steward_turn=True,
            )
        injected = [m["content"] for m in history if "_steward_life_card" in m]
        self.assertEqual(len(injected), 1)
        self.assertIn("[管家生活记忆 · 事务记录 · 记录于 ", injected[0])
        self.assertIn("已发生的历史事务记录", injected[0])
        self.assertIn("勿与未执行计划混淆", injected[0])

        # 原有事务日记与提醒链路不受影响，仍独立写入 -事务 目录。
        diary_model = AsyncMock(return_value={"items": [{
            "i": 0, "fact": "今天把厨房净水器滤芯换了，型号 RO-400，花了 320 元",
            "action": "add", "task": "登记保修", "at": "", "target": "",
        }]})
        with patch.object(life_diary, "_call_model", diary_model):
            await steward.daily()
        diary_files = list((self.tmp_root / "diary-事务" / MAN).rglob("*.md"))
        self.assertEqual(len(diary_files), 1)
        self.assertIn("厨房净水器滤芯", diary_files[0].read_text(encoding="utf-8"))

    async def test_only_source_consumption_is_idempotent(self):
        first = "2026-12-20 更换滤芯 RO-400，花费32.5元。"
        facts = [first, first, first.replace("32.5", "325"), first.replace("32.5", "-32.5"),
                 first.replace("RO-400", "RO400"), first.replace("12-20", "12-21")]
        await self.send(self.man, "；".join(facts), record_only=True)
        cards = [dict(CARD, title="换滤芯", category="事务记录", content=text, sources=[0]) for text in facts]
        await self.extract(cards)
        self.assertCountEqual([item["content"] for item in await self.get_items()], facts)
        await self.send(self.man, "另一次陈述", record_only=True)
        model = await self.extract(cards[:1])
        prompt = model.call_args.args[0]
        self.assertNotIn("已有记忆卡", prompt)
        self.assertNotIn(first, prompt)
        self.assertIn("另一次陈述", prompt)
        items = await self.get_items()
        self.assertCountEqual([item["content"] for item in items], facts + [first])
        sources = [(await library.detail(self.man, item["id"]))["sources"] for item in items]
        self.assertEqual(sorted(len(rows) for rows in sources), [1] * 7)
        first_msg, second_msg = await self.messages(self.man)
        self.assertCountEqual([rows[0]["id"] for rows in sources], [first_msg[0]] * 6 + [second_msg[0]])
        hits = await life.recall(MAN, self.man, "滤芯", lookup=True)
        self.assertCountEqual([item["content"] for item in hits], facts + [first])
        (await self.extract(cards)).assert_not_awaited()

    async def test_long_input_full_retry_without_partial_commit(self):
        text = "甲" * 50 + "中间保修编号AB-12。" + "乙" * 50
        await self.send(self.man, text, record_only=True)
        self.enterContext(patch.object(life, "INPUT_CHARS", 40))
        result = {"cards": [dict(CARD, sources=[0])]}
        with patch.object(life_diary, "_call_model", AsyncMock(side_effect=[result, ValueError()])):
            await life.run_due()
        self.assertFalse(await self.get_items())
        async with self.connect() as db:
            await db.execute("UPDATE life_diary_jobs SET next_attempt_at=0 WHERE scope=?", (life.PREFIX + MAN,))
            await db.commit()
        model = await self.extract(result["cards"])
        parts = [json.loads(call.args[0].split("主人消息：\n")[-1])[0]["主人原话"] for call in model.await_args_list]
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(len(part) <= 40 for part in parts))
        self.assertEqual(len(await self.get_items()), len(parts))
        (await self.extract([])).assert_not_awaited()

    async def test_model_lookup_through_direct_stream(self):
        await self.send(self.man, "多笔维修", record_only=True)
        cards = [dict(CARD, sources=[0], content="维修费" + "甲" * 1180 + f"尾款{i}元") for i in range(6)]
        with patch.object(resident_memory, "get_embedding", AsyncMock(return_value=[1., 0.])):
            await self.extract(cards)
        with patch.object(chatroom, "get_embedding", AsyncMock(return_value=[0., 1.])):
            self.assertFalse(await life.recall(MAN, self.man, "晚上好"))
        self.script[MAN] = "回查生活记忆：维修费|尾款"
        with patch.object(chatroom, "get_embedding", AsyncMock(return_value=[1., 0.])):
            await self.send(self.man, "逐笔回查维修开销")
        turns = [call["prompt"] for call in self.calls if call["actor"] == MAN]
        self.assertEqual(len(turns), 2)
        self.assertEqual(sum(card["content"] in turns[0] for card in cards), 4)
        for card in cards:
            self.assertEqual(turns[1].count(card["content"]), 1)
        self.assertNotIn("回查生活记忆：", str(await self.messages(self.man)))

    async def test_lookup_revoked_source_and_window_isolation(self):
        await self.collect()
        await self.extract([dict(CARD)])
        other = (await self.open_dm(MAN))["id"]
        self.assertFalse(await life.recall(MAN, other, "手套", lookup=True))
        source = (await self.messages(self.man))[0][0]
        prior = await life.recall(MAN, self.man, "手套", lookup=True)
        self.assertEqual(len(prior), 1)
        calls = []

        async def generate(history):
            calls.append(history)
            if len(calls) == 1:
                await rooms.delete_message(source)
                yield "回查生活"
                yield "记忆：手套"
            else:
                yield "资料不足"

        output = [chunk async for chunk in life.stream_with_lookup(
            life.card_blocks(prior, 6000), MAN, self.man, "", generate)]
        self.assertEqual(output, ["资料不足"])
        self.assertNotIn(CARD["content"], str(calls[1]))

    async def test_long_lookup_never_saved_as_reply(self):
        self.script[MAN] = "回查生活记忆：" + "内部检索词" * 150
        await self.send(self.man, "查一下过去的开销")
        turns = [call["prompt"] for call in self.calls if call["actor"] == MAN]
        self.assertEqual(len(turns), 2)
        self.assertIn("检索请求过长", turns[1])
        self.assertNotIn("内部检索词", turns[1])
        self.assertNotIn("回查生活记忆", str(await self.messages(self.man)))

        async def repeated(history):
            yield "回查生活"
            yield "记忆:" + "内部检索词" * 150

        output = [c async for c in life.stream_with_lookup([], MAN, self.man, "", repeated)]
        self.assertEqual(output, ["这次没能完成回查，请稍后重试。"])

    async def test_lookup_database_error_keeps_other_results(self):
        await self.collect()
        await self.extract([dict(CARD)])
        original = life.recall

        async def search(actor, room, query, **kwargs):
            if query == "维修费":
                raise life.aiosqlite.OperationalError("database is locked")
            return await original(actor, room, query, **kwargs)

        self.script[MAN] = "回查生活记忆：维修费|手套"
        with patch.object(life, "recall", search):
            await self.send(self.man, "帮我回查两件事")
        turns = [call["prompt"] for call in self.calls if call["actor"] == MAN]
        self.assertEqual(len(turns), 2)
        self.assertNotIn(CARD["content"], turns[0])
        self.assertIn(CARD["content"], turns[1])
        self.assertIn("结果可能不全", turns[1])
        self.assertNotIn("database is locked", turns[1])
        self.assertEqual((await self.messages(self.man))[-1][1], MAN)
