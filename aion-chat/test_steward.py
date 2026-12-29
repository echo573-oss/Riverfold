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
        system = await self.rows("SELECT id,room_id,content FROM chatroom_messages WHERE sender='system' ORDER BY seq")
        self.assertEqual(len(system), 3)
        self.assertTrue(all(room == self.man for _, room, _ in system))
        self.assertIn("请补充", system[0][2])
        self.assertIn("已设置", system[0][2])
        self.assertIn("已取消", system[1][2])
        self.assertIn("已改期", system[1][2])
        self.assertEqual(system[2][2], "提醒 · 交水费")
        from routes.message_notifications import recent_steward_reminders, latest_incoming_messages
        from fastapi import Response
        self.assertEqual(await recent_steward_reminders(Response()),
                         [dict(id=system[2][0], room_id=self.man, sender="system")])
        self.assertEqual((await latest_incoming_messages(Response()))["latest"][0]["id"], system[2][0])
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
            # 退避窗口内再次 daily 不提前重试。
            await self.batch([])
            self.assertEqual(len(await self.rows("SELECT id FROM schedules")), 0)
            async with self.connect() as db:
                await db.execute("UPDATE life_diary_jobs SET next_attempt_at=0")
                await db.commit()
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

    async def test_edit_unprocessed_conflict_and_in_flight(self):
        import asyncio
        from routes import chatroom

        cursor = (await self.replay())[-1]["sync_seq"]
        await self.send(self.man, "初稿内容", record_only=True, attachments=["/uploads/receipt.png"])
        await self.send(self.man, "后续记录", record_only=True)
        rows = await self.rows("SELECT id,created_at,attachments FROM chatroom_messages WHERE room_id=? ORDER BY seq", (self.man,))
        m1, m2 = rows[0][0], rows[1][0]
        orig_ts, orig_att = rows[0][1], rows[0][2]

        # 管家房拒绝旧 edit-resend，避免删除后续记录。
        with self.assertRaises(HTTPException) as ctx:
            await chatroom.edit_resend_chatroom_message(m1, chatroom.MsgEditResend(content="重发"))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(len(await self.messages(self.man)), 2)

        # 未整理前多次原位编辑：保留时间、附件、后续消息、同步补读，不调用模型。
        res1 = await chatroom.update_message(m1, chatroom.MsgUpdate(content="二次修改", original="初稿内容"))
        self.assertIn("待重新整理", res1["notice"])
        # 原内容冲突必须 409。
        with self.assertRaises(HTTPException) as conflict:
            await chatroom.update_message(m1, chatroom.MsgUpdate(content="过时覆盖", original="初稿内容"))
        self.assertEqual(conflict.exception.status_code, 409)

        res2 = await chatroom.update_message(m1, chatroom.MsgUpdate(content="三次修改", original="二次修改"))
        self.assertTrue(res2["ok"])
        after = await self.rows("SELECT id,content,created_at,attachments FROM chatroom_messages WHERE room_id=? ORDER BY seq", (self.man,))
        self.assertEqual([r[0] for r in after], [m1, m2])
        self.assertEqual(after[0][1], "三次修改")
        self.assertEqual(after[0][2], orig_ts)
        self.assertEqual(after[0][3], orig_att)
        self.assertEqual(after[1][1], "后续记录")
        self.assert_live_equals_replay(self.room_frames(), await self.replay(cursor))
        self.assertEqual(self.calls, [])

        # 模型在途编辑（含改 A -> B -> 改回原文 A）：旧模型输出彻底失效，且本轮不漏跑。
        entered = asyncio.Event()
        release = asyncio.Event()
        call_n = 0

        async def slow_model(_prompt):
            nonlocal call_n
            call_n += 1
            if call_n == 1:
                entered.set()
                await release.wait()
                return dict(items=[dict(i=0, fact="三次修改"), dict(i=1, fact="后续记录")])
            return dict(items=[dict(i=0, fact="三次修改")])

        await life_diary._set_state("steward:" + MAN, "")
        with patch.object(life_diary, "_call_model", side_effect=slow_model):
            task = asyncio.create_task(steward.daily())
            await asyncio.wait_for(entered.wait(), timeout=2)
            await chatroom.update_message(m1, chatroom.MsgUpdate(content="临时内容", original="三次修改"))
            await chatroom.update_message(m1, chatroom.MsgUpdate(content="三次修改", original="临时内容"))
            release.set()
            await asyncio.wait_for(task, timeout=2)
            # m1 在途被改过，第一批跳过 m1，且不应提前打每日完成标记；下一轮补齐 m1。
            path, = self.tmp_root.rglob("*.md")
            text_mid = path.read_text(encoding="utf8")
            self.assertIn("后续记录", text_mid)
            self.assertNotIn("三次修改", text_mid)
            await steward.daily()
        self.assertEqual(call_n, 2)
        self.assertEqual(path.read_text(encoding="utf8").count("三次修改"), 1)
        self.assertEqual(self.calls, [])

    async def test_source_only_period_correction_and_withdrawal(self):
        from routes import chatroom

        old = "今天经期开始"
        await self.send(self.man, old, record_only=True)
        mid = (await self.rows("SELECT id FROM chatroom_messages WHERE room_id=?", (self.man,)))[0][0]
        await self.batch([dict(i=0, fact=old)])
        path, = self.tmp_root.rglob("*.md")
        marker = f" <!-- source:{mid} -->"
        legacy = f"> {old}{marker}"
        other = f"> {old} <!-- source:other -->"
        path.write_text(f"> [!note] 🔄 自由记录\n>\n{legacy}\n>\n{other}\n", "utf8")
        new = "昨天经期开始"
        await chatroom.update_message(mid, chatroom.MsgUpdate(content=new, original=old))
        await self.batch([dict(i=0, fact=new)])
        corrected = path.read_text("utf8")
        self.assertNotIn(legacy, corrected)
        self.assertEqual(corrected.count(marker), 1)
        self.assertIn(f"> {new} <!-- period:start:", corrected)
        self.assertIn(other, corrected)
        # 再现另一份仅含来源标记的旧记录，走实际消息编辑将其撤回。
        path.write_text(f"> [!note] 🔄 自由记录\n>\n> {new}{marker}\n>\n{other}\n", "utf8")
        await chatroom.update_message(mid, chatroom.MsgUpdate(content="记错了", original=new))
        await self.batch([dict(i=0, fact="")])
        self.assertNotIn(marker, path.read_text("utf8"))
        self.assertIn(other, path.read_text("utf8"))

    async def test_edit_diary_and_reminder_lifecycle(self):
        from routes import chatroom

        at1 = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d 09:00")
        at2 = (datetime.now() + timedelta(days=12)).strftime("%Y-%m-%d 10:00")
        at3 = (datetime.now() + timedelta(days=15)).strftime("%Y-%m-%d 11:00")

        # 1) 已写日记精确更正、删除；人工手改与旧格式未标记日记保护。
        await self.send(self.man, f"今天买了键盘，{at1}提醒我检查保修", record_only=True)
        m1, = (await self.rows("SELECT id FROM chatroom_messages WHERE room_id=?", (self.man,)))[0]
        await self.batch([dict(i=0, fact="今天买了键盘", action="add", task="检查保修", at=at1)])
        path, = self.tmp_root.rglob("*.md")
        self.assertIn(f"今天买了键盘 <!-- source:{m1} -->", path.read_text(encoding="utf8"))
        self.assertEqual(len(await self.rows("SELECT id FROM schedules WHERE status='active'")), 1)

        # 编辑：旧提醒立即撤下，日记精确更正，新提醒只重建一次。
        res = await chatroom.update_message(
            m1, chatroom.MsgUpdate(content=f"今天买了机械键盘，{at2}提醒我检查保修",
                                   original=f"今天买了键盘，{at1}提醒我检查保修"))
        self.assertIn("旧提醒已撤下", res["notice"])
        self.assertEqual(len(await self.rows("SELECT id FROM schedules WHERE status='active'")), 0)
        await self.batch([dict(i=0, fact="今天买了机械键盘", action="add", task="检查保修", at=at2)])
        diary_text = path.read_text(encoding="utf8")
        self.assertNotIn("今天买了键盘", diary_text)
        self.assertEqual(diary_text.count("今天买了机械键盘"), 1)
        self.assertEqual([tuple(r) for r in await self.rows("SELECT content,trigger_at FROM schedules WHERE status='active'")],
                         [("检查保修", at2)])

        # 2) 先创建再经另一条改期，再编辑原记录：绝不冲掉后续明确改期！
        sid_active, = (await self.rows("SELECT id FROM schedules WHERE status='active'"))[0]
        await self.send(self.man, f"把检查保修的提醒改到{at3}", record_only=True)
        await self.batch([dict(i=0, action="move", target=sid_active, at=at3)])
        self.assertEqual([tuple(r) for r in await self.rows("SELECT content,trigger_at FROM schedules WHERE status='active'")],
                         [("检查保修", at3)])
        res_locked = await chatroom.update_message(
            m1, chatroom.MsgUpdate(content="只是补充说明，没有事实",
                                   original=f"今天买了机械键盘，{at2}提醒我检查保修"))
        self.assertIn("不变", res_locked["notice"])
        # 仍保持 B 改期后的 active 提醒；同时本次编辑清掉了日记原文（且无残留空 > 行）。
        await self.batch([dict(i=0, fact="", action="")])
        self.assertEqual([tuple(r) for r in await self.rows("SELECT content,trigger_at FROM schedules WHERE status='active'")],
                         [("检查保修", at3)])
        self.assertNotIn("今天买了机械键盘", path.read_text(encoding="utf8"))
        self.assertNotIn("\n>\n>", path.read_text(encoding="utf8"))

        # 3) 已触发提醒编辑后不重发；人工改动日记不覆盖、提示核对。
        await self.send(self.man, f"今天喝了咖啡，{at1}提醒我买豆子", record_only=True)
        m2 = (await self.rows("SELECT id FROM chatroom_messages WHERE room_id=? ORDER BY seq", (self.man,)))[-1][0]
        await self.batch([dict(i=0, fact="今天喝了咖啡", action="add", task="买豆子", at=at1)])
        async with self.connect() as db:
            await db.execute("UPDATE schedules SET trigger_at='2000-01-01 00:00' WHERE content='买豆子'")
            await db.commit()
        await schedule.ScheduleManager()._tick()
        due_before = len(await self.rows("SELECT id FROM chatroom_messages WHERE id LIKE 'cm_due_%'"))
        # 人工改写日记里的那一行。
        path.write_text(path.read_text(encoding="utf8").replace("今天喝了咖啡", "今天手冲了耶加雪菲"), encoding="utf8")
        res_trig = await chatroom.update_message(
            m2, chatroom.MsgUpdate(content=f"今天喝了拿铁，{at2}提醒我买豆子",
                                   original=f"今天喝了咖啡，{at1}提醒我买豆子"))
        self.assertIn("不变", res_trig["notice"])
        await self.batch([dict(i=0, fact="今天喝了拿铁", action="add", task="买豆子", at=at2)])
        self.assertIn("今天手冲了耶加雪菲", path.read_text(encoding="utf8"))
        self.assertNotIn("今天喝了拿铁", path.read_text(encoding="utf8"))
        self.assertIn("手动核对", (await self.rows("SELECT content FROM chatroom_messages WHERE id LIKE 'cm_receipt_%' ORDER BY seq"))[-1][0])
        self.assertEqual(len(await self.rows("SELECT id FROM schedules WHERE content='买豆子' AND status='active'")), 0)
        self.assertEqual(len(await self.rows("SELECT id FROM chatroom_messages WHERE id LIKE 'cm_due_%'")), due_before)

        # 4) 旧格式未标记日记记录：编辑时不能误覆盖，应提示人工核对。
        await self.send(self.man, "旧记录原文", record_only=True)
        m_old = (await self.rows("SELECT id FROM chatroom_messages WHERE room_id=? ORDER BY seq", (self.man,)))[-1][0]
        async with self.connect() as db:
            await db.execute(
                "UPDATE life_diary_jobs SET status='done', model_output=? WHERE message_id=? AND scope LIKE 'steward:%'",
                ('{"item":{"i":0,"fact":"旧记录原文"},"diary":"written","reminder":"none"}', m_old))
            await db.commit()
        path.write_text(path.read_text(encoding="utf8") + "\n>\n> 旧记录原文\n", encoding="utf8")
        await chatroom.update_message(m_old, chatroom.MsgUpdate(content="旧记录改写", original="旧记录原文"))
        await self.batch([dict(i=0, fact="旧记录改写")])
        self.assertIn("> 旧记录原文", path.read_text(encoding="utf8"))
        self.assertNotIn("旧记录改写", path.read_text(encoding="utf8"))
        self.assertIn("手动核对", (await self.rows("SELECT content FROM chatroom_messages WHERE id LIKE 'cm_receipt_%' ORDER BY seq"))[-1][0])

    async def test_edit_life_diary_off_and_non_steward_unchanged(self):
        from routes import chatroom

        # 生活日记关闭期间发出的历史问答没有 job；即使之后打开日记，编辑历史问答也不意外入队。
        with patch.object(life_diary, "enabled", return_value=False):
            await self.send(self.man, "历史问答一句", record_only=True)
        m_hist, = (await self.rows("SELECT id FROM chatroom_messages WHERE room_id=?", (self.man,)))[0]
        self.assertEqual(len(await self.rows("SELECT source_id FROM life_diary_jobs")), 0)
        res_hist = await chatroom.update_message(m_hist, chatroom.MsgUpdate(content="改一下历史问答", original="历史问答一句"))
        self.assertEqual(res_hist["notice"], "已修改")
        self.assertEqual(len(await self.rows("SELECT source_id FROM life_diary_jobs")), 0)

        # 生活日记开启时写入并创建提醒，随后关闭日记再编辑该记录：仍立即撤下旧提醒且不报待整理。
        at = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d 09:00")
        await self.send(self.man, f"{at}提醒我寄快递", record_only=True)
        m_job = (await self.rows("SELECT id FROM chatroom_messages WHERE room_id=? ORDER BY seq", (self.man,)))[-1][0]
        await self.batch([dict(i=0, action="add", task="寄快递", at=at)])
        self.assertEqual(len(await self.rows("SELECT id FROM schedules WHERE status='active'")), 1)
        with patch.object(life_diary, "enabled", return_value=False):
            res_off = await chatroom.update_message(
                m_job, chatroom.MsgUpdate(content="不寄快递了", original=f"{at}提醒我寄快递"))
        self.assertEqual(res_off["notice"], "旧提醒已撤下")
        self.assertEqual(len(await self.rows("SELECT id FROM schedules WHERE status='active'")), 0)

        # 非管家房保持原行为：PUT 拒绝用户消息，edit-resend 照常重发。
        await self.send(self.che, "普通新居民消息")
        m_che, = (await self.rows("SELECT id FROM chatroom_messages WHERE room_id=? AND sender='user'", (self.che,)))[0]
        with self.assertRaises(HTTPException) as bad:
            await chatroom.update_message(m_che, chatroom.MsgUpdate(content="改字", original="普通新居民消息"))
        self.assertEqual(bad.exception.status_code, 400)
        self.calls.clear()
        await self.events(await chatroom.edit_resend_chatroom_message(m_che, chatroom.MsgEditResend(content="重发内容")))
        self.assertTrue(self.calls)

    async def test_failure_recovery_backoff_isolation_and_replay_scope(self):
        from fastapi import Response
        from routes.message_notifications import recent_steward_reminders

        at = (datetime.now() + timedelta(days=20)).strftime("%Y-%m-%d 09:00")
        # 1) 缺时间、过期时间、空 action、重复提醒、明确改期反馈。
        await self.send(self.man, "2020-01-01 09:00提醒我交暖气费", record_only=True)
        await self.send(self.man, "把交水费的提醒推迟到下周", record_only=True)
        await self.send(self.man, f"{at}提醒我体检", record_only=True)
        await self.send(self.man, f"别忘了，{at}提醒我体检", record_only=True)
        await self.batch([
            dict(i=0, action="", task="交暖气费", at=""),
            dict(i=1),  # 模型漏字段，仍因含“提醒推迟”而不静默
            dict(i=2, action="add", task="体检", at=at),
            dict(i=3, action="add", task="体检", at=at),
        ])
        rcpt = (await self.rows("SELECT content FROM chatroom_messages WHERE id LIKE 'cm_receipt_%' ORDER BY seq"))[-1][0]
        self.assertIn("时间已过，未设置提醒", rcpt)
        self.assertIn("请补充", rcpt)
        self.assertIn("已设置", rcpt)
        self.assertIn("已有相同提醒", rcpt)

        # 2) 模型异常：5 分钟/10 分钟退避，3 次失败转 failed 且仅发一次失败回执。
        await self.send(self.man, "今天整理书架", record_only=True)
        await life_diary._set_state("steward:" + MAN, "")
        with patch.object(life_diary, "_call_model", AsyncMock(side_effect=RuntimeError("boom"))) as bad_model:
            await steward.daily()
            self.assertEqual(bad_model.await_count, 1)
            # 未到退避时间，再次 daily 不重调。
            await steward.daily()
            self.assertEqual(bad_model.await_count, 1)
            status, attempts, next_at = (await self.rows(
                "SELECT status,attempts,next_attempt_at FROM life_diary_jobs "
                "WHERE content='今天整理书架' AND scope LIKE 'steward:%'"))[0]
            self.assertEqual((status, attempts), ("pending", 1))
            self.assertGreater(next_at, 0)
            # 模拟到达第 2 次、第 3 次退避时间。
            for expected_attempts in (2, 3):
                async with self.connect() as db:
                    await db.execute("UPDATE life_diary_jobs SET next_attempt_at=0 "
                                     "WHERE content='今天整理书架' AND scope LIKE 'steward:%'")
                    await db.commit()
                await steward.daily()
                st, att = (await self.rows(
                    "SELECT status,attempts FROM life_diary_jobs "
                    "WHERE content='今天整理书架' AND scope LIKE 'steward:%'"))[0]
                self.assertEqual(att, expected_attempts)
                self.assertEqual(st, "failed" if expected_attempts == 3 else "pending")
        fail_receipts = [r[0] for r in await self.rows("SELECT content FROM chatroom_messages WHERE id LIKE 'cm_receipt_%'") if "处理失败" in r[0]]
        self.assertEqual(len(fail_receipts), 1)

        # 3) 发回执前中断重启：已成功结果不重放，重启补发唯一回执。
        await self.send(self.man, f"{at}提醒我交物业费", record_only=True)
        await life_diary._set_state("steward:" + MAN, "")
        with patch.object(life_diary, "_call_model", AsyncMock(return_value=dict(items=[
                dict(i=0, action="add", task="交物业费", at=at)]))), \
             patch.object(steward, "receipt", AsyncMock(side_effect=RuntimeError("crash before receipt"))):
            await steward.daily()
        self.assertEqual(len(await self.rows("SELECT id FROM schedules WHERE content='交物业费'")), 1)
        self.assertFalse([r for r in await self.rows("SELECT content FROM chatroom_messages WHERE id LIKE 'cm_receipt_%'") if "交物业费" in r[0]])
        with patch.object(life_diary, "_call_model", AsyncMock()) as no_model:
            await steward.daily(startup=True)
            await steward.daily(startup=True)
            no_model.assert_not_called()
        prop_receipts = [r[0] for r in await self.rows("SELECT content FROM chatroom_messages WHERE id LIKE 'cm_receipt_%'") if "交物业费" in r[0]]
        self.assertEqual(len(prop_receipts), 1)

        # 4) 失效/异常房间不阻塞正常房间 + BATCH_LIMIT 续跑。
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO life_diary_jobs(source_id,scope,parent_id,message_id,source_ts,content,model_output) "
                "VALUES('steward:ghost',?,?, 'ghost_msg', 1, '幽灵', '{\"report\":[\"幽灵\"]}')",
                ("steward:" + MAN, "deleted_room"))
            await db.commit()
        for label in ("批次甲", "批次乙", "批次丙"):
            await self.send(self.man, f"今天完成了{label}", record_only=True)
        await life_diary._set_state("steward:" + MAN, "")
        with patch.object(life_diary, "BATCH_LIMIT", 2), \
             patch.object(life_diary, "_call_model", AsyncMock(side_effect=[
                 dict(items=[dict(i=0, fact="今天完成了批次甲"), dict(i=1, fact="今天完成了批次乙")]),
                 dict(items=[dict(i=0, fact="今天完成了批次丙")]),
             ])) as paged:
            await steward.daily()
            await steward.daily()
            await steward.daily()
            self.assertEqual(paged.await_count, 2)
        path, = self.tmp_root.rglob("*.md")
        text = path.read_text(encoding="utf8")
        for label in ("批次甲", "批次乙", "批次丙"):
            self.assertIn(label, text)

        # 5) 补读接口只返回当前指定管家房的到期卡；取消指定或换管家后不再补发旧房。
        async with self.connect() as db:
            await db.execute("UPDATE schedules SET trigger_at='2000-01-01 00:00' WHERE content='交物业费'")
            await db.commit()
        await schedule.ScheduleManager()._tick()
        self.assertEqual(len(await recent_steward_reminders(Response())), 1)
        with patch.dict(os.environ, AIONSHOME_STEWARD_ID=""):
            self.assertEqual(await recent_steward_reminders(Response()), [])
        with patch.dict(os.environ, AIONSHOME_STEWARD_ID="00000000-0000-4000-8000-000000000001"):
            self.assertEqual(await recent_steward_reminders(Response()), [])
        self.assertEqual(self.calls, [])

    async def test_backoff_not_bypassed_under_backlog_and_replay_filters_before_limit(self):
        import time as _time
        from fastapi import Response
        from routes.message_notifications import recent_steward_reminders

        # 1) 积压超过 BATCH_LIMIT 时，已有模型结果但处于退避期的失败任务不能绕过退避，也不能阻塞新任务。
        for text in ("积压甲", "积压乙", "积压丙"):
            await self.send(self.man, text, record_only=True)
        await life_diary._set_state("steward:" + MAN, "")
        with patch.object(life_diary, "BATCH_LIMIT", 2):
            with patch.object(life_diary, "_call_model", AsyncMock(return_value=dict(items=[
                    dict(i=0, fact="积压甲"), dict(i=1, fact="积压乙")]))), \
                 patch.object(life_diary, "_write_diary", side_effect=OSError):
                await steward.daily()
            self.assertEqual(
                [tuple(r) for r in await self.rows(
                    "SELECT content,status,attempts FROM life_diary_jobs WHERE scope LIKE 'steward:%' ORDER BY source_ts")],
                [("积压甲", "pending", 1), ("积压乙", "pending", 1), ("积压丙", "pending", 0)])
            # 第二轮 daily 时 due 仍为真，但积压甲/乙仍在退避期，只能处理积压丙。
            with patch.object(life_diary, "_call_model", AsyncMock(return_value=dict(items=[
                    dict(i=0, fact="积压丙")]))) as second:
                await steward.daily()
                self.assertEqual(second.await_count, 1)
            self.assertEqual(
                [tuple(r) for r in await self.rows(
                    "SELECT content,status,attempts FROM life_diary_jobs WHERE scope LIKE 'steward:%' ORDER BY source_ts")],
                [("积压甲", "pending", 1), ("积压乙", "pending", 1), ("积压丙", "done", 0)])

        # 2) 其他房间有超过 64 条更新的到期卡时，先筛选有效管家房再 LIMIT 64，当前房不被挤掉。
        now = _time.time()
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at,attachments,seq) "
                "VALUES('cm_due_100',?,'system','提醒 · 当前房',?,'[]',900)",
                (self.man, now - 100))
            for i in range(65):
                await db.execute(
                    "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at,attachments,seq) "
                    "VALUES(?,?,'system','提醒 · 旧房',?,'[]',?)",
                    (f"cm_due_{200 + i}", self.che, now - 65 + i, 1000 + i))
            await db.commit()
        replayed = await recent_steward_reminders(Response())
        self.assertEqual(replayed, [dict(id="cm_due_100", room_id=self.man, sender="system")])

    def test_natural_time_parser_and_safety_boundaries(self):
        # 基准时间：2026-12-28 10:00（周一）
        base_ts = datetime(2026, 12, 28, 10, 0).timestamp()
        cases = {
            "明天提醒我看看要不要取消续订": "2026-12-29 09:00",
            "后天下午提醒我拿快递": "2026-12-30 14:00",
            "大后天晚上8点半提醒我吃药": "2026-12-31 20:30",
            "明晚8点提醒我取消续订": "2026-12-29 20:00",
            "明早7点零5分提醒我出门": "2026-12-29 07:05",
            "今晚提醒我复盘": "2026-12-28 20:00",
            "今天下午3点一刻提醒我开会": "2026-12-28 15:15",
            "今天中午1点提醒我回电话": "2026-12-28 13:00",
            "明天9点00分提醒我打卡": "2026-12-29 09:00",
            "明天9点30提醒我打卡": "2026-12-29 09:30",
            "明天晚上20点提醒我交报告": "2026-12-29 20:00",
            "明天凌晨2点提醒我抢票": "2026-12-29 02:00",
            "周五下午2点提醒我写周报": "2027-01-01 14:00",
            "下周一提醒我交房租": "2027-01-04 09:00",
            "下礼拜三傍晚提醒我取衣服": "2027-01-06 18:00",
            "12月30号提醒我续费": "2026-12-30 09:00",
            "1月5日晚上8点提醒我取消续订": "2027-01-05 20:00",
            "下个月10号提醒我还款": "2027-01-10 09:00",
            "2027年1月15日10点提醒我体检": "2027-01-15 10:00",
            "1个月后提醒我复查": "2027-01-28 09:00",
            "2个星期后提醒我换滤芯": "2027-01-11 09:00",
            "十五天后提醒我交费": "2027-01-12 09:00",
            "今天领到了优惠，明天提醒我看看要不要取消续订": "2026-12-29 09:00",
            "2026-12-28领了会员，1月5号晚上8点提醒我取消续订": "2027-01-05 20:00",
            "明天9点，提醒我看看要不要取消续订": "2026-12-29 09:00",
            "明天提醒我早一点睡觉": "2026-12-29 09:00",
            "明天提醒我整理两点意见": "2026-12-29 09:00",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(steward._parse_time(text, base_ts), expected)

        # 月底加月截断：2027-01-31 + 1个月 -> 2027-02-28
        jan31 = datetime(2027, 1, 31, 10, 0).timestamp()
        self.assertEqual(steward._parse_time("1个月后提醒我复查", jan31), "2027-02-28 09:00")

        rejected = {
            "今天领到了优惠，续费前提醒我取消": "missing_date",
            "今天领到了优惠，提醒我看看要不要取消续订": "missing_date",
            "2026-12-28领到了优惠，提醒我取消": "missing_date",
            "明天或后天提醒我交水费": "ambiguous",
            "明天9点或10点提醒我开会": "ambiguous",
            "明天早上或晚上提醒我吃药": "ambiguous",
            "明天凌晨提醒我": "missing_time",
            "每周五提醒我交周报": "invalid",
            "上周五提醒我交周报": "invalid",
            "每月5号提醒我交房租": "invalid",
            "明天25点提醒我": "invalid",
            "明天9点65分提醒我": "invalid",
            "明天上午20点提醒我": "invalid",
        }
        for text, expected_reason in rejected.items():
            with self.subTest(rejected=text):
                parsed, reason = steward._parse_time_detail(text, base_ts)
                self.assertIsNone(parsed)
                self.assertEqual(reason, expected_reason)

    async def test_natural_reminder_workflow_and_keyword_matching(self):
        # 1) 口语日期 + 省略时分 + 事项末尾问号 + 模型算错时间与微调语序，仍以确定性时间入库。
        tomorrow_0900 = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d 09:00")
        day2_2000 = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d 20:00")
        await self.send(self.man, "今天领到了优惠，明天提醒我看看要不要取消续订？", record_only=True)
        await self.send(self.man, "明天9点会提醒我吗？", record_only=True)
        await self.batch([
            dict(i=0, fact="今天领到了优惠", action="add", task="看要不要取消续订", at="2099-01-01 00:00"),
            dict(i=1, action="add", task="提醒我", at=tomorrow_0900),
        ])
        rows = await self.rows("SELECT id,content,trigger_at FROM schedules WHERE status='active'")
        self.assertEqual([(r[1], r[2]) for r in rows], [("看要不要取消续订", tomorrow_0900)])
        sid = rows[0][0]

        # 2) 不必背出完整事项名，用唯一关键词即可改期与取消。
        await self.send(self.man, "把续订的提醒改到后天晚上8点", record_only=True)
        await self.batch([dict(i=0, action="move", target=sid, at="")])
        self.assertEqual(
            [tuple(r) for r in await self.rows("SELECT content,trigger_at FROM schedules WHERE status='active'")],
            [("看要不要取消续订", day2_2000)],
        )
        await self.send(self.man, "取消续订的提醒", record_only=True)
        await self.batch([dict(i=0, action="cancel", target=sid)])
        self.assertEqual(await self.rows("SELECT id FROM schedules WHERE status='active'"), [])

        # 3) 多条提醒含相同关键词时必须拒绝模糊取消；“提醒取消XX”不误删已有提醒。
        await self.send(self.man, "后天提醒我视频会员续订", record_only=True)
        await self.send(self.man, "大后天提醒我云盘续订", record_only=True)
        await self.batch([
            dict(i=0, action="add", task="视频会员续订", at=""),
            dict(i=1, action="add", task="云盘续订", at=""),
        ])
        ids = dict(await self.rows("SELECT content,id FROM schedules WHERE status='active'"))
        await self.send(self.man, "取消续订的提醒", record_only=True)
        await self.send(self.man, "下个月续费前提醒取消云盘续订", record_only=True)
        await self.send(self.man, "不要取消云盘续订的提醒", record_only=True)
        await self.batch([
            dict(i=0, action="cancel", target=ids["视频会员续订"]),
            dict(i=1, action="cancel", target=ids["云盘续订"]),
            dict(i=2, action="cancel", target=ids["云盘续订"]),
        ])
        self.assertEqual(len(await self.rows("SELECT id FROM schedules WHERE status='active'")), 2)
