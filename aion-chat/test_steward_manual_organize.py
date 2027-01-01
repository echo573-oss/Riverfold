"""管家私聊统一「立即整理」定向回归测试。

覆盖：
1. 点击一次独立触发生活记忆整理与事务日记整理，不受定时点限制，分别返回结果并产出真实卡片/日记/提醒/回执；
2. 已整理记录在后续自动整理中不重复处理；手动整理后新发消息仍由当天后续自动整理接管；
3. 单条链路失败不阻塞另一条链路，各自独立汇报；
4. 与正在运行的定时任务协同防重（不产出重复卡片与重复日记）；
5. 非管家房间 404、生活日记开关关闭 409、空队列友好提示、普通居民记忆不受影响；
6. 前端管家设置入口与接口路径核对。
"""
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import life_diary
import resident_memory
import steward
import steward_life_memory as life
from routes import steward_life_memory as steward_routes
from test_resident_direct import CHE, MAN, _DirectCase

CARD = {
    "title": "净水器换芯经验",
    "category": "办事经验",
    "content": "RO 滤芯每年换一次，官方渠道买更稳。",
    "scenarios": "净水器 滤芯 换芯",
    "sources": [0],
}


class NextDay(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(days=1)


class StewardManualOrganizeTests(_DirectCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.diary_root = self.tmp_root / "diary"
        self.enterContext(patch.dict("os.environ", {
            "AIONSHOME_STEWARD_ID": MAN,
            "AIONSHOME_LIFE_DIARY_ROOT": str(self.diary_root),
        }))
        self.enterContext(patch.object(life_diary, "enabled", return_value=True))
        # 默认把定时点设到未来，验证手动整理不受定时时间限制
        future = datetime.now() + timedelta(hours=3)
        self.enterContext(patch.object(life_diary, "_daily_moment", return_value=(future.hour, future.minute)))
        self.enterContext(patch.object(resident_memory, "_vector", AsyncMock(return_value=(None, ""))))
        await life_diary.ensure_schema()

    async def test_manual_organize_runs_both_pipelines_and_bridges_cleanly_with_auto(self):
        due_at = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d 09:00")
        await self.send(self.man, f"今天换了净水器滤芯，{due_at}提醒我复查水压", record_only=True)

        async def fake_model(prompt_text: str):
            if "你提炼主人的私人生活记忆" in prompt_text:
                return {"cards": [dict(CARD)]}
            return {"items": [{
                "i": 0,
                "archive": [],
                "fact": "今天换了净水器滤芯",
                "action": "add",
                "task": "复查水压",
                "at": due_at,
                "target": "",
                "ask": "",
                "resolves": "",
            }]}

        model = AsyncMock(side_effect=fake_model)
        with patch.object(life_diary, "_call_model", model):
            result = await steward_routes.organize_steward_now(self.man)

        self.assertTrue(result["ok"])
        self.assertEqual(result["life_memory"]["status"], "done")
        self.assertEqual(result["life_memory"]["processed_messages"], 1)
        self.assertEqual(result["life_memory"]["created_cards"], 1)
        self.assertEqual(result["transaction_diary"]["status"], "done")
        self.assertEqual(result["transaction_diary"]["processed_messages"], 1)
        self.assertEqual(result["transaction_diary"]["diary_written"], 1)
        self.assertTrue(result["transaction_diary"]["receipt_sent"])
        self.assertEqual(model.await_count, 2)

        # 真实落盘与落库验证：生活记忆卡、事务日记文件、提醒日程、聊天室回执
        listed = await steward_routes.list_cards(self.man)
        self.assertEqual(len(listed["items"]), 1)
        self.assertEqual(listed["items"][0]["title"], "净水器换芯经验")
        diary_files = list(steward.transaction_root().rglob("*.md"))
        self.assertEqual(len(diary_files), 1)
        self.assertIn("今天换了净水器滤芯", diary_files[0].read_text(encoding="utf-8"))
        schedules = await self.rows("SELECT content, trigger_at, status FROM schedules WHERE type='steward'")
        self.assertEqual([tuple(r) for r in schedules], [("复查水压", due_at, "active")])
        msgs = await self.messages(self.man)
        self.assertTrue(any(s == "system" and "事务整理" in c and "复查水压" in c for _, s, c in msgs))

        # 手动整理不应提前写死当天自动定时的完成标记
        self.assertNotEqual(await life_diary._get_state("steward:" + MAN), datetime.now().date().isoformat())

        # 手动整理后继续发新消息：到达当天定时点时，自动整理只处理新消息，不重复处理已整理过的第一条
        await self.send(self.man, "下午续费了宽带一年", record_only=True)
        seen_prompts: list[str] = []

        async def auto_model_fn(prompt_text: str):
            seen_prompts.append(prompt_text)
            if "你提炼主人的私人生活记忆" in prompt_text:
                return {"cards": [{**CARD, "title": "宽带续费", "category": "事务记录", "content": "续费了宽带一年"}]}
            return {"items": [{"i": 0, "archive": [], "fact": "续费了宽带一年", "action": ""}]}

        after_auto_model = AsyncMock(side_effect=auto_model_fn)
        with (
            patch.object(life_diary, "_daily_moment", return_value=(0, 0)),
            patch.object(life, "datetime", NextDay),
            patch.object(life_diary, "_call_model", after_auto_model),
        ):
            await life.run_due()
            await steward.daily()
            # 再次触发自动整理：已全部完成，模型不再被调用
            await life.run_due()
            await steward.daily()
        self.assertEqual(after_auto_model.await_count, 2)
        self.assertTrue(all("下午续费了宽带一年" in p for p in seen_prompts))
        self.assertTrue(all("净水器滤芯" not in p for p in seen_prompts))
        self.assertEqual(len((await steward_routes.list_cards(self.man))["items"]), 2)
        self.assertIn("续费了宽带一年", diary_files[0].read_text(encoding="utf-8"))

    async def test_one_pipeline_failure_does_not_block_the_other(self):
        await self.send(self.man, "买了两袋猫粮", record_only=True)

        async def partial_fail_model(prompt_text: str):
            if "你提炼主人的私人生活记忆" in prompt_text:
                raise RuntimeError("life memory boom")
            return {"items": [{"i": 0, "archive": [], "fact": "买了两袋猫粮", "action": ""}]}

        with patch.object(life_diary, "_call_model", AsyncMock(side_effect=partial_fail_model)):
            result = await steward_routes.organize_steward_now(self.man)

        self.assertTrue(result["ok"])
        self.assertEqual(result["life_memory"]["status"], "failed")
        self.assertEqual(result["transaction_diary"]["status"], "done")
        self.assertEqual(result["transaction_diary"]["diary_written"], 1)
        self.assertEqual(len((await steward_routes.list_cards(self.man))["items"]), 0)
        diary_files = list(steward.transaction_root().rglob("*.md"))
        self.assertIn("买了两袋猫粮", diary_files[0].read_text(encoding="utf-8"))

    async def test_concurrent_auto_task_does_not_duplicate_work(self):
        await self.send(self.man, "换了空调滤网", record_only=True)

        started = asyncio.Event()
        release = asyncio.Event()
        life_calls = 0
        steward_calls = 0

        async def gated_model(prompt_text: str):
            nonlocal life_calls, steward_calls
            if "你提炼主人的私人生活记忆" in prompt_text:
                life_calls += 1
                started.set()
                await asyncio.wait_for(release.wait(), timeout=5)
                return {"cards": [dict(CARD, title="空调滤网保养")]}
            steward_calls += 1
            return {"items": [{"i": 0, "archive": [], "fact": "换了空调滤网", "action": ""}]}

        with (
            patch.object(life_diary, "_daily_moment", return_value=(0, 0)),
            patch.object(life, "datetime", NextDay),
            patch.object(life_diary, "_call_model", AsyncMock(side_effect=gated_model)),
        ):
            auto_task = asyncio.create_task(life.run_due())
            life_diary._life_batch = auto_task
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                manual_task = asyncio.create_task(steward_routes.organize_steward_now(self.man))
                await asyncio.sleep(0.05)
                release.set()
                await auto_task
                result = await manual_task
            finally:
                life_diary._life_batch = None

        self.assertEqual(life_calls, 1)
        self.assertEqual(steward_calls, 1)
        self.assertEqual(result["life_memory"]["status"], "empty")
        self.assertEqual(result["transaction_diary"]["status"], "done")
        self.assertEqual(len((await steward_routes.list_cards(self.man))["items"]), 1)

    async def test_guards_empty_disabled_and_non_steward_rooms(self):
        # 空队列友好反馈
        empty = await steward_routes.organize_steward_now(self.man)
        self.assertTrue(empty["ok"])
        self.assertEqual(empty["life_memory"]["status"], "empty")
        self.assertEqual(empty["transaction_diary"]["status"], "empty")

        # 非管家单聊/Lumi单聊/群聊均返回 404
        for non_steward in (self.che, "d", "g"):
            with self.subTest(room=non_steward), self.assertRaises(HTTPException) as ctx:
                await steward_routes.organize_steward_now(non_steward)
            self.assertEqual(ctx.exception.status_code, 404)

        # 生活日记开关关闭返回 409
        with patch.object(life_diary, "enabled", return_value=False):
            with self.assertRaises(HTTPException) as ctx:
                await steward_routes.organize_steward_now(self.man)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn("生活日记", ctx.exception.detail)

        # 普通居民记忆卡未被触碰
        self.assertEqual(await self.rows("SELECT id FROM chatroom_memories WHERE scope=?", (CHE,)), [])

    def test_frontend_settings_entry_wiring(self):
        root = Path(__file__).parent / "static"
        html = (root / "chatroom.html").read_text(encoding="utf-8")
        js = (root / "chatroom.js").read_text(encoding="utf-8")
        self.assertIn('id="fieldStewardOrganize"', html)
        self.assertIn('id="stewardOrganizeBtn"', html)
        self.assertIn('onclick="crOrganizeStewardNow()"', html)
        self.assertIn("async function crOrganizeStewardNow()", js)
        self.assertIn("/steward/organize", js)


if __name__ == "__main__":
    unittest.main()
