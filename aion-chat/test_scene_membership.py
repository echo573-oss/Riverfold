"""第二批 2A：成员加入、离开、重进与撤权重放；旧数据降级后署名与共同历史不变。

合成数据、临时库；第三人只出现在替换目录的夹具里，不写入正式配置。
"""
import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import residents as r
import resident_scenes as scenes
import scene_migration
import schema_meta


class MembershipBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import config
        import database
        from routes import chatroom
        self.database = database
        self.cr = chatroom
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db_path = self.root / "chat.db"
        for module, key, value in ((config, "DATA_DIR", self.root), (config, "DB_PATH", self.db_path),
                                   (database, "DB_PATH", self.db_path)):
            self.enterContext(patch.object(module, key, value))
        assert all(Path(p).resolve().is_relative_to(self.root)
                   for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))
        self.guest = r.Resident("同名")
        self.enterContext(patch.object(r, "DIRECTORY", r.Directory(
            [self.guest, *(r.DIRECTORY.history(k) for k in r.LEGACY_IDS)])))
        await database.init_db()
        async with database.get_db() as db:
            await db.executemany("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,1,1)",
                                 [("g", "G", scenes.GROUP), ("d", "D", scenes.DIRECT)])
            await db.commit()
        self.broadcast = self.enterContext(patch.object(chatroom.manager, "broadcast", AsyncMock()))

    async def say(self, sender, text, room="g"):
        async with self.database.get_db() as db:
            await scenes.check_room(db, room, sender)
            await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)",
                             (text, room, sender, text, 100))
            await db.commit()

    async def change(self, op, member, room="g"):
        async with self.database.get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            result = await op(db, room, member)
            await db.commit()
        return result

    async def visible(self, reader, room="g"):
        async with self.database.get_db() as db:
            rows = await (await db.execute(
                "SELECT m.id FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
                f"WHERE m.room_id=? AND {scenes.history_filter(reader)} ORDER BY m.seq", (room,))).fetchall()
        return [row[0] for row in rows]


class JoinLeaveTests(MembershipBase):
    async def test_join_leave_rejoin_follow_sequence_not_time(self):
        await self.say("user", "加入前")
        before = await self.change(scenes.join, self.guest.id)
        self.assertEqual(before.speakers, (*r.LEGACY_IDS, self.guest.id))
        await self.say(self.guest.id, "新人发言")
        await self.say("user", "在场")
        await self.change(scenes.leave, self.guest.id)
        await self.say("user", "离开期间")
        await self.change(scenes.join, self.guest.id)
        await self.say("user", "回来以后")
        # 所有消息同一秒写入：只有序号能区分加入、离开与重进的边界。
        self.assertEqual(await self.visible(self.guest.id), ["新人发言", "在场", "回来以后"])
        self.assertEqual(await self.visible(r.PRIMARY), ["加入前", "新人发言", "在场", "离开期间", "回来以后"])
        async with self.database.get_db() as db:
            roster = await scenes.check_history(db, "g")
            self.assertEqual(await schema_meta.min_reader(db), scene_migration.DEVIATION_READER)
            self.assertEqual(roster.version, 3)
            self.assertEqual(await scene_migration.deviating_rooms(db), ["g"])
        self.assertEqual([s.member for s in roster.current], ["user", *r.LEGACY_IDS, self.guest.id])
        self.assertEqual(len([s for s in roster.stints if s.member == self.guest.id]), 2)

    async def test_empty_stints_collapse_and_invalid_changes_are_rejected(self):
        await self.change(scenes.join, self.guest.id)
        await self.change(scenes.leave, self.guest.id)
        async with self.database.get_db() as db:
            rows = await (await db.execute("SELECT COUNT(*) FROM chatroom_members WHERE member_id=?",
                                           (self.guest.id,))).fetchone()
        self.assertEqual(rows[0], 0)
        await self.say("user", "一句")
        await self.change(scenes.leave, r.COMPANION)
        await self.change(scenes.join, r.COMPANION)
        async with self.database.get_db() as db:
            stints = await (await db.execute("SELECT joined_seq, left_seq FROM chatroom_members "
                                             "WHERE room_id='g' AND member_id=?", (r.COMPANION,))).fetchall()
        self.assertEqual(stints, [(0, None)], "离开后没有新消息就回来，等于没离开")
        stopped = r.Resident("停用", active=False)
        with patch.object(r, "DIRECTORY", r.Directory([self.guest, stopped, *(r.DIRECTORY.history(k) for k in r.LEGACY_IDS)])):
            for op, member, room in ((scenes.join, "unknown", "g"), (scenes.join, stopped.id, "g"),
                                     (scenes.join, r.PRIMARY, "g"), (scenes.join, self.guest.id, "d"),
                                     (scenes.leave, "user", "g"), (scenes.leave, r.COMPANION, "d"),
                                     (scenes.leave, self.guest.id, "g"), (scenes.join, "user", "g")):
                with self.subTest(op=op.__name__, member=member, room=room):
                    with self.assertRaises(r.IdentityError):
                        await self.change(op, member, room)


