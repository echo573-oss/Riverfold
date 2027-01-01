"""E+F 居民基础能力（E1 时间感知、E2 长文档追读、F1 联网搜索、F2 网页阅读）及独立思考模式定向回归。

验证：
1. E1：新居民私聊、扩员圆桌（岚/Lumi/新居民）均注入含星期的当前本地时间；
2. F1/F2：遵循现有 web_search 开关与 Tavily 可用性，新居民私聊、扩员圆桌、匿名圆桌可实际完成联网搜索与网页读取二次回复，
   关掉开关时既不注入也不执行；不越权调用后台特权命令；
3. E2：新居民私聊与扩员圆桌可实际完成长文档按需追读二次回复，且严格受在场可见性边界约束（不能读入房前或别房/主私聊文档）；
4. 独立思考模式：各居民在独立思考阶段原地闭环搜索/读网页/文档追读，中途不提前落库与广播，全员完成后统一揭晓；
5. 特权工具护栏：非 full_access 仍禁止监控/动态等特权工具二次上下文。
"""
import asyncio
import json
import time
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import chatroom
import config
import context_builder
import document_attachments
import group_room_options
import resident_scenes as scenes
import residents
from routes import chatroom as cr
from test_resident_group import GUEST, REGISTERED, ROUTES, SETTINGS, TWIN, WORLD, GroupBase


