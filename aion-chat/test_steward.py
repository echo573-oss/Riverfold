"""隔离房间、真实补读及调度；只替换外部服务。"""
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import life_diary
import schedule
import steward
import steward_tools
from test_resident_direct import _DirectCase, MAN


class StewardTests(_DirectCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.dict(os.environ, AIONSHOME_STEWARD_ID=MAN,
                                    AIONSHOME_LIFE_DIARY_ROOT=str(self.tmp_root / "diary")))
        self.enterContext(patch.object(life_diary, "enabled", return_value=True))
        self.enterContext(patch.object(schedule, "DB_PATH", self.db_path))
        self.enterContext(patch.object(life_diary, "_daily_moment", return_value=(0, 0)))
        await life_diary.ensure_schema()

    async def test_record(self):
        cursor = (await self.replay())[-1]['sync_seq']
        with patch("resident_runtime.resident_route", side_effect=AssertionError):
            await self.send(self.man, "今天收到了卡", record_only=True, attachments=["/uploads/a.jpg"])
        self.assertEqual(self.calls, [])
        self.assertEqual((await self.messages(self.man))[0][2], "今天收到了卡")
        self.assertIn("/uploads/a.jpg", (await self.rows("SELECT attachments FROM chatroom_messages"))[0][0])
        self.assert_live_equals_replay(self.room_frames(), await self.replay(cursor))
        self.assertFalse(await life_diary._pending_jobs())
        for other in (self.che, "g", "d"):
            with self.assertRaises(HTTPException):
                await self.send(other, "不允许", record_only=True)
        await self.send(self.man, "刚记了什么？")
        self.assertIn("本窗口最近待整理", self.call(MAN)["prompt"])

    async def test_research(self):
        root = self.tmp_root / "事务"
        root.mkdir()
        from mcp.server.fastmcp import FastMCP
        from mcp.shared.memory import create_connected_server_and_client_session
        from routes import chatroom

        server = FastMCP("Vault")

        @server.tool()
        def vault_write(path: str, content: str, overwrite: bool):
            assert not overwrite and path == "事务/优惠.md"
            with (root / "优惠.md").open("x", encoding="utf8") as out:
                out.write(content)
            return dict(path=path, created=True)

        @server.tool()
        def vault_append(path: str, content: str):
            assert path == "事务/优惠.md"
            with (root / "优惠.md").open("a", encoding="utf8") as out:
                out.write(content)
            return dict(path=path)

        @server.tool()
        def vault_read(path: str):
            assert path == "事务/优惠.md"
            return dict(path=path, content=(root / "优惠.md").read_text(encoding="utf8"))

        @server.tool()
        def vault_search(query: str, path_prefix: str):
            assert path_prefix == "事务/" and query == "优惠"
            return dict(matches=[dict(path="事务/优惠.md"), dict(path="事务外/秘密.md"),
                                 dict(path=r"事务\旧优惠.md"), dict(path=r"事务\..\秘密.md"),
                                 dict(path=r"事务\下级\秘密.md")])

        async def ask(text):
            await self.events(await chatroom.send_message(self.man, chatroom.MsgSend(content=text)))

        manager = steward_tools.mcp_manager
        web = AsyncMock(return_value={"results": [{"url": "https://example.org", "content": "额度原文"}]})
        async with create_connected_server_and_client_session(server, read_timeout_seconds=timedelta(seconds=5)) as session:
            self.enterContext(patch.dict(manager._connections, Vault=dict(session=session, tools=[])))
            self.enterContext(patch.object(manager, "list_servers", return_value=[dict(name="Vault", enabled=True)]))
            self.enterContext(patch("capabilities.is_capability_enabled", return_value=True))
            self.enterContext(patch("web_search.tavily_api_key", return_value="synthetic"))
            self.enterContext(patch("web_search._post_tavily", web))
            self.script[MAN] = "免费额度一百次"
            await ask("联网：活动\n读网页：https://example.org\n归档：优惠")
            self.assertEqual(web.await_count, 2)
            self.assertIn("额度原文", self.call(MAN)["prompt"])
            self.script[MAN] = "需申请"
            await ask("追加：优惠")
            self.assertEqual((root / "优惠.md").read_text(encoding="utf8"), "免费额度一百次需申请")
            await ask("查笔记：优惠\n读笔记：优惠")
            self.assertIn("免费额度一百次需申请", self.call(MAN)["prompt"])
            self.assertIn("事务/优惠.md", self.call(MAN)["prompt"])
            self.assertIn("事务/旧优惠.md", self.call(MAN)["prompt"])
            self.assertNotIn("秘密.md", self.call(MAN)["prompt"])
            for bad in ["../秘密", r"..\秘密", "/绝对路径", "a:b"]:
                with self.assertRaises(ValueError):
                    await steward_tools.prepare(self.man, "归档：" + bad, [])

    async def batch(self, items):
        await life_diary._set_state("steward:" + MAN, "")
        with patch.object(life_diary, "_call_model", AsyncMock(return_value=dict(items=items))) as model:
            await steward.daily()
            await steward.daily()
            self.assertEqual(model.await_count, int(bool(items)))

    async def test_batch_and_tick(self):
        at = (datetime.now() + timedelta(days=14)).strftime("%Y-%m-%d 09:00")
        for text in ["今天领到了优惠，续费前提醒我取消", f"今天收到了卡，{at}提醒我激活新卡",
                     "三天后09:00提醒我交水费"]:
            await self.send(self.man, text, record_only=True)
        later = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d 09:00")
        items = [dict(i=0, fact="今天领到了优惠", action="add", task="取消", at=at),
                 dict(i=1, fact="今天收到了卡", action="add", task="激活新卡", at=at),
                 dict(i=2, fact="", action="add", task="交水费", at=later)]
        with patch.object(life_diary, "_write_diary", side_effect=OSError):
            await self.batch(items)
        self.assertEqual(len(await self.rows("SELECT id FROM schedules")), 2)
        with patch.object(life_diary, "_call_model", AsyncMock()) as sentinel:
            await steward.daily(startup=True)
            await steward.daily(startup=True)
            sentinel.assert_not_called()
        self.assertFalse((self.tmp_root / "diary").exists())
        path, = self.tmp_root.rglob("*.md")
        self.assertEqual(path.read_text(encoding="utf8").count("今天领到了优惠"), 1)
        rows = dict(await self.rows("SELECT content,id FROM schedules"))
        self.assertEqual(set(rows), {"激活新卡", "交水费"})
        self.assertEqual(len(await self.rows("SELECT id FROM schedules")), 2)
        self.assertEqual(await schedule.get_active_schedules(), [])
        await self.send(self.man, "取消激活新卡的提醒", record_only=True)
        await self.send(self.man, f"把交水费的提醒改到{at}", record_only=True)
        await self.batch([dict(i=0, action="cancel", target=rows["激活新卡"]),
                          dict(i=1, action="move", target=rows["交水费"], at=at)])
        self.assertEqual([tuple(r) for r in await self.rows("SELECT content,trigger_at FROM schedules WHERE status='active'")],
                         [("交水费", at)])
        async with self.connect() as db:
            await db.execute("UPDATE schedules SET trigger_at='2000-01-01 00:00'")
            await db.commit()
        for _ in range(2):
            await schedule.ScheduleManager()._tick()
        self.assertEqual([tuple(r) for r in await self.rows("SELECT room_id,content FROM chatroom_messages WHERE sender='system'")],
                         [(self.man, "提醒 · 交水费")])
        self.assertEqual(self.calls, [])

    async def test_reminder_failure_and_fact_boundary(self):
        at = (datetime.now() + timedelta(days=60)).strftime("%Y-%m-%d 09:00")
        await self.send(self.man, f"今天领到了优惠，{at}提醒我决定是否取消", record_only=True)
        await self.send(self.man, "如果今天买了保险就好了", record_only=True)
        with patch.object(steward, "apply_action", side_effect=OSError):
            await self.batch([dict(i=0, fact="今天领到了优惠", action="add", task="决定是否取消", at=at),
                              dict(i=1, fact="今天买了保险")])
        path, = self.tmp_root.rglob("*.md")
        self.assertIn("今天领到了优惠", path.read_text(encoding="utf8"))
        self.assertNotIn("保险", path.read_text(encoding="utf8"))
        with patch.object(life_diary, "_write_diary", AsyncMock()) as writer:
            await self.batch([])
            writer.assert_not_called()
        self.assertEqual(len(await self.rows("SELECT id FROM schedules")), 1)
        await self.send(self.man, "有哪些待触发提醒？")
        self.assertIn(at, self.call(MAN)["prompt"])

    async def test_cancel_inside_task_is_not_authority_to_delete(self):
        at = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d 10:00")
        task = "决定是否取消会员"
        await self.send(self.man, f"{at}提醒我{task}", record_only=True)
        await self.batch([dict(i=0, action="add", task=task, at=at)])
        sid, = (await self.rows("SELECT id FROM schedules"))[0]
        # 故意让哨兵把事项里的“取消”误认成撤销指令。
        await self.send(self.man, f"下个月续费前提醒我{task}", record_only=True)
        await self.batch([dict(i=0, action="cancel", target=sid)])
        self.assertEqual((await self.rows("SELECT status FROM schedules"))[0][0], "active")
        await self.send(self.man, f"取消{task}的提醒", record_only=True)
        await self.batch([dict(i=0, action="cancel", target=sid)])
        self.assertEqual((await self.rows("SELECT status FROM schedules"))[0][0], "cancelled")
