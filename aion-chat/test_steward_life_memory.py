"""走真实直聊存储、来源变更、专属召回与管理路由，只替换模型和向量服务。"""
import asyncio
from datetime import datetime, timedelta
import os
import re
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import chatroom
import life_diary
import memory_store
from memory_vectors import backfill_missing_vectors
import resident_memory
import residents
import resident_scenes as scenes
import steward
import steward_life_memory as life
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
        await self.send(self.man, "验证码 123456", record_only=True)
        spoken_codes = (
            "验证码 123 456", "验证码 幺二八五六三", "验证码 幺二八，五六三",
            "动态码、幺两拐、洞勾三", "验证码（幺两八，五六三）",
            "验证码：\n123 456", "短信码\n七六五\n四三二",
        )
        for otp in spoken_codes:
            await self.send(self.man, otp, record_only=True, voice_attachments=[
                {"type": "voice", "url": "/uploads/otp.wav", "duration": 3, "transcript": otp},
            ])
        with patch.object(life_diary, "enabled", return_value=False):
            (await self.extract([])).assert_not_awaited()
        self.assertEqual(len(await self.rows(
            "SELECT 1 FROM life_diary_jobs WHERE scope=?", (life.PREFIX + MAN,)
        )), 1)
        model = await self.extract([])
        self.assertIn(preference, model.call_args.args[0])
        self.assertNotIn("synthetic.wav", model.call_args.args[0])
        self.assertNotIn("旧消息，不做回填", model.call_args.args[0])
        self.assertNotIn("123456", model.call_args.args[0])
        for otp in spoken_codes:
            self.assertNotIn(otp, model.call_args.args[0])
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

    async def test_older_queue_and_model_output_cannot_supply_credentials(self):
        lesson = "登录时没收到验证码。12306 改签前要先查看余票。"
        await self.send(self.man, lesson, record_only=True)
        otp = "短信码：\n（幺二八，五六三）"
        # 模拟防护更新前残留的一条异形来源，不放宽真实入队实现。
        with patch.object(life, "_CREDENTIAL", re.compile(r"(?!)")):
            await self.send(self.man, otp, record_only=True)
        model = await self.extract([dict(CARD, content=otp, sources=[0])])
        model.assert_awaited_once()
        self.assertIn(lesson, model.call_args.args[0])
        self.assertNotIn(otp, model.call_args.args[0])
        self.assertEqual(await self.get_items(), [])
        marks = await self.rows("SELECT status,attempts FROM life_diary_jobs WHERE scope=?", (life.PREFIX + MAN,))
        self.assertEqual([tuple(row) for row in marks], [("pending", 1), ("pending", 1)])
        async with self.connect() as db:
            await db.execute("UPDATE life_diary_jobs SET next_attempt_at=0 WHERE scope=?", (life.PREFIX + MAN,))
            await db.commit()
        await self.extract([dict(CARD, category="办事经验", content=lesson, sources=[0])])
        item, = await self.get_items()
        self.assertEqual(item["content"], lesson)
