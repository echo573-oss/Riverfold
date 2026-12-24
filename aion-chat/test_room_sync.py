"""聊天室消息写入与补读事件同事务（B3）：故障注入、重放与写口边界。

只用临时目录里的合成库与假客户端，不调用模型、不联网；广播走真实的 ws.manager 管线，
关键链路不替换事务或游标校验。
"""
import ast
import asyncio
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import config
import database
import room_messages
import sync_events
import ws
from cancelled_reply import save_cancelled_replies
from generation_control import Generation
from routes import chatroom as room_routes
from routes import sync as sync_routes
from sync_test_db import SyncDbSeed
from test_private_sync import FrameSink

ROOT = Path(__file__).resolve().parent
_ROOM_FRAMES = ("chatroom_msg_created", "chatroom_msg_updated", "chatroom_msg_deleted")
# 实时投递时为提醒补的展示字段，不是消息本身，补读里没有（ws._with_notification_*）。
_LIVE_ONLY = ("sender_name", "room_type")


class _RoomSyncCase(unittest.IsolatedAsyncioTestCase):
    _db_seed: SyncDbSeed | None = None

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_root = Path(tmp.name).resolve()
        self.db_path = self.tmp_root / "synthetic.db"
        self.socket = FrameSink()
        for item in (
            patch.object(config, "DATA_DIR", self.tmp_root),
            patch.object(config, "DB_PATH", self.db_path),
            patch.object(database, "DB_PATH", self.db_path),
            patch("proactive_companionship.DB_PATH", self.db_path),
            patch.object(ws.manager, "active", [self.socket]),
            patch("ws._offer_wechat_mode_event"),
            patch("sentinel_dispatch.observe_message_event"),
            patch.object(room_routes, "_with_link_previews", AsyncMock(side_effect=lambda _c, atts: list(atts or []))),
            patch.object(room_routes, "fill_shared_preview", AsyncMock(side_effect=lambda _c, atts: atts)),
            patch.object(room_routes, "connor_1v1_on_message"),
            patch("window_toc.schedule_check"),
            patch("window_toc.apply_messages_changed_in_tx", AsyncMock(return_value=False)),
        ):
            item.start()
            self.addCleanup(item.stop)
        for path in (config.DATA_DIR, config.DB_PATH, database.DB_PATH):
            self.assertTrue(Path(path).resolve().is_relative_to(self.tmp_root), path)
        if self._db_seed is None:
            await database.init_db()
        else:
            await self._db_seed.prepare(self.db_path)
        # 与启动流程一致：删除消息时会一并清理盯梢任务表。
        import post_sentinel
        await post_sentinel.ensure_schema()
        async with self.connect() as db:
            await db.executemany(
                "INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,1,1)",
                [("d", "D", "connor_1v1"), ("g", "G", "group")])
            await db.commit()

    def connect(self):
        return database.connect_db(self.db_path)

    async def rows(self, sql, params=()):
        async with self.connect() as db:
            return await (await db.execute(sql, params)).fetchall()

    async def fail_sync(self, condition):
        async with self.connect() as db:
            await db.execute(f"CREATE TRIGGER fail_sync BEFORE INSERT ON sync_events WHEN {condition} "
                             "BEGIN SELECT RAISE(ABORT,'sync failed'); END")
            await db.commit()

    async def replay(self, after=0):
        return (await sync_routes.sync_changes(after=after, limit=100))["events"]

    def room_frames(self):
        return [f for f in self.socket.frames if f.get("type") in _ROOM_FRAMES]

    def assert_live_equals_replay(self, frames, events):
        self.assertEqual(len(frames), len(events))
        for frame, event in zip(frames, events, strict=True):
            self.assertEqual((frame["type"], frame["sync_seq"]), (event["type"], event["sync_seq"]))
            live = {k: v for k, v in frame["data"].items() if k not in _LIVE_ONLY}
            self.assertEqual(live, event["data"])

    async def send_until_broadcast(self, room_id="d", content="example"):
        """在用户消息首个实时投递点模拟掉线：已提交、已广播，不进入模型流程。"""
        with patch("expressive_voice.start_message", side_effect=ConnectionError("offline")):
            with self.assertRaises(ConnectionError):
                await room_routes.send_message(room_id, room_routes.MsgSend(content=content))


