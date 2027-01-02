"""心树 hearttree 的回归测试。

覆盖：每人隔离、摘要由本人维护、三个动作、上下文边界、三个出口（另存不覆盖）、
AI 自己挑房间素材并自己写"要注入的内容"。
"""

import asyncio
import json
import tempfile
import unittest
import uuid
from unittest.mock import AsyncMock, patch

import aiosqlite

import ai_providers
import autonomy
import post_sentinel
import rooms
import system_logs
from fastapi import HTTPException
from database import get_db, init_db
from recent_thoughts import ensure_recent_thoughts_table
from routes import hearttree as ht


class HeartTreeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await init_db()
        await ht._ensure_schema()
        async with get_db() as db:
            await rooms.ensure_rooms_schema(db)
        await post_sentinel.ensure_schema()

    async def _new_tree(self, owner: str, title: str = "测试") -> dict:
        return await ht.ensure_thread(owner, title)

    async def test_send_retry_joins_running_reply_and_replays_saved_result(self):
        tree = await ht.create_thread("user", "重试测试")
        request = ht.HeartTreeSendRequest(
            thread_id=tree["id"], content="只存一次", request_id=uuid.uuid4(),
            include_history=False, include_summary=False,
        )
        started, finish = asyncio.Event(), asyncio.Event()
        calls = []
        async def fake_stream(prompt, model, usage):
            calls.append(prompt)
            started.set()
            await finish.wait()
            yield "同一个回复"
        with patch.object(ht, "stream_ai", fake_stream):
            first = await ht.send_endpoint(request)
            await asyncio.wait_for(started.wait(), 5)
            second = await ht.send_endpoint(request)
            finish.set()
            # 首次连接不消费响应，模拟客户端没收到确认。
            self.assertIsNotNone(first.body_iterator)
            joined = [piece async for piece in second.body_iterator]
            replay = [piece async for piece in (await ht.send_endpoint(request)).body_iterator]
            with self.assertRaises(HTTPException) as err:
                await ht.send_endpoint(request.model_copy(update={"content": "内容不一致"}))
            self.assertEqual(err.exception.status_code, 409)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            [json.loads(piece.removeprefix("data: ")) for piece in joined],
            [json.loads(piece.removeprefix("data: ")) for piece in replay],
        )
        self.assertIn("同一个回复", replay[0])
        rows = await ht.thread_messages("user", tree["id"])
        self.assertEqual([(r["role"], r["content"]) for r in rows], [("user", "只存一次"), ("assistant", "同一个回复")])

    async def test_configuration_error_is_not_saved_as_hearttree_reply(self):
        tree = await ht.create_thread("user", "配置错误回归")
        request = ht.HeartTreeSendRequest(
            thread_id=tree["id"], content="保留这条用户消息", request_id=uuid.uuid4(),
            include_history=False, include_summary=False,
        )

        async def invalid_config(*_args):
            yield "[配置错误] 请重选推理档位"

        with patch.object(ht, "stream_ai", invalid_config):
            response = await ht.send_endpoint(request)
            chunks = [piece async for piece in response.body_iterator]
        events = [json.loads(piece.removeprefix("data: ")) for piece in chunks]
        self.assertIn({"type": "error", "content": "请重选推理档位"}, events)
        self.assertFalse(any(event["type"] in ("chunk", "assistant_done") for event in events))
        messages = await ht.thread_messages("user", tree["id"])
        self.assertEqual([(m["role"], m["content"]) for m in messages], [("user", "保留这条用户消息")])

    async def test_private_visit_stays_out_of_api_events_logs_and_memories(self):
        secret = "PRIVATE_HEARTTREE_TEST_" + uuid.uuid4().hex
        @system_logs.logged_ai_call("test-private-hearttree")
        async def mock_provider(messages, meta=None):
            await system_logs.record_sent_messages(messages)
            yield secret + " [心树结束]"

        async def actor(_owner, messages):
            return "".join([part async for part in mock_provider(messages)])

        async def summarize(*_args):
            autonomy._capture_activity_thought({"recent_thought": secret})
            return {"summary": secret, "takeaway": {"target": "stay"}}

        with patch.object(autonomy, "_select_action", AsyncMock(return_value={"action": "seeky_interaction"})), \
             patch.object(autonomy, "_call_actor", actor), \
             patch.object(autonomy, "_ask_actor_json", summarize), \
             patch.object(autonomy, "_maybe_fallback_review_thoughts", AsyncMock()), \
             patch.object(ht, "stream_ai", lambda prompt, *_args: mock_provider(prompt)), \
             patch.object(ht, "collect_room_sources", AsyncMock(return_value=[])), \
             patch.object(system_logs, "_publish", AsyncMock()) as publish, \
             patch.object(autonomy.manager, "broadcast", AsyncMock()) as broadcast:
            payload = await autonomy._run_actor_once("connor", manual=True)
            publish.assert_not_awaited()
            self.assertNotIn(secret, repr(broadcast.await_args_list))
            # 私密调用结束后，普通调用的日志不受影响。
            _ = [part async for part in mock_provider([{"role": "user", "content": "普通测试"}])]
            self.assertGreater(publish.await_count, 0)
        self.assertTrue(payload["ok"])
        self.assertNotIn(secret, json.dumps(payload, ensure_ascii=False))
        tree = await ht.ensure_thread("connor")
        self.assertIn(secret, tree["summary"])
        self.assertIn(secret, repr(await ht.thread_messages("connor", tree["id"])))
        visible = await ht.list_messages_endpoint(thread_id=tree["id"], limit=100)
        self.assertEqual(visible, {"messages": []})
        async with get_db() as db:
            await ensure_recent_thoughts_table(db)
            for table in ("idle_events", "memories", "chatroom_memories", "recent_thoughts"):
                rows = await (await db.execute(f"SELECT * FROM {table}")).fetchall()
                self.assertNotIn(secret, repr(rows), table)

    async def test_private_model_call_cannot_reuse_cli_session(self):
        with system_logs.private_model_call(), patch("capabilities.is_capability_enabled", return_value=True) as check:
            self.assertIsNone(ai_providers._build_cli_session_resolver(
                [{"role": "user", "content": "私密测试", "_timeline_sender": "user"}],
                capability_name="agy_session_cache", max_incremental_turns=4,
                full_prompt="私密测试", full_image_paths=(), sig_extra={},
            ))
            check.assert_not_called()

    async def test_visit_honors_round_cap_and_only_writes_summary_once(self):
        owner = "aion"
        say = AsyncMock(side_effect=["提到心树结束这四个字", "继续说一句", "不该执行第三轮"])
        with patch.object(ht, "MAX_AI_ROUNDS", 2), \
             patch.object(ht, "collect_room_sources", AsyncMock(return_value=[])), \
             patch.object(ht, "reply_once", AsyncMock(return_value="测试回复")), \
             patch.object(autonomy, "_call_actor", say), \
             patch.object(autonomy, "_ask_actor_json", AsyncMock(return_value={"summary": "一次就够"})), \
             patch.object(ht, "update_thread", wraps=ht.update_thread) as write_summary:
            result = await ht.hearttree_visit(owner, max_rounds=8)
            self.assertEqual(result["rounds"], 2)
            say.assert_awaited()
            self.assertEqual(say.await_count, 2)
            self.assertEqual(result["lines"][0], "提到心树结束这四个字")
            write_summary.assert_awaited_once()

    async def test_owner_context_never_leaks_to_others(self):
        """岚在树里说的话，不许出现在知的上下文里。"""
        user_tree = await self._new_tree("user")
        aion_tree = await self._new_tree("aion")
        await ht.save_message("aion", aion_tree["id"], "aion", "岚的悄悄话")
        await ht.save_message("user", user_tree["id"], "user", "知说的话")

        prompt = await ht.build_prompt("user", user_tree["id"])
        joined = "\n".join(str(m.get("content", "")) for m in prompt)
        self.assertNotIn("岚的悄悄话", joined)
        self.assertIn("知说的话", joined)

        aion_prompt = await ht.build_prompt("aion", aion_tree["id"])
        aion_joined = "\n".join(str(m.get("content", "")) for m in aion_prompt)
        self.assertIn("岚的悄悄话", aion_joined)
        self.assertNotIn("知说的话", aion_joined)

    async def test_summary_is_owned_and_can_be_closed(self):
        """摘要是本人写的；标为结束后就从入口清单沉下去。"""
        tree = await self._new_tree("user")
        await ht.update_thread("user", tree["id"], ht.HeartTreeThreadUpdate(
            summary="理清了一件事，还剩一个问题。",
        ))
        pending = await ht.unfinished_threads("user", 5)
        self.assertTrue(any(item["id"] == tree["id"] for item in pending))

        await ht.close_thread("user", tree["id"])
        pending_after = await ht.unfinished_threads("user", 5)
        self.assertFalse(any(item["id"] == tree["id"] for item in pending_after))

    async def test_new_thread_closes_the_previous_one(self):
        """开新话题会封存旧树；接着聊会把旧树重新变回当前。"""
        first = await self._new_tree("user", "第一棵")
        second = await ht.create_thread("user", "第二棵")
        self.assertEqual((await ht.get_thread("user", first["id"]))["status"], "closed")
        self.assertEqual((await ht.get_thread("user", second["id"]))["status"], "open")

        await ht.switch_thread("user", first["id"])
        self.assertEqual((await ht.get_thread("user", first["id"]))["status"], "open")
        self.assertEqual((await ht.get_thread("user", second["id"]))["status"], "closed")

    async def test_history_can_be_dropped_for_a_fresh_round(self):
        """说点别的时，上次的完整对话不自动影响本轮。"""
        tree = await self._new_tree("user")
        await ht.save_message("user", tree["id"], "user", "上次说的事")
        await ht.update_thread("user", tree["id"], ht.HeartTreeThreadUpdate(summary="上次摘要"))

        full = await ht.build_prompt("user", tree["id"], include_summary=True, include_history=True)
        bare = await ht.build_prompt("user", tree["id"], include_summary=False, include_history=False)
        full_text = "\n".join(str(m.get("content", "")) for m in full)
        bare_text = "\n".join(str(m.get("content", "")) for m in bare)
        self.assertIn("上次说的事", full_text)
        self.assertIn("上次摘要", full_text)
        self.assertNotIn("上次说的事", bare_text)
        self.assertNotIn("上次摘要", bare_text)

    async def test_send_without_history_still_sends_current_message(self):
        tree = await self._new_tree("user")
        await ht.save_message("user", tree["id"], "user", "旧消息（回归测试）")
        await ht.update_thread("user", tree["id"], ht.HeartTreeThreadUpdate(summary="旧摘要（回归测试）"))
        received = []

        async def fake_stream(prompt, model, usage):
            received.append(prompt)
            yield "测试回复"

        for include_history in (False, True):
            current = f"本轮消息（保留历史={include_history}）"
            with patch.object(ht, "stream_ai", fake_stream):
                response = await ht.send_endpoint(ht.HeartTreeSendRequest(
                    thread_id=tree["id"], content=current,
                    include_summary=include_history, include_history=include_history,
                ))
                chunks = [chunk async for chunk in response.body_iterator]

            self.assertTrue(any("assistant_done" in chunk for chunk in chunks))
            self.assertEqual(received[-1].count({"role": "user", "content": current}), 1)
            combined = str(received[-1])
            self.assertEqual("旧消息（回归测试）" in combined, include_history)
            self.assertEqual("旧摘要（回归测试）" in combined, include_history)

    async def test_extract_saves_a_new_note_without_touching_the_original(self):
        """带走的内容一律另存成新的一篇，原来的日记/私人页一个字都不动。"""
        original = await rooms.create_room_note(
            "user", status="private", title="原来的私人页", content="原来的内容",
        )
        note = await ht.write_room_note("user", "心树里聊出来的一段", "新的一篇", status="private")
        self.assertNotEqual(note["id"], original["id"])

        detail = await rooms.get_room_note_detail("user", original["id"], viewer_id="user", mark_opened=False)
        self.assertEqual(detail["content"], "原来的内容")

    async def test_diary_and_locked_targets(self):
        """日记页要有读者；暗号页必须给暗号。"""
        diary = await ht.write_room_note("user", "写给岚的日记", "日记", status="diary")
        self.assertEqual(diary["status"], "diary")
        self.assertTrue(diary.get("readers"), "日记页必须有人能读")

        locked = await ht.write_room_note(
            "user", "暗号内容", "暗号", status="locked",
            passphrase="海边的风", passphrase_hint="那天闻到的味道",
        )
        self.assertEqual(locked["status"], "locked")

        with self.assertRaises(Exception):
            await ht.write_room_note("user", "没暗号", "暗号", status="locked")

    async def test_extract_endpoint_saves_each_target(self):
        """出口接口本身要能用（出口名和房间笔记状态名不是一回事）。"""
        private = await ht.extract_endpoint(ht.HeartTreeExtractRequest(
            target="private_note", content="写进私人页的一段", title="t",
        ))
        self.assertTrue(private["ok"])
        self.assertEqual(private["note"]["status"], "private")

        diary = await ht.extract_endpoint(ht.HeartTreeExtractRequest(
            target="diary", content="写给岚的日记", title="t",
        ))
        self.assertEqual(diary["note"]["status"], "diary")

        locked = await ht.extract_endpoint(ht.HeartTreeExtractRequest(
            target="locked", content="暗号内容", title="t", passphrase="海边的风",
        ))
        self.assertEqual(locked["note"]["status"], "locked")

        with self.assertRaises(Exception):
            await ht.extract_endpoint(ht.HeartTreeExtractRequest(
                target="locked", content="没暗号", title="t",
            ))

    async def test_room_sources_are_chosen_and_written_by_the_actor(self):
        """AI 自己挑 0~3 篇，并自己写"要注入的内容"；原文不整篇进心树。"""
        private_note = await rooms.create_room_note(
            "aion", status="private", title="那天没说完的事", content="我今天有点烦，但说不清是什么。",
        )
        directory = [{
            "note_id": private_note["id"], "date": "2026-11-17", "status": "private",
            "title": "那天没说完的事", "mood": "", "owner_name": "岚",
        }]

        async def fake_context(actor):
            return {
                "own_with_new_comments": [], "own_recent": directory,
                "own_random_older": [], "invited_diaries": [],
            }

        async def fake_load(actor, ids):
            return [{
                "id": private_note["id"], "owner_id": "aion", "status": "private",
                "title": "那天没说完的事", "day_key": "2026-11-17", "mood": "",
                "content": "我今天有点烦，但说不清是什么。",
            }]

        async def fake_ask_json(actor, instruction, **kwargs):
            if "read_note_ids" in instruction:
                return {"read_note_ids": [private_note["id"]]}
            return {"inject": [{
                "note_id": private_note["id"],
                "text": "我烦的是：说不清自己在烦什么。",
            }]}

        with patch.object(autonomy, "_ask_actor_json", fake_ask_json), \
             patch.object(rooms, "build_actor_room_visit_context", fake_context), \
             patch.object(rooms, "load_selected_notes_for_actor", fake_load):
            sources = await ht.collect_room_sources("aion")

        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["owner_name"], "岚")
        self.assertIn("说不清自己在烦什么", sources[0]["text"])

        tree = await self._new_tree("aion")
        for item in sources:
            await ht.save_message("aion", tree["id"], "source", item["text"], meta=dict(item))
        prompt = await ht.build_prompt("aion", tree["id"])
        joined = "\n".join(str(m.get("content", "")) for m in prompt)
        self.assertIn("这是你自己写的", joined)
        self.assertIn("说不清自己在烦什么", joined)
        self.assertNotIn("我今天有点烦，但说不清是什么。", joined)

    async def test_source_block_marks_who_wrote_it(self):
        """别人写给自己的内容，心树要分得清。"""
        tree = await self._new_tree("aion")
        await ht.save_message("aion", tree["id"], "source", "知写给你的那段", meta={
            "note_id": "rn_user_x", "owner_id": "user", "owner_name": "知",
            "date": "2026-11-18", "status": "diary", "title": "给你", "text": "知写给你的那段",
        })
        prompt = await ht.build_prompt("aion", tree["id"])
        joined = "\n".join(str(m.get("content", "")) for m in prompt)
        self.assertIn("这是知写给你的", joined)

    async def test_locked_pages_are_not_brought_into_the_tree(self):
        """暗号页不进心树。"""
        async def fake_context(actor):
            return {
                "own_with_new_comments": [{
                    "note_id": "rn_locked", "date": "2026-11-17", "status": "locked",
                    "title": "暗号页", "mood": "",
                }],
                "own_recent": [], "own_random_older": [], "invited_diaries": [],
            }

        async def fake_ask_json(actor, instruction, **kwargs):
            return {"read_note_ids": ["rn_locked"]}

        with patch.object(autonomy, "_ask_actor_json", fake_ask_json), \
             patch.object(rooms, "build_actor_room_visit_context", fake_context), \
             patch.object(rooms, "load_selected_notes_for_actor", AsyncMock(return_value=[])):
            sources = await ht.collect_room_sources("aion")
        self.assertEqual(sources, [])

    async def test_config_is_per_owner(self):
        """三棵树各有一份提示词，互不影响。"""
        await ht.update_config("aion", ht.HeartTreeConfigUpdate(
            name="岚的心树", persona="只属于岚的树", model="", context_limit=20,
        ))
        aion_config = await ht.get_config("aion")
        user_config = await ht.get_config("user")
        self.assertEqual(aion_config["name"], "岚的心树")
        self.assertEqual(user_config["name"], "心树")
        self.assertEqual(aion_config["context_limit"], 20)

    async def test_partial_update_keeps_other_fields(self):
        """只改提示词时，不能把模型 / 推理等级冲掉。"""
        await ht.update_config("connor", ht.HeartTreeConfigUpdate(
            name="Lumi 的树", persona="原来的提示词", model="", effort="high", context_limit=30,
        ))
        before = await ht.get_config("connor")
        after = await ht.update_config("connor", ht.HeartTreeConfigUpdate(persona="新的提示词"))
        self.assertEqual(after["persona"], "新的提示词")
        self.assertEqual(after["model"], before["model"])
        self.assertEqual(after["effort"], before["effort"])
        self.assertEqual(after["context_limit"], before["context_limit"])
        self.assertEqual(after["name"], before["name"])

    async def test_writing_another_owner_config_does_not_touch_their_tree(self):
        """知能给岚配提示词，但读不到、也改不到岚树里的任何内容。"""
        aion_tree = await self._new_tree("aion")
        await ht.save_message("aion", aion_tree["id"], "aion", "岚的悄悄话")
        before = await ht.thread_messages("aion", aion_tree["id"])

        await ht.update_config("aion", ht.HeartTreeConfigUpdate(persona="给岚的树换个调子"))
        aion_config = await ht.get_config("aion")
        self.assertEqual(aion_config["persona"], "给岚的树换个调子")

        after = await ht.thread_messages("aion", aion_tree["id"])
        self.assertEqual(len(after), len(before), "改配置不应该动她们树里的内容")
        self.assertIn("岚的悄悄话", [m["content"] for m in after])

    async def test_actor_can_rewrite_own_prompt(self):
        """保留本人自改的能力，但不用额外发一轮请求；冷却期拒绝未邀请的改写。"""
        tree = await self._new_tree("aion")
        before = await ht.get_config("aion")
        async with get_db() as db:
            await db.execute("UPDATE hearttree_configs SET prompt_updated_at=NULL WHERE owner_id='aion'")
            await db.commit()
        with patch.object(autonomy, "_ask_actor_json", new=AsyncMock(side_effect=[
            {"summary": "一次就够", "new_persona": "我想让这棵树更安静一点。"},
            {"summary": "", "new_persona": "冷却期内不应被接受"},
        ])) as ask:
            await ht._finish_hearttree_visit("aion", tree["id"], ["岚：想换环境"])
            after = await ht.get_config("aion")
            self.assertEqual("我想让这棵树更安静一点。", after["persona"])
            self.assertEqual(before["model"], after["model"])
            self.assertEqual(before["effort"], after["effort"])
            self.assertIn("new_persona", ask.await_args.args[1])
            ask.assert_awaited_once()
            await ht._finish_hearttree_visit("aion", tree["id"], ["岚：又来了"])
            self.assertNotIn("new_persona", ask.await_args.args[1])
        self.assertEqual(after["persona"], (await ht.get_config("aion"))["persona"])

    async def test_revision_does_not_overwrite_prompt_edited_during_closeout(self):
        tree = await self._new_tree("aion")
        async with get_db() as db:
            await db.execute("UPDATE hearttree_configs SET prompt_updated_at=NULL WHERE owner_id='aion'")
            await db.commit()

        async def decide(*_args, **_kwargs):
            await ht.update_config("aion", ht.HeartTreeConfigUpdate(persona="收尾时手动修改"))
            return {"summary": "", "new_persona": "过时的提议"}

        with patch.object(autonomy, "_ask_actor_json", side_effect=decide):
            await ht._finish_hearttree_visit("aion", tree["id"], ["岚：有想法"])
        self.assertEqual("收尾时手动修改", (await ht.get_config("aion"))["persona"])

    async def test_unfinished_list_excludes_the_current_thread(self):
        """当前这棵树的摘要已经显示在摘要卡里，未完结清单不能重复列一遍。"""
        first = await self._new_tree("user", "第一棵")
        await ht.update_thread("user", first["id"], ht.HeartTreeThreadUpdate(summary="第一棵的摘要"))
        second = await ht.create_thread("user", "第二棵")
        await ht.update_thread("user", second["id"], ht.HeartTreeThreadUpdate(summary="第二棵的摘要"))

        pending = await ht.unfinished_threads("user", 100, exclude_thread_id=second["id"])
        ids = [item["id"] for item in pending]
        self.assertNotIn(second["id"], ids, "当前树不该出现在未完结清单里")
        self.assertIn(first["id"], ids, "别棵树的未完结摘要要留着")

        # 不排除当前树时，它就该在清单里
        without_exclude = {
            item["id"] for item in await ht.unfinished_threads("user", 100)
        }
        self.assertIn(second["id"], without_exclude)

    async def test_previous_thread_points_to_the_last_other_tree(self):
        """「继续上次话题」= 回到最近一棵别的树，不要求它写过摘要。"""
        first = await self._new_tree("user", "第一棵")
        await ht.save_message("user", first["id"], "user", "第一棵里说的话")
        second = await ht.create_thread("user", "第二棵")
        await ht.save_message("user", second["id"], "user", "第二棵里说的话")

        previous = await ht.previous_thread("user")
        self.assertIsNotNone(previous)
        self.assertNotEqual(previous["id"], second["id"], "不能是当前这棵")
        # 别的树都有可能被选中（同一个库里还有别的用例留下的树），只看语义：
        # 它必须是某一棵"不是当前、并且有对话"的树。
        all_ids = {t["id"] for t in await ht.list_threads("user")}
        self.assertIn(previous["id"], all_ids)
        messages = await ht.thread_messages("user", previous["id"])
        self.assertTrue(messages, "上一棵树得真的有对话才值得接着聊")

    async def test_actor_prompt_unchanged_when_they_do_not_ask(self):
        async def fake_ask_json(actor, instruction, **kwargs):
            return {"summary": "", "new_persona": ""}

        before = await ht.get_config("aion")
        tree = await self._new_tree("aion")
        with patch.object(autonomy, "_ask_actor_json", fake_ask_json):
            result = await ht._finish_hearttree_visit("aion", tree["id"], ["岚：先这样"])
        self.assertEqual("finished", result["status"])
        self.assertEqual("", result["summary"])
        self.assertEqual((await ht.get_config("aion"))["persona"], before["persona"])

    async def test_default_idle_visit_keeps_twenty_round_cap_without_separate_prompt_review(self):
        with patch.object(ht, "collect_room_sources", new=AsyncMock(return_value=[])), \
             patch.object(autonomy, "_call_actor", new=AsyncMock(return_value="说点心里话")) as say, \
             patch.object(ht, "reply_once", new=AsyncMock(return_value="我在")) as reply, \
             patch.object(autonomy, "_ask_actor_json", new=AsyncMock(return_value={"summary": ""})) as finish:
            result = await ht.hearttree_visit("connor")
        self.assertEqual(20, result["rounds"])
        self.assertEqual(20, say.await_count)
        self.assertEqual(20, reply.await_count)
        finish.assert_awaited_once()

    async def test_wake_surfaces_hearttree_closeout_problems_without_leaking_content(self):
        secret = "PRIVATE_CLOSEOUT_FIXTURE_" + uuid.uuid4().hex
        cases = (
            ({}, "finish_failed", "没能完成收尾"),
            (RuntimeError(secret), "finish_failed", "没能完成收尾"),
            ({"summary": secret}, "summary_save_failed", "摘要没存上"),
        )
        for reply, expected, copy in cases:
            model = AsyncMock(side_effect=reply) if isinstance(reply, Exception) else AsyncMock(return_value=reply)
            with self.subTest(expected=expected, reply_type=type(reply)), \
                 patch.object(autonomy, "_select_action", new=AsyncMock(return_value={"action": "seeky_interaction"})), \
                 patch.object(ht, "collect_room_sources", new=AsyncMock(return_value=[])), \
                 patch.object(autonomy, "_call_actor", new=AsyncMock(return_value=secret + " [心树结束]")), \
                 patch.object(ht, "reply_once", new=AsyncMock(return_value=secret)), \
                 patch.object(autonomy, "_ask_actor_json", new=model), \
                 patch.object(ht, "update_thread", new=AsyncMock(side_effect=RuntimeError(secret))), \
                 patch.object(autonomy.manager, "broadcast", new=AsyncMock()) as send:
                out = await autonomy._run_actor_once("aion", manual=True)
                self.assertFalse(out["ok"])
                self.assertEqual(expected, out["event"]["metadata"]["outcome"])
                self.assertIn(copy, out["event"]["title"])
                self.assertIn(copy, out["status_message"])
                self.assertNotIn(secret, repr(out))
                self.assertNotIn(secret, repr(send.await_args_list))

    async def test_actor_can_bring_a_piece_back_to_private_chat(self):
        """心树聊完，AI 自己挑一段发给知（走单聊通道）。"""
        sent = {}

        async def fake_ask_json(actor, instruction, **kwargs):
            return {
                "summary": "这次理清了。",
                "takeaway": {"target": "private_chat", "content": "知，我刚才在树里想到一件事。"},
            }

        async def fake_save_private_message(actor, content, attachments=None, **kwargs):
            sent["actor"] = actor
            sent["content"] = content
            sent["force_private"] = kwargs.get("force_private")
            return {"id": "msg_test_1"}

        async def fake_append_event(*args, **kwargs):
            return {"id": "idle_test_1"}

        with patch.object(autonomy, "_ask_actor_json", fake_ask_json), \
             patch.object(autonomy, "_save_private_message", fake_save_private_message), \
             patch.object(autonomy, "append_idle_event", fake_append_event):
            tree = await self._new_tree("aion")
            outcome = await ht._finish_hearttree_visit("aion", tree["id"], ["岚：说点什么"])

        self.assertEqual(outcome["target"], "private_chat")
        self.assertEqual(sent["actor"], "aion")
        self.assertEqual(sent["content"], "知，我刚才在树里想到一件事。")
        self.assertTrue(sent["force_private"], "必须走单聊，不能落到群聊")

    async def test_actor_takeaway_defaults_to_staying_in_the_tree(self):
        """不带走 = 留在树里，什么都不发。"""
        async def fake_ask_json(actor, instruction, **kwargs):
            return {"summary": "这次只是说说。", "takeaway": {"target": "stay", "content": ""}}

        async def fake_save_private_message(*args, **kwargs):
            raise AssertionError("留在树里时不该发单聊")

        with patch.object(autonomy, "_ask_actor_json", fake_ask_json), \
             patch.object(autonomy, "_save_private_message", fake_save_private_message):
            tree = await self._new_tree("connor")
            outcome = await ht._finish_hearttree_visit("connor", tree["id"], ["Lumi：说点什么"])
        self.assertEqual(outcome["target"], "stay")

    async def test_actor_can_take_several_exits_at_once(self):
        """收尾可以同时选多个出口：既写私人页，又跟你开个小窗。"""
        sent = {}

        async def fake_ask_json(actor, instruction, **kwargs):
            return {
                "summary": "两件事都做了。",
                "takeaway": [
                    {"target": "private_note", "content": "给自己留的一段。"},
                    {"target": "private_chat", "content": "知，我想跟你说个事。"},
                ],
            }

        async def fake_save_private_message(actor, content, attachments=None, **kwargs):
            sent["content"] = content
            return {"id": "msg_test_2"}

        async def fake_append_event(*args, **kwargs):
            return {"id": "idle_test_2"}

        with patch.object(autonomy, "_ask_actor_json", fake_ask_json), \
             patch.object(autonomy, "_save_private_message", fake_save_private_message), \
             patch.object(autonomy, "append_idle_event", fake_append_event):
            tree = await self._new_tree("aion")
            outcome = await ht._finish_hearttree_visit("aion", tree["id"], ["岚：说点什么"])

        self.assertEqual(len(outcome["taken"]), 2)
        self.assertEqual(outcome["target"], "private_note")
        self.assertEqual(sent["content"], "知，我想跟你说个事。")

    async def test_actor_can_write_a_locked_page_with_its_own_passphrase(self):
        """暗号页：AI 自己设暗号，还能留一句提示给知。"""
        async def fake_ask_json(actor, instruction, **kwargs):
            return {
                "summary": "藏了一个东西。",
                "takeaway": {
                    "target": "locked",
                    "content": "这段只给猜中暗号的人看。",
                    "passphrase": "临冬城的雪",
                    "hint": "北方那棵树上的东西",
                },
            }

        with patch.object(autonomy, "_ask_actor_json", fake_ask_json):
            tree = await self._new_tree("aion")
            outcome = await ht._finish_hearttree_visit("aion", tree["id"], ["岚：说点什么"])

        self.assertEqual(outcome["target"], "locked")
        notes = await rooms.list_room_notes("aion", viewer_id="aion")
        locked = [n for n in notes["items"] if n.get("status") == "locked"]
        self.assertEqual(len(locked), 1)
        self.assertTrue(locked[0].get("has_passphrase"), "暗号页必须真的设了暗号")
        self.assertEqual(locked[0]["passphrase_hint"], "北方那棵树上的东西")

    async def test_locked_without_passphrase_falls_back_to_private_note(self):
        """AI 没给暗号就不能成暗号页：退回私人页，内容不丢。"""
        async def fake_ask_json(actor, instruction, **kwargs):
            return {
                "summary": "想藏一下。",
                "takeaway": {"target": "locked", "content": "这段不给暗号。"},
            }

        with patch.object(autonomy, "_ask_actor_json", fake_ask_json):
            tree = await self._new_tree("connor")
            outcome = await ht._finish_hearttree_visit("connor", tree["id"], ["Lumi：说点什么"])

        self.assertEqual(outcome["target"], "private_note")
        notes = await rooms.list_room_notes("connor", viewer_id="connor")
        self.assertEqual(len([n for n in notes["items"] if n.get("status") == "locked"]), 0)


if __name__ == "__main__":
    unittest.main()
