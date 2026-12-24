"""私聊同步独立审核沉淀：缺陷回归与故障注入测试。

全部使用隔离临时目录与合成数据，不访问真实数据库，不调用外部模型；
关键路径禁止 mock 掉 ws.manager.broadcast 或事务校验。
"""
import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

import autonomy
import cancelled_reply
import wish_pool
from generation_control import Generation
from routes import files
from test_private_sync import FrameSink

import chat_svg_attachments
import config
import database
import kitchen
import kitchen_sentinel
import private_messages
import rps
import ws
from routes import chat as chat_routes
from routes import sync as sync_routes
from routes import web_cards as web_card_routes
from stream_safety import StreamSafetyResult
from sync_test_db import SyncDbSeed


class _IsolatedPrivateSyncCase(unittest.IsolatedAsyncioTestCase):
    _db_seed = SyncDbSeed()

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_root = Path(tmp.name).resolve()
        self.db_path = self.tmp_root / "synthetic.db"
        self.uploads_dir = self.tmp_root / "uploads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)

        self.socket = FrameSink()
        for item in (
            patch.object(ws.manager, "active", [self.socket]),
            patch("ws._offer_wechat_mode_event"),
            patch("sentinel_dispatch.observe_message_event"),
            patch("proactive_companionship.DB_PATH", self.db_path),
            patch.object(config, "DATA_DIR", self.tmp_root),
            patch.object(config, "DB_PATH", self.db_path),
            patch.object(database, "DB_PATH", self.db_path),
            patch.object(config, "UPLOADS_DIR", self.uploads_dir),
        ):
            item.start()
            self.addCleanup(item.stop)

        assert Path(config.DATA_DIR).resolve() == self.tmp_root
        assert Path(config.DB_PATH).resolve().is_relative_to(self.tmp_root)
        assert Path(database.DB_PATH).resolve().is_relative_to(self.tmp_root)
        await self._db_seed.prepare(self.db_path)

    def connect(self):
        return database.connect_db(self.db_path)

    async def rows(self, sql, params=()):
        async with self.connect() as db:
            return await (await db.execute(sql, params)).fetchall()