class RevocationTests(MembershipBase):
    async def test_revoked_member_writes_are_refused_everywhere(self):
        await self.say(r.COMPANION, "离开前的话")
        await self.change(scenes.leave, r.COMPANION)
        before = await self.visible(r.PRIMARY)
        import schedule
        with self.assertRaises(r.IdentityError):
            await self.cr._save_msg("g", r.COMPANION, "重放")
        with self.assertRaises(r.IdentityError):
            await schedule.ScheduleManager()._save_to_chatroom("g", r.COMPANION, "通知", "回复", "late", "[]", [])
        con = sqlite3.connect(self.db_path)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "chatroom_member_revoked"):
            con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES ('raw','g',?,'越权',1)",
                        (r.COMPANION,))
        con.close()
        with self.assertRaises(r.IdentityError):
            await self.cr.regenerate_chatroom_message("离开前的话", self.cr.MsgRegenerate())
        reply = await self.cr.reply_once("g", self.cr.ReplyOnceTrigger(speaker=r.COMPANION))
        self.assertIn("error", reply)
        self.assertEqual(before, await self.visible(r.PRIMARY))
        # 旧数据降级：原署名仍在，离开前的共同历史对原读者照常可见。
        self.assertIn("离开前的话", before)
        listed = await self.cr.list_messages("g", limit=50, before=None, before_id=None, after=None, after_id=None)
        self.assertEqual([m["sender"] for m in listed if m["id"] == "离开前的话"], [r.COMPANION])

    async def test_membership_change_during_generation_discards_output_and_commands(self):
        cr = self.cr
        await self.say("user", "早安")
        started = asyncio.Event()

        async def stream(*args, **kwargs):
            started.set()
            async with self.database.get_db() as db:
                await db.execute("BEGIN IMMEDIATE")
                await scenes.join(db, "g", self.guest.id)
                await db.commit()
            yield "早上好。[MEMORY:不该写入]"

        for name in ("build_aion_group_context",):
            self.enterContext(patch.object(cr, name, AsyncMock(return_value=([], {}))))
        self.enterContext(patch.object(cr, "stream_ai", stream))
        self.enterContext(patch.object(cr, "resolve_model_transport_mode", return_value="buffered"))
        cleared = self.enterContext(patch.object(cr.native_working_memory, "clear"))
        queue = asyncio.Queue()
        with self.assertRaises(scenes.RosterChanged):
            await cr._reply_aion("g", [], 30, "早安", "red", queue)
        self.assertTrue(started.is_set())
        cleared.assert_any_call("room", "g")
        async with self.database.get_db() as db:
            self.assertEqual([], await (await db.execute(
                "SELECT id FROM chatroom_messages WHERE sender=?", (r.PRIMARY,))).fetchall())
            self.assertEqual((0,), await (await db.execute("SELECT COUNT(*) FROM memories")).fetchone())

    async def test_stopped_partial_is_kept_only_when_members_did_not_change(self):
        from cancelled_reply import save_cancelled_replies

        class Scope:
            surface, target, id = "chatroom", "g", "gen"
            message_ids = set()

        async with self.database.get_db() as db:
            version = (await scenes.roster(db, "g")).version
        Scope.partials = {"a1": {"id": "a1", "sender": r.PRIMARY, "content": "半截一", "roster_version": version},
                          "c1": {"id": "c1", "sender": r.COMPANION, "content": "半截二", "roster_version": version}}
        saved = await save_cancelled_replies(Scope, lambda text: text)
        self.assertEqual({m["id"] for m in saved}, {"a1", "c1"})
        await self.change(scenes.leave, r.COMPANION)
        Scope.partials = {"a2": {"id": "a2", "sender": r.PRIMARY, "content": "旧版本", "roster_version": version},
                          "c2": {"id": "c2", "sender": r.COMPANION, "content": "撤权后", "roster_version": version + 1}}
        self.assertEqual(await save_cancelled_replies(Scope, lambda text: text), [])
        async with self.database.get_db() as db:
            current = (await scenes.roster(db, "g")).version
        Scope.partials = {"a3": {"id": "a3", "sender": r.PRIMARY, "content": "成员未变", "roster_version": current}}
        self.assertEqual([m["id"] for m in await save_cancelled_replies(Scope, lambda text: text)], ["a3"])


class ArchiveGuardTests(MembershipBase):
    async def test_monthly_archive_refuses_rooms_whose_members_changed(self):
        from monthly_chat_archive import archive_chat_windows
        await self.say("user", "一句")
        await self.change(scenes.leave, r.COMPANION)
        with self.assertRaisesRegex(AssertionError, "成员偏离默认名单"):
            # 离线维护工具是同步入口，按它的用法放到独立线程里调用。
            await asyncio.to_thread(archive_chat_windows, self.db_path, self.root / "archive-backups")
        async with self.database.get_db() as db:
            self.assertEqual(await scene_migration.deviating_rooms(db), ["g"])


if __name__ == "__main__":
    unittest.main()
