import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


class PeerDmTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if __name__ != "__main__":
            self.skipTest("由隔离子进程执行")
        import config
        import database
        import peer_dm
        from ws import manager

        directory = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
        for path in (config.DATA_DIR, config.DB_PATH, database.DB_PATH):
            self.assertTrue(Path(path).resolve().is_relative_to(directory), path)
        self.database, self.peer = database, peer_dm
        await database.init_db()
        async with database.get_db() as db:
            for table in ("peer_dm_exchanges", "chatroom_rooms", "chatroom_messages", "room_notes"):
                await db.execute(f"DELETE FROM {table}")
            await db.execute(
                "INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES ('existing','旧私聊','connor_1v1',1,1)"
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES ('old','existing','user','旧消息',1)"
            )
            await db.commit()
        self.events = self.enterContext(patch.object(manager, "broadcast", new_callable=AsyncMock))

    async def test_closed_never_persists_body_or_returns_it_and_saved_notes_are_individual(self):
        from context_builder import fetch_merged_timeline
        from rooms import list_room_notes

        secret = "闭门原文不能出现在任何聊天历史"
        turns = [
            {"mode": "closed", "sign": "准备惊喜", "message": secret},
            {"message": "我同意", "end": True},
        ]
        decisions = [
            {"save": True, "title": "自己记一笔", "summary": "我想记住这次商量。"},
            {"save": False, "confirm": "我知道出去就忘，仍然不带回。"},
        ]
        with patch.object(self.peer, "_turn", new=AsyncMock(side_effect=turns)), patch.object(
            self.peer, "_ask", new=AsyncMock(side_effect=decisions)
        ) as ask:
            exchange = await self.peer.start_exchange()
            self.assertIsNone(await self.peer.start_exchange())
            await self.peer._running
        self.assertEqual([arg.args[0] for arg in ask.await_args_list], ["aion", "connor"])
        self.assertTrue(all(secret in str(arg.args[1]) for arg in ask.await_args_list))
        for call in ask.await_args_list:
            self.assertIn("**不带回＝离开后失去这段记忆**", call.args[1][-1]["content"])
            self.assertIn("我知道出去就忘，仍然不带回。", call.args[1][-1]["content"])
        items = (await self.peer.list_exchanges())["items"]
        self.assertEqual([(item["mode"], item["sign"], item["state"], item["messages"]) for item in items],
                         [("closed", "准备惊喜", "done", [])])
        self.assertNotIn(secret, str(self.events.await_args_list))
        for who in ("aion", "connor"):
            timeline = await fetch_merged_timeline(who, 30, include_peer_dm=True)
            self.assertNotIn(secret, str(timeline))
            self.assertFalse(any(row["source"] == "peer_dm" for row in timeline))
        async with self.database.get_db() as db:
            rows = await db.execute_fetchall("SELECT messages_json FROM peer_dm_exchanges WHERE id=?", (exchange,))
            notes = await db.execute_fetchall("SELECT owner_id,status,content FROM room_notes WHERE source_ref=?", (exchange,))
        self.assertEqual(rows, [("[]",)])
        self.assertEqual(notes, [("aion", "private", "我想记住这次商量。")])
        other_view = await list_room_notes("aion", viewer_id="user")
        self.assertNotIn("我想记住这次商量。", str(other_view))

    async def test_open_round_limit_recent_context_and_no_copy_to_chat_history(self):
        from context_builder import fetch_merged_timeline, render_merged_timeline

        def replies(actor, *_args, **_kwargs):
            return {"mode": "open", "sign": "不应显示", "message": f"开门发言 {actor}", "end": False}

        with patch.object(self.peer, "_turn", new=AsyncMock(side_effect=replies)) as turn:
            exchange = await self.peer.start_exchange()
            await self.peer._running
        self.assertEqual(turn.await_count, 40)
        item, = (await self.peer.list_exchanges())["items"]
        self.assertEqual((item["mode"], item["sign"], item["state"]), ("open", "", "done"))
        self.assertEqual([m["sender"] for m in item["messages"]], ["aion", "connor"] * 20)
        for who in ("aion", "connor"):
            timeline = await fetch_merged_timeline(who, 12, include_peer_dm=True)
            self.assertEqual(len(timeline), 12)
            self.assertTrue(all(row["source"] == "peer_dm" for row in timeline))
            self.assertIn("两人开门对话（知未参与）", str(render_merged_timeline(timeline, who)))
            excluded = await fetch_merged_timeline(who, 12, include_peer_dm=True, exclude_peer_id=exchange)
            self.assertFalse(any(row["source"] == "peer_dm" for row in excluded))
        async with self.database.get_db() as db:
            self.assertEqual(await db.execute_fetchall("SELECT id,content FROM chatroom_messages"), [("old", "旧消息")])

    async def test_prompt_uses_actor_only_timeline_relevant_memories_and_private_logging(self):
        import system_logs

        async def capture(actor, messages, room, **kwargs):
            self.assertTrue(system_logs.is_private_model_call())
            self.assertIn(self.peer.SHARING_HINT, str(messages))
            self.assertIn("旧消息", str(messages))
            self.assertIn("相关卡片", str(messages))
            self.assertIn("本次接话", str(messages))
            self.assertIn("**不带回＝离开后失去这段记忆**", str(messages))
            self.assertNotIn("只有发起方拿到的行动情况", str(messages))
            return {"message": "回答", "end": True}

        with patch("chatroom.recall_chatroom_memories", new=AsyncMock(return_value=[{"content": "相关卡片"}])) as recall:
            with patch.object(self.peer, "_ask", side_effect=capture):
                result = await self.peer._turn(
                    "connor", {}, {"aion": "岚", "connor": "Lumi"},
                    [{"sender": "aion", "content": "本次接话"}], id_="peer_new", mode="closed",
                    opener_context="只有发起方拿到的行动情况",
                )
        recall.assert_awaited_once_with("本次接话", "", "connor", top_k=5, extra_matches=[])
        self.assertEqual(result["message"], "回答")

    async def test_opening_prompt_warns_before_door_choice_and_uses_own_activity_only(self):
        from datetime import datetime

        fixed_now = datetime(2026, 12, 30, 8, 30, 53)
        with patch("chatroom.recall_chatroom_memories", new=AsyncMock(return_value=[])) as recall, patch.object(
            self.peer, "_ask", new=AsyncMock(return_value={"mode": "closed"})
        ) as ask, patch.object(self.peer, "datetime") as mock_dt:
            mock_dt.now.return_value = fixed_now
            await self.peer._turn(
                "connor", {}, {"aion": "岚", "connor": "Lumi"}, [],
                id_="peer_new", mode="pending", opener_context="刚才自己的行动",
            )
        recall.assert_awaited_once_with("刚才自己的行动", "", "connor", top_k=5, extra_matches=[])
        messages = ask.await_args.args[1]
        self.assertIn("系统当前的准确时间是 2026年12月30日  08:30:53", str(messages))
        self.assertIn("刚才自己的行动", str(messages))
        self.assertIn("请你决定开门", messages[-1]["content"])
        self.assertIn("**不带回＝离开后失去这段记忆**", messages[-1]["content"])

    async def test_declining_without_exact_confirmation_requires_another_choice(self):
        decisions = [{"save": False}, {"save": False, "confirm": "我知道出去就忘，仍然不带回。"}]
        with patch.object(self.peer, "_ask", new=AsyncMock(side_effect=decisions)) as ask, patch(
            "rooms.create_room_note", new=AsyncMock()
        ) as write:
            await self.peer._takeaway(
                "aion", {}, {"aion": "岚", "connor": "Lumi"},
                [{"sender": "connor", "content": "闭门原文"}], "peer_test",
            )
        self.assertEqual(2, ask.await_count)
        self.assertIn("请按上面的两个选项重新确认", ask.await_args.args[1][-1]["content"])
        write.assert_not_awaited()

    async def test_self_initiated_exchange_respects_switch_and_starts_with_selected_actor(self):
        from antigravity_cli import PRIORITY_BACKGROUND, current_agy_priority
        from autonomy_state import WakeDeliverySkipped, update_actor_config, wake_chat_action, wake_delivery_scope

        await update_actor_config("connor", enabled=True, actions={"role_chat": False})
        with wake_delivery_scope("connor", 100), wake_chat_action("role_chat"):
            with self.assertRaisesRegex(WakeDeliverySkipped, "action_disabled"):
                await self.peer.start_exchange(opener="connor")
        self.assertEqual([], (await self.peer.list_exchanges())["items"])

        await update_actor_config("connor", enabled=True, actions={"role_chat": True})
        seen = []

        async def turn(actor, _room, _names, _transcript, *, id_, mode, opener_context, remembered):
            self.assertEqual(PRIORITY_BACKGROUND, current_agy_priority())
            seen.append((actor, opener_context))
            return {"mode": "open", "message": "只存到他们俩", "end": True}

        with patch.object(self.peer, "_turn", new=turn):
            with wake_delivery_scope("connor", 100), wake_chat_action("role_chat"):
                exchange = await self.peer.start_exchange(opener="connor", opener_context="上一项行动，仅我可见")
            await self.peer._running
        self.assertEqual([("connor", "上一项行动，仅我可见"), ("aion", "")], seen)
        item, = (await self.peer.list_exchanges())["items"]
        self.assertEqual((exchange, "connor", "open"), (item["id"], item["opener"], item["mode"]))
        async with self.database.get_db() as db:
            self.assertEqual(await db.execute_fetchall("SELECT id FROM chatroom_messages"), [("old",)])

    async def test_scoped_workers_reuse_json_turns_and_cold_recover_whole_cards(self):
        from functools import partial

        import ai_providers
        import codex_app_server
        from system_logs import is_private_model_call, list_logs
        from test_codex_app_server import _MultiTurnProcess, _MultiTurnStdin

        exchange = "peer_hot_fixture"
        regular_key = "codex:ordinary"
        scopes = [f"codex:{self.peer._session_scope(exchange, who)}" for who in ("aion", "connor")]
        name = {"aion": "岚", "connor": "Lumi"}
        card = "山茶标记\n- 这不是另一张卡。\n" + "尾字保持完整。" * 50
        companion_card = "栀子标记仅属于 Lumi"
        same_turns = {
            "aion": [
                {"mode": "closed", "sign": "纸灯", "message": "半句话\n下半句"},
                {"message": "闭门句二", "end": False},
                {"message": "闭门句三", "end": False},
            ],
            "connor": [
                {"message": "Lumi 第一次接话", "end": False},
                {"message": "Lumi 第二次接话", "end": False},
            ],
        }
        processes = {}
        counts = {"aion": 0, "connor": 0}
        recall_counts = {"aion": 0, "connor": 0}
        payloads = []

        class JsonStdin(_MultiTurnStdin):
            def _emit(wire, payload):
                if payload.get("method") == "item/agentMessage/delta" and hasattr(wire.process, "actor"):
                    actor = wire.process.actor
                    reply = same_turns[actor][counts[actor]]
                    counts[actor] += 1
                    payload["params"]["delta"] = json.dumps(reply, ensure_ascii=False)
                super()._emit(payload)

        async def stream(command, **kwargs):
            key = kwargs.get("session_key")

            async def spawn(*_args, **_kwargs):
                proc = _MultiTurnProcess()
                proc.stdin = JsonStdin(proc)
                if key in scopes:
                    proc.actor = ("aion", "connor")[scopes.index(key)]
                processes.setdefault(key, []).append(proc)
                return proc

            async for event in codex_app_server.stream_codex_app_server(command, spawn=spawn, **kwargs):
                yield event

        async def recall(actor, query, *, top_k, extra_matches):
            self.assertTrue(is_private_model_call())
            self.assertEqual(top_k, 5)
            recall_counts[actor] += 1
            if actor == "connor":
                return [{"content": companion_card}]
            if recall_counts[actor] == 2:
                extra_matches.append({"content": "达标补位卡"})
                return [{"content": card}, {"content": "只在第二次出现的新卡"}]
            return [{"content": card}] if recall_counts[actor] == 1 else []

        ask = self.peer._ask

        async def capture(actor, messages, room, **kwargs):
            reply = await ask(actor, messages, room, **kwargs)
            meta = kwargs["meta"]
            payloads.append(meta.get("_private_cli_turn", {}))
            return reply

        async def room_recall(query, room_id, actor, **kwargs):
            self.assertEqual((room_id, actor), ("", "connor"))
            return await recall(actor, query, **kwargs)

        model = "Codex-5.6-Sol"
        room = {"aion_model": model, "connor_model": model}
        transcript, remembered = [], {"aion": {}, "connor": {}}
        self.addAsyncCleanup(codex_app_server.close_codex_sessions)
        with patch.object(ai_providers, "stream_codex_app_server", stream), patch.object(
            ai_providers, "get_codex_script", return_value="mock-codex.js",
        ), patch.object(ai_providers, "_build_codex_chat_environment", return_value={}), patch.object(
            ai_providers, "_codex_chat_workspace", return_value="mock-workspace",
        ), patch.object(ai_providers, "get_cli_version", new=AsyncMock(return_value="mock")), patch.object(
            self.peer, "_ask", capture,
        ), patch("chatroom.recall_main_chat_memories", partial(recall, "aion")), patch(
            "chatroom.recall_chatroom_memories", room_recall,
        ), patch("capabilities.is_capability_enabled", return_value=True):
            for ix, who in enumerate(("aion", "connor", "aion", "connor", "aion")):
                if ix == 4:
                    await codex_app_server.close_codex_sessions(scopes[0])
                reply = await self.peer._turn(
                    who, room, name, transcript, id_=exchange, mode="closed" if ix else "pending",
                    opener_context="虚构纸灯展的开场行动" if who == "aion" else "", remembered=remembered[who],
                )
                transcript.append({"sender": who, "content": reply["message"]})
            # 其他作用域在清理本场时必须保留。
            async for _ in stream(
                ["ordinary"], env={}, cwd="mock-workspace", model="mock", prompt="另外的聊天",
                image_paths=[], reasoning_summary="auto", session_key=regular_key,
            ):
                pass
            await self.peer._close_sessions(exchange, tuple(name))
            self.assertEqual(set(codex_app_server._SESSION_POOL._workers), {regular_key})
            self.assertIsNone(processes[regular_key][0].returncode)
            self.assertTrue(all(proc.returncode is not None for key in scopes for proc in processes[key]))

        self.assertEqual([p.get("reused") for p in payloads], [False, False, True, True, False],
                         [p.get("miss_reason") for p in payloads])
        self.assertEqual((payloads[2]["deduped"], payloads[2]["backfilled"]), (1, 1))
        self.assertLess(payloads[2]["sent_chars"], payloads[2]["full_chars"])
        self.assertEqual([len(processes[key]) for key in scopes], [2, 1])

        def prompt(proc, number):
            return [m["params"]["input"][0]["text"] for m in proc.messages if m["method"] == "turn/start"][number]

        lan, restarted = processes[scopes[0]]
        lumi, = processes[scopes[1]]
        self.assertIn(card, prompt(lan, 0))
        self.assertNotIn(card, prompt(lan, 1))
        self.assertIn("达标补位卡", prompt(lan, 1))
        self.assertIn(card, prompt(restarted, 0))
        self.assertIn("只在第二次出现的新卡", prompt(restarted, 0))
        self.assertIn("达标补位卡", prompt(restarted, 0))
        self.assertNotIn(companion_card, prompt(restarted, 0))
        self.assertNotIn(card, prompt(lumi, 0))
        self.assertNotIn(companion_card, prompt(lumi, 1))
        self.assertNotIn("半句话", str(processes[regular_key][0].messages))
        self.assertNotIn("闭门句二", str(list_logs()))


    async def test_private_layout_and_raw_response_dump_never_keep_plaintext(self):
        import ai_providers
        import context_blocks
        from system_logs import private_model_call

        secret = "只在临时模型调用出现的暗号"
        messages = [
            {"role": "user", "content": secret + str(i), "_timeline_sender": "user"}
            for i in range(context_blocks.TIMELINE_CACHE_MIN_WINDOW + 2)
        ] + [context_blocks.context_message(context_blocks.CTX_RUNTIME, "系统时间")]
        context_blocks.clear_timeline_cache_anchors()
        self.addCleanup(context_blocks.clear_timeline_cache_anchors)
        with private_model_call(), tempfile.TemporaryDirectory() as directory:
            laid_out = context_blocks.apply_prompt_cache_layout(messages, enabled=True, scope_key="other-private-call")
            self.assertEqual(sum("_timeline_sender" in m for m in laid_out), len(messages) - 1)
            self.assertFalse(context_blocks._TIMELINE_ANCHOR_BUCKETS)
            path = ai_providers._save_model_raw_response(
                messages=messages, model_key="test", trace_label="private", raw_response=secret, filtered_response=secret,
                started_at=1, finished_at=2, log_dir=Path(directory),
            )
            self.assertIsNone(path)
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_cancelled_exchange_cleans_both_scopes_and_keeps_closed_body_out(self):
        entered = asyncio.Event()

        async def turn(actor, room, names, transcript, **kwargs):
            if not transcript:
                return {"mode": "closed", "sign": "纸灯", "message": "取消前的闭门暗号"}
            entered.set()
            await asyncio.Future()

        with patch.object(self.peer, "_turn", side_effect=turn), patch(
            "codex_app_server.close_codex_sessions", new_callable=AsyncMock,
        ) as close_codex, patch("antigravity_cli.close_antigravity_sessions", new_callable=AsyncMock) as close_agy, patch(
            "antigravity_acp.close_sessions", new_callable=AsyncMock,
        ) as close_acp:
            exchange = await self.peer.start_exchange()
            await asyncio.wait_for(entered.wait(), 5)
            await self.peer.stop()
        keys = [self.peer._session_scope(exchange, actor) for actor in ("aion", "connor")]
        for close, prefix in ((close_codex, "codex:"), (close_agy, "agy:"), (close_acp, "")):
            self.assertEqual([call.args for call in close.await_args_list], [(prefix + key,) for key in keys])
        item, = (await self.peer.list_exchanges())["items"]
        self.assertEqual((item["state"], item["messages"]), ("interrupted", []))

    async def test_lumi_live_notification_uses_room_type_not_speaker(self):
        from ws import _with_notification_room_type

        dm = await _with_notification_room_type({"type": "chatroom_msg_created", "data": {"room_id": "existing", "sender": "connor"}})
        self.assertEqual(dm["data"]["room_type"], "connor_1v1")

    async def test_invitation_allows_local_and_mobile_clients_with_conflict_guard(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routes import peer_dm as routes

        app = FastAPI()
        app.include_router(routes.router, prefix="/api/chatroom")
        endpoint = "/api/chatroom/peer-dm"
        with patch.object(routes, "start_exchange", new=AsyncMock(side_effect=["fake_mobile", "fake_local", None])) as start:
            with TestClient(app, base_url="http://localhost:8080", client=("192.168.2.5", 12345)) as mobile:
                self.assertEqual(mobile.get(endpoint).status_code, 200)
                mobile_resp = mobile.post(endpoint, headers={"Origin": "http://localhost:8080"})
                self.assertEqual((mobile_resp.status_code, mobile_resp.json()), (202, {"id": "fake_mobile"}))
            with TestClient(app, base_url="http://localhost:8080", client=("127.0.0.1", 12345)) as local:
                local_resp = local.post(endpoint, headers={"Origin": "http://localhost:8080"})
                self.assertEqual((local_resp.status_code, local_resp.json()), (202, {"id": "fake_local"}))
                conflict_resp = local.post(endpoint, headers={"Origin": "http://localhost:8080"})
                self.assertEqual(conflict_resp.status_code, 409)
        self.assertEqual(start.await_count, 3)


class PeerDmIsolationRunner(unittest.TestCase):
    def test_isolated_process(self):
        if __name__ == "__main__":
            self.skipTest("隔离测试入口")
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "AIONSHOME_DATA_DIR": directory}
            result = subprocess.run(
                [sys.executable, __file__], capture_output=True, encoding="utf-8",
                errors="replace", env={**env, "PYTHONIOENCODING": "utf-8"}, timeout=75,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