class PrivateSyncBugRegressions(_IsolatedPrivateSyncCase):
    """独立审核复现的真实缺陷回归：整改后须不放宽断言、不 mock 真实广播全部通过。"""

    async def test_web_card_private_edit_commits_with_sync_event_and_real_broadcast(self):
        anim_svg = (
            '<svg viewBox="0 0 100 100"><title>旧标题</title>'
            '<circle id="dot" cx="50" cy="50" r="15" fill="#999">'
            '<animate attributeName="r" values="15;25;15" dur="1s" begin="dot.click"/>'
            '</circle></svg>'
        )
        _, _, cards = chat_svg_attachments.extract_svg_media(anim_svg, allow_interactive=True)
        card = cards[0]
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?,?,?,?)",
                ("conv_wc", "测试", 1.0, 1.0),
            )
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                ("msg_wc", "conv_wc", "assistant", "看动画", 2.0, json.dumps([card], ensure_ascii=False)),
            )
            await db.commit()

        sent_frames = self.socket.frames

        result = await web_card_routes.change_card(
            "private",
            "msg_wc",
            card["id"],
            web_card_routes.CardChange(revision=1, title="星星灯"),
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["card"]["title"], "星星灯")
        self.assertEqual(result["card"]["revision"], 2)

        sync_rows = await self.rows("SELECT seq, event_type, entity_id, payload FROM sync_events ORDER BY seq")
        self.assertEqual(len(sync_rows), 1)
        seq, event_type, entity_id, raw_payload = sync_rows[0]
        self.assertEqual((event_type, entity_id), ("msg_updated", "msg_wc"))
        payload = json.loads(raw_payload)
        self.assertEqual(payload["content"], "看动画")
        self.assertEqual(payload["role"], "assistant")
        self.assertEqual(payload["conv_id"], "conv_wc")
        self.assertEqual(payload["attachments"][0]["title"], "星星灯")

        msg_frames = [f for f in sent_frames if f.get("type") == "msg_updated"]
        self.assertEqual(len(msg_frames), 1)
        self.assertEqual(msg_frames[0]["sync_seq"], seq)
        self.assertEqual(msg_frames[0]["data"]["content"], "看动画")
        self.assertEqual(msg_frames[0]["data"]["attachments"][0]["title"], "星星灯")

        self.assertEqual(msg_frames[0]["data"], payload)
        self.assertEqual(payload["created_at"], 2.0)
        app = FastAPI()
        app.include_router(web_card_routes.router)
        url = f"/api/web-cards/private/msg_wc/{card['id']}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            conflict = await client.post(url, json={"revision": 1, "title": "旧编辑"})
            self.assertEqual(conflict.status_code, 409)
            await self.reject_updates()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "sync fault"):
                await client.post(url, json={"revision": 2, "title": "不能落盘"})
        stored, = await self.rows("SELECT attachments FROM messages WHERE id='msg_wc'")
        self.assertEqual(json.loads(stored[0]), payload["attachments"])
        self.assertEqual(len(await self.rows("SELECT seq FROM sync_events")), 1)
        self.assertEqual(len([f for f in sent_frames if f["type"] == "msg_updated"]), 1)

    async def reject_updates(self):
        async with self.connect() as db:
            await db.execute("""CREATE TRIGGER reject_updates BEFORE INSERT ON sync_events
                                WHEN NEW.event_type='msg_updated'
                                BEGIN SELECT RAISE(ABORT,'sync fault'); END""")
            await db.commit()

    async def run_kitchen(self):
        with patch.object(kitchen, "get_db", side_effect=self.connect), \
             patch.object(kitchen, "enabled", return_value=True):
            await kitchen.ensure_schema()
            async with self.connect() as db:
                await db.execute("UPDATE kitchen_state SET enabled=1, activated_at=0 WHERE id=1")
                await db.execute(
                    "INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c1','t',1,1)"
                )
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                    ("m_k1", "c1", "user", "刚买了两根黄瓜", 10.0, "[]"),
                )
                await db.commit()

            await kitchen_sentinel.enqueue_event({
                "type": "msg_created",
                "data": {
                    "id": "m_k1", "conv_id": "c1", "role": "user",
                    "content": "刚买了两根黄瓜", "created_at": 10.0, "attachments": [],
                },
            })
            with patch.object(
                kitchen_sentinel,
                "_call_model",
                AsyncMock(return_value={
                    "changes": [{"op": "add", "name": "黄瓜", "amount": 2, "unit": "根", "evidence": "买了两根黄瓜"}]
                }),
            ), patch.object(kitchen, "notify", AsyncMock()):
                await kitchen_sentinel.run_pending_once()

    async def test_kitchen_sentinel_private_update_emits_sync_event_and_broadcast(self):
        sent_frames = self.socket.frames
        await self.run_kitchen()
        atts = json.loads((await self.rows("SELECT attachments FROM messages WHERE id='m_k1'"))[0][0])
        self.assertTrue(any(a.get("type") == "kitchen_updated" for a in atts))

        sync_rows = await self.rows(
            "SELECT seq, event_type, entity_id, payload FROM sync_events WHERE event_type='msg_updated'"
        )
        self.assertEqual(len(sync_rows), 1)
        seq, _, entity_id, raw_payload = sync_rows[0]
        self.assertEqual(entity_id, "m_k1")
        self.assertTrue(any(a.get("type") == "kitchen_updated" for a in json.loads(raw_payload)["attachments"]))

        live_updates = [f for f in sent_frames if f.get("type") == "msg_updated" and f["data"]["id"] == "m_k1"]
        self.assertEqual(len(live_updates), 1)
        self.assertEqual(live_updates[0]["sync_seq"], seq)

        self.assertEqual(live_updates[0]["data"], json.loads(raw_payload))
        self.assertEqual(live_updates[0]["data"]["content"], "刚买了两根黄瓜")
        self.assertEqual(live_updates[0]["data"]["attachments"], atts)
        self.assertEqual(sum(a.get("type") == "kitchen_updated" for a in atts), 1)

    async def test_kitchen_sync_failure_rolls_back_inventory_marker_and_receipt(self):
        await self.reject_updates()
        await self.run_kitchen()
        self.assertEqual(await self.rows("SELECT status FROM kitchen_jobs"), [("failed",)])
        self.assertEqual(await self.rows("SELECT * FROM kitchen_events"), [])
        self.assertEqual(await self.rows("SELECT * FROM sync_events"), [])
        self.assertEqual(await self.rows("SELECT attachments FROM messages WHERE id='m_k1'"), [("[]",)])
        with patch.object(kitchen, "get_db", side_effect=self.connect):
            self.assertEqual((await kitchen.snapshot())["items"], [])
        self.assertFalse(any(f["type"] == "msg_updated" for f in self.socket.frames))

    async def test_stopped_chat_reply_sse_queue_matches_persisted_clean_content(self):
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c1','t',1,1)"
            )
            await db.commit()

        queue = asyncio.Queue()
        await chat_routes._save_stopped_chat_reply(
            "c1",
            "m_stop",
            "hi [NEXT_CHAT:9] <autonomy_state>{}</autonomy_state>",
            StreamSafetyResult(committed_text="hi", stop_reason="timeout", notice="已停止"),
            queue,
        )

        sse_item = await queue.get()
        ws_event, = [f for f in self.socket.frames if f["type"] == "msg_created"]
        replay, = (await sync_routes.sync_changes(after=0, limit=10))["events"]
        self.assertEqual(sse_item["message"], ws_event["data"])
        self.assertEqual(replay["data"], ws_event["data"])
        db_content = (await self.rows("SELECT content FROM messages WHERE id='m_stop'"))[0][0]
        self.assertEqual(ws_event["data"]["content"], db_content)
        self.assertEqual(sse_item["message"]["content"], db_content)
        self.assertNotIn("NEXT_CHAT", sse_item["message"]["content"])
        self.assertNotIn("autonomy_state", sse_item["message"]["content"])

    async def test_autonomy_returns_and_speaks_the_committed_reply(self):
        async with self.connect() as db:
            await db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES('desk','t',1,1)")
            await db.commit()
        with (patch.object(autonomy, "_latest_conversation", return_value=("desk", "test")),
              patch.object(ws.manager, "any_tts_enabled", return_value=True),
              patch.object(ws.manager, "get_tts_voice", return_value="voice"),
              patch.object(autonomy, "synthesize_message_tts_later") as tts,
              patch.object(files, "export_conversation")):
            result = await autonomy._save_aion_private_message("hi [NEXT_CHAT:9] <autonomy_state>{}</autonomy_state>")
        self.assertEqual(result["content"], "hi")
        tts.assert_called_once()
        self.assertEqual(tts.call_args.args[1], result["content"])
        self.assertEqual(result, (await sync_routes.sync_changes(after=0, limit=1))["events"][0]["data"])
        frame, = [f for f in self.socket.frames if f["type"] == "msg_created"]
        self.assertEqual(result, frame["data"])
        self.assertEqual(await self.rows("SELECT content FROM messages"), [("hi",)])

    async def test_cancelled_reply_replays_once_but_only_stops_live(self):
        async with self.connect() as db:
            await db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES('desk','t',1,1)")
            await db.commit()
        scope = Generation("private", "desk", "partial")
        scope.partials = {"r": {"id": "r", "content": "收到啦。[TOY:unfinished"}}
        for _ in range(2):
            await cancelled_reply.save_cancelled_replies(scope, chat_routes._visible_ai_text)
        self.assertEqual([f["type"] for f in self.socket.frames], ["generation_stopped"] * 2)
        replay, = (await sync_routes.sync_changes(after=0, limit=5))["events"]
        self.assertEqual(replay["type"], "msg_created")
        self.assertTrue(replay["data"]["interrupted"])
        self.assertEqual(replay["data"]["content"], "收到啦。")
        self.assertEqual(replay["data"], self.socket.frames[0]["data"]["messages"][0])

    async def test_file_replace_replays_refresh_not_historical_notifications(self):
        async with self.connect() as db:
            await db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES('desk','t',1,1)")
            await db.execute("INSERT INTO messages(id,conv_id,role,content,created_at) VALUES('m','desk','user','old',2)")
            await db.commit()
        body = files.FileContent(content="### 你 · 2026-11-18 12:34:56\n改后的消息\n")
        with (patch.object(files, "CHATS_DIR", self.tmp_root),
              patch.object(config, "INDEX_PATH", self.tmp_root / "_index.json"),
              patch.object(files, "load_worldbook", return_value={"user_name": "你", "ai_name": "AI"})):
            await files.save_chat_file("desk", body)
        events = (await sync_routes.sync_changes(after=0, limit=10))["events"]
        self.assertEqual([e["type"] for e in events], ["conv_updated", "file_synced"])
        self.assertEqual(events[-1]["data"], {"conv_id": "desk"})
        self.assertEqual([f["sync_seq"] for f in self.socket.frames if "sync_seq" in f], [1, 2])
        self.assertEqual(await self.rows("SELECT content FROM messages"), [("改后的消息",)])

    async def test_wish_card_replays_full_message_once_and_rolls_back(self):
        attachments = [{"type": "wish_fulfillment", "wish_id": "wish", "status": "active"}, "/uploads/keep.jpg"]
        async with self.connect() as db:
            await db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES('desk','t',1,1)")
            await db.execute("INSERT INTO messages(id,conv_id,role,content,created_at,attachments) "
                             "VALUES('w','desk','assistant','wish text',2,?)", (json.dumps(attachments),))
            await db.commit()
        for _ in range(2):
            await wish_pool._sync_wish_card_status("wish", "fulfilled")
        await self.reject_updates()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "sync fault"):
            await wish_pool._sync_wish_card_status("wish", "released")
        event, = (await sync_routes.sync_changes(after=0, limit=10))["events"]
        frame, = self.socket.frames
        self.assertEqual(event["type"], "msg_updated")
        self.assertEqual(event["data"], frame["data"])
        self.assertEqual(event["data"]["content"], "wish text")
        attachments[0]["status"] = "fulfilled"
        self.assertEqual(event["data"]["attachments"], attachments)
        self.assertEqual(json.loads((await self.rows("SELECT attachments FROM messages"))[0][0]), attachments)