class ResidentBasicCapabilitiesTests(GroupBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # 打开一位新居民的单聊房用于验证私聊场景
        self.dm = (await self.cr.create_room(self.cr.RoomCreate(
            title="和小满私聊", type=scenes.DIRECT, resident=GUEST,
        )))["id"]
        self.uploads_dir = self.root / "uploads"
        self.uploads_dir.mkdir(exist_ok=True)
        self.enterContext(patch.object(config, "UPLOADS_DIR", self.uploads_dir))
        self.enterContext(patch.object(config, "CODEX_UPLOADS_DIR", self.uploads_dir))
        self.enterContext(patch.object(document_attachments.config, "UPLOADS_DIR", self.uploads_dir))
        self.enterContext(patch.object(document_attachments.config, "CODEX_UPLOADS_DIR", self.uploads_dir))

    def _create_long_doc(self, name: str, secret_marker: str) -> dict:
        fpath = self.uploads_dir / name
        lines = [f"第{i}行：普通占位内容，用于超过全文阈值触发按需追读。" * 8 for i in range(1, 220)]
        lines[150] = f"第151行：关键线索={secret_marker}"
        text = "\n".join(lines)
        fpath.write_text(text, encoding="utf-8")
        return document_attachments.normalize_document_attachment({
            "type": "document",
            "doc_id": f"doc_{name.replace('.', '_')}",
            "url": f"/cr-uploads/{name}",
            "name": name,
            "size_bytes": len(text.encode("utf-8")),
            "char_count": len(text),
            "line_count": len(lines),
        })

    async def _say_with_doc(self, room: str, sender: str, text: str, doc: dict, message_id: str):
        self.stamp += 1
        async with self.database.get_db() as db:
            await scenes.check_room(db, room, sender)
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at,attachments) VALUES (?,?,?,?,?,?)",
                (message_id, room, sender, text, self.stamp, json.dumps([doc], ensure_ascii=False)),
            )
            await db.commit()

    async def test_e1_time_awareness_with_weekday_in_direct_and_expanded_group(self):
        fixed = datetime(2027, 1, 1, 20, 35, 12)  # 星期五

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed

        with patch.object(chatroom, "datetime", FixedClock):
            await self.drain(self.cr.send_message(self.dm, self.cr.MsgSend(content="现在几点星期几？")))
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 @甲 今天星期几？")))

        expected = "系统当前的准确时间是 2027年01月01日 星期五 20:35:12"
        self.assertIn(expected, self.frame(GUEST, 0)["prompt"])
        self.assertIn(expected, self.frame(GUEST, -1)["prompt"])
        self.assertIn(expected, self.frame(residents.PRIMARY, -1)["prompt"])

    async def test_f1_f2_web_search_and_extract_in_direct_and_expanded_group_and_switch_gate(self):
        web_calls = []

        async def fake_run_web(searches, extracts):
            web_calls.append((list(searches), list(extracts)))
            parts = []
            for q in searches:
                parts.append(f"【联网搜索结果】\n查询：{q}\n内容：实测搜索结果-杭州晴18度")
            for u in extracts:
                parts.append(f"【网页读取结果】\nURL：{u}\n内容：实测网页正文-Riverfold更新日志")
            return parts

        script_steps = {
            GUEST: [
                "[WEB_SEARCH:杭州天气][WEB_EXTRACT:https://example.org/news]",
                "查到了，杭州晴18度，网页正文写着Riverfold更新日志。[CAM_CHECK]",
            ],
            residents.PRIMARY: [
                "我查一下。[WEB_SEARCH:今日金价]",
                "查到了，今天金价平稳。",
            ],
        }

        async def scripted_provider(messages, model, meta=None, *args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            self.frames.append(dict(actor=actor, model=model, kwargs=dict(kwargs),
                                    prompt="\n".join(str(m.get("content") or "") for m in messages)))
            seq = script_steps.get(actor)
            text = seq.pop(0) if seq else "普通回复"
            yield text

        bg_spy = AsyncMock(side_effect=AssertionError("非 full_access 不得执行后台特权指令"))
        with (
            patch.object(self.cr, "stream_ai", scripted_provider),
            patch.object(self.cr, "run_web_commands", new=fake_run_web),
            patch("capabilities.is_capability_enabled", side_effect=lambda k: k == "web_search"),
            patch("capabilities._is_web_search_available", return_value=True),
            patch.object(self.cr, "is_web_search_available", return_value=True),
            patch("schedule._process_background_reply_commands", new=bg_spy),
        ):
            # 1) 新居民单聊触发搜索+网页读取，仅输出标签时不保存空中间气泡
            await self.drain(self.cr.send_message(self.dm, self.cr.MsgSend(content="帮我查杭州天气并读这篇新闻")))
            # 2) 扩员圆桌里岚触发搜索
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@甲 帮我查今日金价")))

        self.assertEqual(web_calls, [
            (["杭州天气"], ["https://example.org/news"]),
            (["今日金价"], []),
        ])
        bg_spy.assert_not_awaited()
        # 提示词已注入 [WEB_SEARCH] / [WEB_EXTRACT]
        self.assertIn("[WEB_SEARCH:", self.frame(GUEST, 0)["prompt"])
        self.assertIn("[WEB_EXTRACT:", self.frame(GUEST, 0)["prompt"])
        # 二次回复收到了真实搜索/网页结果且不包含全家感知
        self.assertIn("实测搜索结果-杭州晴18度", self.frame(GUEST, 1)["prompt"])
        self.assertIn("实测网页正文-Riverfold更新日志", self.frame(GUEST, 1)["prompt"])
        self.assertNotIn("全家感知标记", self.frame(GUEST, 1)["prompt"])
        # 新居民单聊只落库了最终答复（无空中间气泡，且剥离了 [CAM_CHECK]）
        dm_replies = await self.replies(self.dm)
        self.assertEqual([(r[1], r[2]) for r in dm_replies], [(GUEST, "查到了，杭州晴18度，网页正文写着Riverfold更新日志。")])
        # 扩员圆桌岚也完成了二次答复
        a_replies = [r for r in await self.replies("A") if r[1] == residents.PRIMARY]
        self.assertEqual([r[2] for r in a_replies], ["我查一下。", "查到了，今天金价平稳。"])

        # 3) 关闭 web_search 开关：既不注入提示，模型吐出标签也不执行搜索且不残留标签
        web_calls.clear()
        self.script[GUEST] = "没开开关[WEB_SEARCH:禁搜]"
        before_frames = len(self.frames)
        with (
            patch.object(self.cr, "run_web_commands", new=fake_run_web),
            patch("capabilities.is_capability_enabled", return_value=False),
            patch("capabilities._is_web_search_available", return_value=True),
            patch.object(self.cr, "is_web_search_available", return_value=True),
        ):
            await self.drain(self.cr.send_message(self.dm, self.cr.MsgSend(content="再查一次")))
        self.assertEqual(web_calls, [])
        self.assertNotIn("[WEB_SEARCH:", self.frames[before_frames]["prompt"])
        self.assertEqual((await self.replies(self.dm))[-1][2], "没开开关")

    async def test_e2_long_doc_followup_and_visibility_privacy_boundary(self):
        # 1) 在新居民加入 A 房之前上传机密文档（不应对小满可见）
        before_doc = self._create_long_doc("before_join.txt", "TOP_SECRET_BEFORE_JOIN")
        async with self.database.get_db() as db:
            # seq=1 恰好是小满加入前（A房加入前的话是 seq=1）
            await db.execute(
                "UPDATE chatroom_messages SET attachments=? WHERE id='A房加入前的话'",
                (json.dumps([before_doc], ensure_ascii=False),),
            )
            # 主私聊里的机密文档也不应对新居民可见
            priv_doc = self._create_long_doc("private_secret.txt", "PRIVATE_CHAT_SECRET")
            await db.execute(
                "UPDATE messages SET attachments=? WHERE id='pm'",
                (json.dumps([priv_doc], ensure_ascii=False),),
            )
            await db.commit()

        # 2) 小满在场后上传的长文档（应对小满可见且可追读）
        visible_doc = self._create_long_doc("visible_long.txt", "FOUND_IN_VISIBLE_DOC")
        await self._say_with_doc("A", "user", "这是一份长报告", visible_doc, "msg_visible_doc")

        steps = [
            f"[DOC_READ:{visible_doc['doc_id']}|search=关键线索]",
            "我读到了报告里的关键线索：FOUND_IN_VISIBLE_DOC。",
            f"[DOC_READ:{before_doc['doc_id']}|search=关键线索][DOC_READ:{priv_doc['doc_id']}|search=关键线索]",
            "这两份文档我都看不到。",
        ]

        async def scripted_provider(messages, model, meta=None, *args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            self.frames.append(dict(actor=actor, model=model, kwargs=dict(kwargs),
                                    prompt="\n".join(str(m.get("content") or "") for m in messages)))
            yield steps.pop(0) if steps else "结束"

        with patch.object(self.cr, "stream_ai", scripted_provider):
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 帮我查长报告里的关键线索")))
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 读一下旧文档")))

        # 可见文档成功追读并回灌原文
        guest_frames = [f["prompt"] for f in self.frames if f["actor"] == GUEST]
        self.assertIn("FOUND_IN_VISIBLE_DOC", guest_frames[1])
        # 加入前文档与主私聊文档被隐私边界拦截，绝不泄露原文
        self.assertNotIn("TOP_SECRET_BEFORE_JOIN", guest_frames[3])
        self.assertNotIn("PRIVATE_CHAT_SECRET", guest_frames[3])
        self.assertIn("未找到文档", guest_frames[3])
        self.assertEqual(
            [r[2] for r in await self.replies("A") if r[1] == GUEST],
            ["我读到了报告里的关键线索：FOUND_IN_VISIBLE_DOC。", "这两份文档我都看不到。"],
        )

    async def test_independent_mode_resolves_web_and_doc_tools_inline_before_reveal(self):
        visible_doc = self._create_long_doc("indep_doc.txt", "INDEP_DOC_FACT_42")
        await self._say_with_doc("A", "user", "先发份长文档", visible_doc, "msg_indep_doc")

        # 开启 A 房独立思考模式 + 匿名模式关闭
        group_room_options.update_room_options("A", speak_mode="independent")
        self.addCleanup(lambda: group_room_options.update_room_options("A", speak_mode="free"))

        web_calls = []

        async def fake_run_web(searches, extracts):
            web_calls.append((list(searches), list(extracts)))
            return ["【联网搜索结果】\n内容：独立思考查到的事实-ALPHA"]

        scripts = {
            residents.PRIMARY: [
                "我先查下[WEB_SEARCH:独立查询]",
                "（甲独立结论）查到事实-ALPHA。",
            ],
            GUEST: [
                f"[DOC_READ:{visible_doc['doc_id']}|search=关键线索]",
                "（小满独立结论）文档里写着 INDEP_DOC_FACT_42。",
            ],
        }

        async def scripted_provider(messages, model, meta=None, *args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            self.frames.append(dict(actor=actor, model=model, kwargs=dict(kwargs),
                                    prompt="\n".join(str(m.get("content") or "") for m in messages)))
            seq = scripts.get(actor)
            yield seq.pop(0) if seq else f"{actor}普通回答"

        with (
            patch.object(self.cr, "stream_ai", scripted_provider),
            patch.object(self.cr, "run_web_commands", new=fake_run_web),
            patch("capabilities.is_capability_enabled", side_effect=lambda k: k == "web_search"),
            patch("capabilities._is_web_search_available", return_value=True),
            patch.object(self.cr, "is_web_search_available", return_value=True),
        ):
            events = await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@甲 @小满 各自独立查完再说")))

        self.assertEqual(web_calls, [(["独立查询"], [])])
        # 中途不发房间“搜索了”系统消息（避免破功）
        async with self.database.get_db() as db:
            sys_rows = await (await db.execute(
                "SELECT content FROM chatroom_messages WHERE room_id='A' AND sender='system'"
            )).fetchall()
        self.assertEqual(sys_rows, [])
        # 统一揭晓拿到的是查完资料后的最终完整回复，且互相不可见对方搜索/读文档过程
        reveal = next(e for e in events if e.get("type") == "independent_reveal")
        by_sender = {m["sender"]: m["content"] for m in reveal["messages"]}
        self.assertEqual(by_sender, {
            residents.PRIMARY: "（甲独立结论）查到事实-ALPHA。",
            GUEST: "（小满独立结论）文档里写着 INDEP_DOC_FACT_42。",
        })
        self.assertIn("独立思考查到的事实-ALPHA", self.frame(residents.PRIMARY, -1)["prompt"])
        self.assertIn("INDEP_DOC_FACT_42", self.frame(GUEST, -1)["prompt"])
        self.assertNotIn("独立思考查到的事实-ALPHA", self.frame(GUEST, -1)["prompt"])

    async def test_anonymous_group_web_search_uses_alias_not_real_name(self):
        import group_anonymous
        state = group_anonymous.start_anonymous("A", ("user", residents.PRIMARY, residents.COMPANION, GUEST, TWIN), 10)
        self.addCleanup(lambda: group_anonymous.reveal_anonymous("A", 999))
        alias = state["aliases"][GUEST]

        steps = ["[WEB_SEARCH:匿名查询]", "匿名查到了结果。"]

        async def scripted_provider(messages, model, meta=None, *args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            self.frames.append(dict(actor=actor, model=model, kwargs=dict(kwargs),
                                    prompt="\n".join(str(m.get("content") or "") for m in messages)))
            yield steps.pop(0) if steps else "匿名答复"

        with (
            patch.object(self.cr, "stream_ai", scripted_provider),
            patch.object(self.cr, "run_web_commands", new=AsyncMock(return_value=["【联网搜索结果】\n匿名线索"])),
            patch("capabilities.is_capability_enabled", side_effect=lambda k: k == "web_search"),
            patch("capabilities._is_web_search_available", return_value=True),
            patch.object(self.cr, "is_web_search_available", return_value=True),
        ):
            await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=GUEST)))

        async with self.database.get_db() as db:
            sys_msgs = [r[0] for r in await (await db.execute(
                "SELECT content FROM chatroom_messages WHERE room_id='A' AND sender='system'"
            )).fetchall()]
        self.assertTrue(any(alias in text and "小满" not in text for text in sys_msgs), sys_msgs)
        self.assertIn("匿名线索", self.frame(GUEST, -1)["prompt"])

    async def test_privileged_followup_context_stays_blocked_for_non_full_access(self):
        with self.assertRaises(residents.IdentityError):
            await self.cr._build_chatroom_followup_messages("A", GUEST, "api-red", WORLD, "看监控")


if __name__ == "__main__":
    unittest.main()