class RoomWriteTransactionTests(_RoomSyncCase):
    _db_seed = SyncDbSeed()

    async def test_user_message_rollback_includes_dedupe_and_room_time(self):
        await self.fail_sync("NEW.event_type='chatroom_msg_created'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "sync failed"):
            await room_routes.send_message("d", room_routes.MsgSend(content="example"))
        self.assertEqual(self.socket.frames, [])
        for table in ("chatroom_messages", "sync_events", "message_ingress_dedupe"):
            self.assertEqual(await self.rows(f"SELECT * FROM {table}"), [], table)
        self.assertEqual(await self.rows("SELECT updated_at FROM chatroom_rooms WHERE id='d'"), [(1,)])

    async def test_post_commit_disconnect_replay_and_duplicate(self):
        await self.send_until_broadcast()
        frame, = self.room_frames()
        self.assertEqual(frame["sync_seq"], 1)
        self.assert_live_equals_replay([frame], await self.replay())
        response = await room_routes.send_message("d", room_routes.MsgSend(content="example"))
        self.assertEqual(response.media_type, "text/event-stream")
        confirm = self.room_frames()[-1]
        self.assertTrue(confirm["data"]["duplicate"])
        self.assertIsNone(confirm["sync_seq"])
        self.assertEqual(confirm["data"]["id"], frame["data"]["id"])
        self.assertEqual(await self.replay(after=1), [])
        self.assertEqual(await self.rows("SELECT id FROM chatroom_messages"), [(frame["data"]["id"],)])

    async def test_two_clients_retry_one_turn(self):
        self.enterContext(patch("expressive_voice.start_message", side_effect=ConnectionError("offline")))
        results = await asyncio.gather(*[
            room_routes.send_message("d", room_routes.MsgSend(content="same")) for _ in range(2)
        ], return_exceptions=True)
        self.assertTrue(all(isinstance(exc, ConnectionError) for exc in results), results)
        self.assertEqual(await self.rows("SELECT count(*) FROM chatroom_messages"), [(1,)])
        self.assertEqual(await self.rows("SELECT count(*) FROM sync_events"), [(1,)])
        self.assertCountEqual([f["sync_seq"] for f in self.room_frames()], [1, None])

    async def test_reply_failure_reaches_the_client_even_when_the_notice_cannot_be_saved(self):
        await self.fail_sync("NEW.event_type='chatroom_msg_created' AND json_extract(NEW.payload,'$.sender')='connor'")
        queue = asyncio.Queue()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "sync failed"):
            await room_routes._save_msg("d", "connor", "回复", auto_tts=False)
        self.assertIsNone(await room_routes._save_chatroom_reply_failure("d", "connor", queue, "timeout",
                                                                         partial_text="已经收到的正文"))
        failed = queue.get_nowait()
        self.assertEqual((failed["type"], failed["sender"], failed["message"]), ("connor_failed", "connor", None))
        self.assertIn("已经收到的正文", failed["content"])
        self.assertEqual(await self.rows("SELECT * FROM chatroom_messages"), [])
        self.assertEqual(self.socket.frames, [])
        # 整轮失败的系统提示能写进去时照常落库、带游标广播。
        notice = await room_routes._save_chatroom_generation_failure("d", queue, RuntimeError("线路断开"))
        event = queue.get_nowait()
        self.assertEqual((event["type"], event["message"]), ("error", notice))
        self.assert_live_equals_replay(self.room_frames(), await self.replay())

    async def test_failure_notice_keeps_identity_errors_and_reports_storage_errors(self):
        queue = asyncio.Queue()
        with self.assertRaises(room_routes.residents.IdentityError):
            await room_routes._save_chatroom_reply_failure("missing", "connor", queue, "timeout")
        with self.assertRaises(room_routes.residents.IdentityError):
            await room_routes._save_chatroom_generation_failure("missing", queue, RuntimeError("x"))
        self.assertTrue(queue.empty())
        await self.fail_sync("NEW.event_type='chatroom_msg_created'")
        self.assertEqual(await room_routes._save_chatroom_generation_failure("d", queue, RuntimeError("x")), {})
        self.assertEqual(queue.get_nowait(), {"type": "error", "content": "本次回复失败：x", "message": None})

    async def test_edit_star_feedback_delete_replay_in_order(self):
        saved = await room_routes._save_msg("d", "connor", "reply", auto_tts=False)
        await room_routes.update_message(saved["id"], room_routes.MsgUpdate(content="edited"))
        await room_routes.toggle_star_message(saved["id"])
        await room_routes.update_message_feedback(
            saved["id"], room_routes.MessageFeedbackUpdate(rating="like", reason="example"))
        with patch("post_sentinel.prune_sources", AsyncMock()):
            await room_routes.delete_message(saved["id"])
        replay = await self.replay()
        self.assertEqual([e["type"] for e in replay], ["chatroom_msg_created"] + ["chatroom_msg_updated"] * 3
                         + ["chatroom_msg_deleted"])
        self.assertEqual([e["sync_seq"] for e in replay], list(range(1, 6)))
        self.assert_live_equals_replay(self.room_frames(), replay)
        self.assertEqual(replay[2]["data"]["starred"], 1)
        self.assertEqual(replay[3]["data"]["ai_feedback_rating"], "like")
        self.assertEqual(replay[3]["data"]["content"], "edited")
        self.assertNotIn("room_type", replay[3]["data"])
        self.assertEqual(await self.rows("SELECT * FROM chatroom_messages"), [])

    async def _seed_turn(self):
        """主人一句、乙一句、系统一句，按时间先后；返回三条消息的 ID。"""
        messages = [dict(id="u", room_id="d", sender="user", content="原话", created_at=10.0, attachments=[]),
                    dict(id="c", room_id="d", sender="connor", content="回复", created_at=11.0, attachments=[]),
                    dict(id="s", room_id="d", sender="system", content="提示", created_at=12.0, attachments=[])]
        async with self.connect() as db:
            for message in messages:
                await room_messages.insert_room_message(db, message)
            await db.commit()
        return [m["id"] for m in messages]

    async def test_edit_resend_batch_rolls_back_whole_and_broadcasts_in_order(self):
        await self._seed_turn()
        await self.fail_sync("NEW.event_type='chatroom_msg_deleted'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "sync failed"):
            await room_routes.edit_resend_chatroom_message("u", room_routes.MsgEditResend(content="改过"))
        self.assertEqual(await self.rows("SELECT id, content FROM chatroom_messages ORDER BY created_at"),
                         [("u", "原话"), ("c", "回复"), ("s", "提示")])
        self.assertEqual(await self.rows("SELECT count(*) FROM sync_events"), [(3,)])
        self.assertEqual(self.socket.frames, [])
        async with self.connect() as db:
            await db.execute("DROP TRIGGER fail_sync")
            await db.commit()
        with patch.object(room_routes, "_load_room_and_messages", AsyncMock(return_value=(None, []))):
            await room_routes.edit_resend_chatroom_message("u", room_routes.MsgEditResend(content="改过"))
        replay = await self.replay(after=3)
        self.assertEqual([(e["type"], e["data"]["id"]) for e in replay],
                         [("chatroom_msg_updated", "u"), ("chatroom_msg_deleted", "c"), ("chatroom_msg_deleted", "s")])
        self.assertEqual([e["sync_seq"] for e in replay], [4, 5, 6])
        self.assert_live_equals_replay(self.room_frames(), replay)
        self.assertEqual(await self.rows("SELECT id, content FROM chatroom_messages"), [("u", "改过")])

    async def test_regenerate_batch_rolls_back_whole_and_broadcasts_in_order(self):
        await self._seed_turn()
        await self.fail_sync("NEW.event_type='chatroom_msg_deleted' AND NEW.entity_id='s'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "sync failed"):
            await room_routes.regenerate_chatroom_message("c", room_routes.MsgRegenerate())
        self.assertEqual(await self.rows("SELECT count(*) FROM chatroom_messages"), [(3,)])
        self.assertEqual(self.socket.frames, [])
        async with self.connect() as db:
            await db.execute("DROP TRIGGER fail_sync")
            await db.commit()
        with patch.object(room_routes, "_load_room_and_messages", AsyncMock(return_value=(None, []))):
            await room_routes.regenerate_chatroom_message("c", room_routes.MsgRegenerate())
        replay = await self.replay(after=3)
        self.assertEqual([(e["type"], e["data"]["id"]) for e in replay],
                         [("chatroom_msg_deleted", "c"), ("chatroom_msg_deleted", "s")])
        self.assert_live_equals_replay(self.room_frames(), replay)

    async def test_stopped_partial_replays_once_but_only_stops_live(self):
        scope = Generation("chatroom", "d", "partial")
        scope.partials = {"r": {"id": "r", "sender": "connor", "content": "收到啦。[TOY:unfinished",
                                "roster_version": None}}
        for _ in range(2):
            await save_cancelled_replies(scope, room_routes._visible_chatroom_text)
        self.assertEqual([f["type"] for f in self.socket.frames], ["generation_stopped"] * 2)
        replay, = await self.replay()
        self.assertEqual(replay["type"], "chatroom_msg_created")
        self.assertTrue(replay["data"]["interrupted"])
        self.assertEqual(replay["data"]["content"], "收到啦。")
        self.assertEqual(replay["data"], self.socket.frames[0]["data"]["messages"][0])

    async def test_ignore_trigger_cannot_reuse_a_stale_cursor(self):
        async with self.connect() as db:
            await db.execute("CREATE TRIGGER ignore_event BEFORE INSERT ON sync_events BEGIN SELECT RAISE(IGNORE); END")
            await db.commit()
        with self.assertRaisesRegex(RuntimeError, "游标"):
            await room_routes._save_msg("d", "system", "提示", auto_tts=False)
        self.assertEqual(self.socket.frames, [])
        self.assertEqual(await self.rows("SELECT * FROM chatroom_messages"), [])

    async def test_ignored_insert_cannot_create_a_phantom_replay(self):
        async with self.connect() as db:
            await db.execute("CREATE TRIGGER ignore_message BEFORE INSERT ON chatroom_messages "
                             "BEGIN SELECT RAISE(IGNORE); END")
            await db.commit()
        with self.assertRaisesRegex(RuntimeError, "未写入"):
            await room_routes._save_msg("d", "system", "提示", auto_tts=False)
        self.assertEqual(self.socket.frames, [])
        self.assertEqual(await self.rows("SELECT * FROM sync_events"), [])

    async def test_room_reply_is_prepared_before_commit_and_not_rewritten_after(self):
        hook = AsyncMock(side_effect=lambda event, next_chat=None: (event, False))
        with (patch("expressive_voice.enabled", return_value=True), patch("expressive_voice.ready", return_value=False),
              patch("proactive_companionship.process_visible_message_event", hook)):
            saved = await room_routes._save_msg("d", "connor", "晚安。[NEXT_CHAT:7][语音]睡吧。[/语音]", auto_tts=False)
        frame, = self.room_frames()
        replay, = await self.replay()
        (content, attachments), = await self.rows("SELECT content, attachments FROM chatroom_messages")
        self.assertEqual({content, saved["content"], replay["data"]["content"], frame["data"]["content"]}, {"晚安。"})
        clips = [a for a in json.loads(attachments) if a.get("type") == "expressive_voice"]
        self.assertEqual(len(clips), 1)
        self.assertEqual(replay["data"]["attachments"], json.loads(attachments))
        self.assertEqual(frame["data"]["attachments"], json.loads(attachments))
        self.assertEqual(hook.await_args.kwargs["next_chat"], 7)

    async def test_broadcast_refuses_room_write_without_cursor(self):
        event = {"type": "chatroom_msg_created", "data": {"id": "bare", "room_id": "d", "sender": "system"}}
        with patch("sync_events.persist_sync_event", wraps=sync_events.persist_sync_event) as persist:
            with self.assertRaisesRegex(ValueError, "事务"):
                await ws.ConnectionManager().broadcast(event)
            with self.assertRaisesRegex(ValueError, "事务"):
                await sync_events.broadcast_synced(ws.ConnectionManager(), event)
            persist.assert_not_called()
        # 存量写口的唯一出口：显式另开事务登记，再带游标投递。
        sink = MagicMock(broadcast=AsyncMock())
        payload = await sync_events.broadcast_after_commit(sink, event)
        self.assertEqual(payload["sync_seq"], 1)
        sink.broadcast.assert_awaited_once_with(payload)

    async def test_lounge_status_create_and_settle_carry_cursors(self):
        import lounge_visit_status as status
        async with self.connect() as db:
            handle, created = await status.create_chatroom_status(db, "g", "乙", "朋友", "after")
            updated = await status.settle_status(db, handle, False)
        replay = await self.replay()
        self.assertEqual([(e["type"], e["sync_seq"]) for e in replay],
                         [(created["type"], created["sync_seq"]), (updated["type"], updated["sync_seq"])])
        self.assertEqual([e["data"] for e in replay], [created["data"], updated["data"]])


# ───────────────────────── 写口边界 ─────────────────────────

_ROOM_SQL = re.compile(
    r"(?i)\b(?:(?:insert(?:\s+or\s+\w+)?|replace)\s+into|update|delete\s+from)\s+(?:\w+\.)?chatroom_messages\b")
_DYNAMIC_WRITE = re.compile(r"(?i)\b(?:(?:insert(?:\s+or\s+\w+)?|replace)\s+into|update|delete\s+from)\s+$")

# 审定基线：直接写 chatroom_messages 的非测试文件，只减不增。新写口一律走 room_messages。
_AUDITED_ROOM_WRITERS = {
    "room_messages.py": "唯一的事务写口",
    # 专用 SQL（冲突更新、稳定 ID、跨表批次），已在同一事务里登记补读事件。
    "billiards/reports.py": "同事务登记", "compositions.py": "同事务登记", "game_invites.py": "同事务登记",
    "taobao_notifications.py": "同事务登记", "kitchen_notices.py": "同事务登记",
    "homecoming/return_importer.py": "同事务登记", "svakom_ai.py": "同事务登记",
    "date_theater.py": "调用方路由同事务登记", "cancelled_reply.py": "半截只补读，在线只发 generation_stopped",
    # 欠账：写入没有补读事件，或在提交后另开事务登记（见 reviews/2026-12-22-chat-b3-room-sync.md）。
    "rps.py": "邀请附件追加不发更新事件", "wish_pool.py": "愿望卡状态不发更新事件",
    "chatroom_image_retry.py": "启动时恢复中断的重试按钮",
    "proactive_companionship.py": "存量写口广播时清理 [NEXT_CHAT]",
    "expressive_voice.py": "存量写口广播时投影语音卡片；合成领取是内部状态",
    "repair_routes.py": "维修库附加主库写入，提交后另开事务登记",
    # 内部列或离线工具，不当作消息事件。
    "resident_scenes.py": "改发时在调用方事务里重排序号", "scene_migration.py": "迁移",
    "monthly_chat_archive.py": "离线改归属", "eval_memory_ruler.py": "评测临时库",
}


def _direct_room_writers() -> set[str]:
    found = set()
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if "_ondemand_tts_backup" in path.parts or path.name.startswith("test_") or "/tests/" in f"/{rel}":
            continue
        tree = ast.parse(path.read_text("utf-8"))
        if any(isinstance(n, ast.Constant) and isinstance(n.value, str) and _ROOM_SQL.search(n.value)
               for n in ast.walk(tree)):
            found.add(rel)
            continue
        # 同一函数里出现 chatroom_messages 表名并拼装动态写 SQL（INSERT INTO {table} 一类）时也算；
        # 与私聊基线相同，跳过明确的全文索引表变量 {fts_table}。
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names = {n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            if "chatroom_messages" in names and any(_dynamic_write(n) for n in ast.walk(fn)):
                found.add(rel)
                break
    return found


def _dynamic_write(node) -> bool:
    if not isinstance(node, ast.JoinedStr):
        return False
    for part, nxt in zip(node.values, node.values[1:]):
        if isinstance(part, ast.Constant) and isinstance(part.value, str) and _DYNAMIC_WRITE.search(part.value):
            if not (isinstance(nxt, ast.FormattedValue) and isinstance(nxt.value, ast.Name)
                    and nxt.value.id == "fts_table"):
                return True
    return False


class RoomWriteBoundaryTests(unittest.TestCase):
    def test_route_has_no_direct_room_writes_and_store_has_no_commit_or_delivery(self):
        route = ast.parse((ROOT / "routes/chatroom.py").read_text("utf-8"))
        for node in ast.walk(route):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotRegex(node.value, _ROOM_SQL)
        store = ast.parse((ROOT / "room_messages.py").read_text("utf-8"))
        for node in ast.walk(store):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                self.assertNotIn(node.func.attr, {"commit", "broadcast", "rollback"})
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
                self.assertTrue(set(modules) <= {"json", "sync_log"}, modules)

    def test_direct_room_writers_only_shrink(self):
        current = _direct_room_writers()
        self.assertEqual(sorted(current - set(_AUDITED_ROOM_WRITERS)), [],
                         "新增了绕过 room_messages 直接写聊天室消息的文件")
        # 基线里已不再直写的文件要及时删掉，防止名单变成空头额度。
        self.assertEqual(sorted(set(_AUDITED_ROOM_WRITERS) - current), [])

    def test_after_commit_registration_is_explicit_debt(self):
        users = set()
        for path in ROOT.rglob("*.py"):
            if "_ondemand_tts_backup" in path.parts or path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                if (isinstance(node, ast.Call)
                        and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) == "broadcast_after_commit"):
                    users.add(path.relative_to(ROOT).as_posix())
        self.assertEqual(sorted(users), ["repair_routes.py"])


if __name__ == "__main__":
    unittest.main()