class PrivateSyncFaultInjectionTests(_IsolatedPrivateSyncCase):
    """故障注入、多表原子回滚、并发收敛、部分断线补读与旧库兼容验证。"""

    async def test_delete_message_sync_failure_rolls_back_memories_and_message(self):
        async with self.connect() as db:
            await db.execute("CREATE TABLE IF NOT EXISTS post_sentinel_jobs (message_id TEXT)")
            await db.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c1','t',1,1)")
            await private_messages.insert_private_message(db, {
                "id": "m_del", "conv_id": "c1", "role": "assistant",
                "content": "keep me", "created_at": 10.0, "attachments": [],
            })
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, source_conv, source_msg_id) "
                "VALUES ('mem1','x','daily',10,'c1','[\"private:m_del\"]')"
            )
            await db.execute(
                "CREATE TRIGGER fail_del BEFORE INSERT ON sync_events "
                "WHEN NEW.event_type='msg_deleted' BEGIN SELECT RAISE(ABORT,'del fail'); END"
            )
            await db.commit()

        with patch("window_toc.apply_messages_changed_in_tx", AsyncMock(return_value=False)):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "del fail"):
                await chat_routes.delete_message("m_del")

        self.assertEqual(self.socket.frames, [])
        self.assertEqual(await self.rows("SELECT id FROM messages WHERE id='m_del'"), [("m_del",)])
        self.assertEqual(await self.rows("SELECT id FROM memories WHERE id='mem1'"), [("mem1",)])
        self.assertEqual(await self.rows("SELECT count(*) FROM sync_events"), [(1,)])

    async def test_rps_invitation_and_user_message_roll_back_together_on_user_sync_failure(self):
        async with self.connect() as db:
            await db.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c1','t',1,1)")
            await db.execute(
                "INSERT INTO rps_rounds(id,scope,source_id,actor,initiator,status,created_at,updated_at) "
                "VALUES('r1','private','c1','aion','user','draft',1,1)"
            )
            await db.execute(
                "CREATE TRIGGER fail_user_msg BEFORE INSERT ON sync_events "
                "WHEN NEW.event_type='msg_created' AND NEW.payload LIKE '%\"role\":\"user\"%' "
                "BEGIN SELECT RAISE(ABORT,'user sync fail'); END"
            )
            await db.commit()

        with patch.object(chat_routes, "record_aion_private_active", AsyncMock()), \
             patch.object(chat_routes, "_with_link_previews", AsyncMock(return_value=[])), \
             patch.object(chat_routes, "fill_shared_preview", AsyncMock(return_value=[])), \
             patch.object(rps, "_names", return_value={"aion": "A", "user": "U"}):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "user sync fail"):
                await chat_routes.send_message("c1", chat_routes.MsgCreate(content="play rps", rps_round_id="r1"))

        self.assertEqual(self.socket.frames, [])
        self.assertEqual(await self.rows("SELECT status FROM rps_rounds WHERE id='r1'"), [("draft",)])
        self.assertEqual(await self.rows("SELECT id FROM messages"), [])
        self.assertEqual(await self.rows("SELECT * FROM message_ingress_dedupe"), [])
        self.assertEqual(await self.rows("SELECT * FROM sync_events"), [])

    async def test_stale_dedupe_concurrent_retry_creates_single_message_and_event(self):
        async with self.connect() as db:
            await db.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c1','t',1,1)")
            key = chat_routes.build_message_dedupe_key(
                target_type="private", target_id="c1", sender="user", content="race_msg", attachments=[],
            )
            await db.execute(
                "INSERT INTO message_ingress_dedupe (dedupe_key, target_type, target_id, message_id, created_at) "
                "VALUES (?,?,?,?,?)",
                (key, "private", "c1", "deleted_old", time.time()),
            )
            await db.commit()

        # 真正通过 WS 校验和发送后，在后置播放入口注入中断，避免继续进入模型。
        with patch("expressive_voice.start_message", side_effect=ConnectionError("stop_after_commit")), \
             patch.object(chat_routes, "record_aion_private_active", AsyncMock()), \
             patch.object(chat_routes, "_with_link_previews", AsyncMock(return_value=[])), \
             patch.object(chat_routes, "fill_shared_preview", AsyncMock(return_value=[])):
            results = await asyncio.gather(
                *(chat_routes.send_message("c1", chat_routes.MsgCreate(content="race_msg")) for _ in range(12)),
                return_exceptions=True,
            )

        self.assertTrue(all(isinstance(r, ConnectionError) for r in results), results)
        self.assertEqual(len(self.socket.frames), 12)
        self.assertCountEqual([f["sync_seq"] for f in self.socket.frames], [1] + [None] * 11)
        self.assertEqual(await self.rows("SELECT count(*) FROM messages"), [(1,)])
        self.assertEqual(await self.rows("SELECT count(*) FROM sync_events"), [(1,)])

    async def test_concurrent_mixed_mutations_converge_via_http_sync_replay(self):
        async with self.connect() as db:
            await db.execute("CREATE TABLE IF NOT EXISTS post_sentinel_jobs (message_id TEXT)")
            await db.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c1','t',1,1)")
            for i in range(4):
                await private_messages.insert_private_message(db, {
                    "id": f"seed_{i}", "conv_id": "c1", "role": "assistant",
                    "content": f"seed {i}", "created_at": 10.0 + i, "attachments": [],
                })
            await db.commit()

        async def insert_worker(idx):
            async with self.connect() as db:
                await private_messages.insert_private_message(db, {
                    "id": f"w_{idx}", "conv_id": "c1",
                    "role": "user" if idx % 2 == 0 else "assistant",
                    "content": f"msg {idx}", "created_at": 100.0 + idx, "attachments": [],
                })
                await db.commit()

        with patch.object(chat_routes, "export_conversation", AsyncMock()), \
             patch("window_toc.apply_messages_changed_in_tx", AsyncMock(return_value=False)), \
             patch("post_sentinel.prune_sources", AsyncMock()):
            tasks = [insert_worker(i) for i in range(8)]
            tasks.extend([
                chat_routes.update_message("seed_0", chat_routes.MsgUpdate(content="seed 0 edited")),
                chat_routes.toggle_star_message("seed_1"),
                chat_routes.update_message_feedback(
                    "seed_2", chat_routes.MessageFeedbackUpdate(rating="like", reason="good")
                ),
                chat_routes.delete_message("seed_3"),
            ])
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)

        self.assertEqual([o for o in outcomes if isinstance(o, BaseException)], [])

        app = FastAPI()
        app.include_router(sync_routes.router)
        replayed = {}
        after = 0
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            while True:
                page = (await client.get(f"/api/sync/changes?after={after}&limit=5")).json()
                for ev in page["events"]:
                    d = ev["data"]
                    if ev["type"] in ("msg_created", "msg_updated"):
                        replayed[d["id"]] = (d["content"], d.get("starred") or 0, d.get("ai_feedback_rating") or "")
                    elif ev["type"] == "msg_deleted":
                        replayed.pop(d["id"], None)
                    after = max(after, ev["sync_seq"])
                if not page["has_more"]:
                    break

        db_state = {
            r[0]: (r[1], r[2] or 0, r[3] or "")
            for r in await self.rows("SELECT id, content, starred, ai_feedback_rating FROM messages")
        }
        seqs = [r[0] for r in await self.rows("SELECT seq FROM sync_events ORDER BY seq")]
        self.assertEqual(replayed, db_state)
        self.assertEqual(len([f for f in self.socket.frames if f["type"].startswith("msg_")]), 4)
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    async def test_ws_partial_client_failure_evicts_broken_and_matches_replay(self):
        async with self.connect() as db:
            await db.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c1','t',1,1)")
            await db.commit()

        commit_result = await chat_routes._commit_private_reply(
            "c1",
            "u0",
            "m_live",
            'hello [NEXT_CHAT:5] <autonomy_state>{"mood":"calm"}</autonomy_state>',
            [],
            "",
            [],
        )
        event = commit_result[0]
        next_chat = commit_result[2] if len(commit_result) > 2 else None

        mgr = ws.ConnectionManager()
        received = []

        class _BrokenWS:
            headers = {"origin": "http://localhost:8080"}

            async def send_text(self, _):
                raise ConnectionResetError("dropped")

            async def close(self, **_):
                pass

        class _HealthyWS:
            headers = {"origin": "http://localhost:8080"}

            async def send_text(self, text):
                received.append(json.loads(text))

        broken, healthy = _BrokenWS(), _HealthyWS()
        mgr.active.extend([broken, healthy])
        with patch("ws._offer_wechat_mode_event"), \
             patch("sentinel_dispatch.observe_message_event"), \
             patch("proactive_companionship.is_proactive_enabled", return_value=False):
            if len(commit_result) > 2:
                await mgr.broadcast(event, next_chat=next_chat)
            else:
                await mgr.broadcast(event)

        self.assertNotIn(broken, mgr.active)
        self.assertIn(healthy, mgr.active)
        replay = (await sync_routes.sync_changes(after=0, limit=10))["events"][0]
        self.assertEqual(len(received), 1)
        self.assertNotIn("_next_chat_minutes", received[0])
        self.assertEqual(received[0]["data"], replay["data"])
        self.assertEqual(received[0]["sync_seq"], replay["sync_seq"])
        self.assertEqual(received[0]["data"]["content"], "hello")

    async def test_historical_schema_v3_and_empty_attachment_compat(self):
        async with self.connect() as db:
            version = await database.read_schema_version(db)
            await db.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('old_c','legacy',1,1)")
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) "
                "VALUES ('old_m','old_c','assistant','legacy reply',2,'')"
            )
            await db.execute(
                "INSERT INTO sync_events (event_type, entity_type, entity_id, payload, created_at) "
                "VALUES ('msg_created','message','old_m','{}',2)"
            )
            await db.commit()

        with patch.object(chat_routes, "export_conversation", AsyncMock()), \
             patch("window_toc.apply_messages_changed_in_tx", AsyncMock(return_value=False)):
            await chat_routes.update_message("old_m", chat_routes.MsgUpdate(content="legacy edited"))
            await chat_routes._commit_private_reply("old_c", "u0", "new_m", "plain text", [], "", [])

        # 第二批聊天室成员表把结构版本提升到 4；私聊同步本身没有改结构，旧格式的空附件仍兼容。
        self.assertEqual(version, 4)
        self.assertEqual(await self.rows("SELECT attachments FROM messages WHERE id='new_m'"), [("",)])
        self.assertEqual([r[0] for r in await self.rows("SELECT seq FROM sync_events ORDER BY seq")], [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
