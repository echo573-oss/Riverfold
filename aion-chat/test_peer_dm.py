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

        async def capture(actor, messages, room):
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
        recall.assert_awaited_once_with("本次接话", "", "connor", top_k=3)
        self.assertEqual(result["message"], "回答")

    async def test_opening_prompt_warns_before_door_choice_and_uses_own_activity_only(self):
        from datetime import datetime

        fixed_now = datetime(2026, 12, 30, 8, 30, 53)
        with patch("chatroom.recall_chatroom_memories", new=AsyncMock(return_value=[])), patch.object(
            self.peer, "_ask", new=AsyncMock(return_value={"mode": "closed"})
        ) as ask, patch.object(self.peer, "datetime") as mock_dt:
            mock_dt.now.return_value = fixed_now
            await self.peer._turn(
                "connor", {}, {"aion": "岚", "connor": "Lumi"}, [],
                id_="peer_new", mode="pending", opener_context="刚才自己的行动",
            )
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

        async def turn(actor, _room, _names, _transcript, *, id_, mode, opener_context):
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
