"""首批只验证现役入口拒绝越界，不向业务库注册新人。"""
import asyncio
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID

import residents as r
import resident_scenes as scenes


class DirectoryTests(unittest.TestCase):
    def test_uuid_rename_twins_and_retirement(self):
        a, b = r.Resident("同名"), r.Resident("同名")
        self.assertEqual(UUID(a.id).version, 4)
        self.assertNotEqual(a.id, b.id)
        before = r.Directory([a, b])
        after = r.Directory([replace(a, name="新名"), replace(b, active=False)])
        self.assertEqual(before.require(a.id), after.require(a.id))
        self.assertEqual(after.history(b.id), replace(b, active=False))
        self.assertEqual(after.history(a.id).name, "新名")
        with self.assertRaises(r.IdentityError):
            after.require(b.id)
        with self.assertRaises(r.IdentityError):
            r.Directory([a, replace(a, name="改名")])
        for key in ("user", "system", "main", "second", "main_ai", "assistant", "chatroom",
                    "group", " ", "", "同名", "0" * 32, a.id.upper()):
            with self.subTest(key=key), self.assertRaises(r.IdentityError):
                r.Resident("同名", key)
            with self.assertRaises(r.IdentityError):
                before.require(key)

    def test_display_name_never_selects_a_storage_slot(self):
        import chatroom
        import memory
        names = ("读者", "同名", "同名")
        self.assertEqual(chatroom.resolve_group_mentioned_speakers("@同名", names), [])
        self.assertEqual(memory._resolve_local_first_responder(
            "同名先说", dict(zip(("user", *r.LEGACY_IDS), names))), "random")
        for label in ("同名", "不认识", "", "读者"):
            with self.assertRaises(r.IdentityError):
                scenes.transfer_recipient(label, names, scenes.GROUP)
        changed = ("读者", "同名", "新名")
        self.assertEqual(scenes.transfer_recipient("新名", changed, scenes.GROUP), r.COMPANION)
        self.assertEqual(chatroom.resolve_group_mentioned_speakers("@新名", changed), [r.COMPANION])
        self.assertEqual(scenes.transfer_recipient("读者", names, scenes.GROUP, sender=r.COMPANION), "user")
        self.assertEqual(scenes.transfer_recipient("", names, scenes.GROUP, sender=r.PRIMARY), "user")
        for label in ("同名", "陌生人", " "):
            with self.assertRaises(r.IdentityError):
                scenes.transfer_recipient(label, names, scenes.GROUP, sender=r.PRIMARY)
        self.assertEqual(r.private_author("assistant"), r.PRIMARY)
        self.assertEqual(scenes.members(scenes.DIRECT), ("user", r.COMPANION))
        for key in ("assistant", "main", "second", "main_ai", "chatroom", "user", "system", None):
            with self.assertRaises(r.IdentityError):
                r.require_actor(key)

    def test_registered_is_not_authorized(self):
        from routes import settings
        from fastapi import HTTPException
        import album
        import agent_delegation
        import proactive_companionship
        import wish_pool
        import schedule
        guest = r.Resident("同名")
        stopped = r.Resident("同名", active=False)
        with tempfile.TemporaryDirectory() as folder, patch.object(
            r, "DIRECTORY", r.Directory([guest, stopped, *(r.DIRECTORY.history(k) for k in r.LEGACY_IDS)])
        ):
            self.assertEqual(r.DIRECTORY.require(guest.id), guest.id)
            store = album.AlbumStore(Path(folder) / "album")
            queue = agent_delegation.AgentDelegationManager(base_dir=Path(folder) / "queue")
            queue.record_heartbeat(agent_delegation.DEFAULT_EXECUTOR_ID)
            for key in ("unknown", "userX", "", guest.id, stopped.id):
                for operation in (r.require_actor, r.coverage_key, r.other, wish_pool.normalize_author,
                                  proactive_companionship.is_proactive_enabled, schedule.get_schedule_origin_name,
                                  lambda k: store.save_photo(b"x", source="generated", actor=k),
                                  lambda k: scenes.require_member(scenes.GROUP, k)):
                    with self.subTest(key=key, op=operation), self.assertRaises(r.IdentityError):
                        operation(key)
                with self.assertRaises(HTTPException):
                    settings._resolve_ondemand_tts_voice(key, "explicit")
                task, _ = queue.create_task(actor=key, title="test", intent="test")
                self.assertIsNone(task)
            self.assertEqual(queue.list_tasks(), [])
            self.assertEqual(store.list_photos()["total"], 0)


class RoomBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import config
        import database
        from routes import chatroom
        self.db = database
        self.cr = chatroom
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for module, key, path in ((config, "DATA_DIR", self.root), (config, "DB_PATH", self.root / "chat.db"),
                                  (database, "DB_PATH", self.root / "chat.db")):
            self.enterContext(patch.object(module, key, path))
        assert all(Path(p).resolve().is_relative_to(self.root)
                   for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))
        await database.init_db()
        async with database.get_db() as db:
            await db.executemany("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,1,1)",
                                 [("d","D",scenes.DIRECT), ("g","G",scenes.GROUP), ("x","X","unknown")])
            await db.executemany("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                                 [("m","d","user","旧信",2), ("n","d","user","新信",3),
                                  ("u","x","user","保留",1), ("v","x",r.PRIMARY,"保留",2)])
            await db.commit()
        self.broadcast = self.enterContext(patch.object(chatroom.manager, "broadcast", AsyncMock()))

    async def snapshot(self):
        async with self.db.get_db() as db:
            return [await (await db.execute("SELECT * FROM " + table)).fetchall() for table in
                    ("chatroom_messages", "chatroom_rooms", "messages", "memories", "chatroom_memories",
                     "sync_events", "bookkeeping", "schedules")]

    async def test_reject_before_preview_tags_wake_model_delivery_and_delete(self):
        import autonomy
        import chatroom
        import lounge_actor_context
        import agent_delegation
        import schedule
        from routes import moments
        cr = self.cr
        before = await self.snapshot()
        preview = self.enterContext(patch.object(cr, "_with_link_previews", AsyncMock()))
        stream = self.enterContext(patch.object(autonomy, "stream_ai"))
        queue = asyncio.Queue()
        guest = r.Resident("同名")
        self.enterContext(patch.object(r, "DIRECTORY", r.Directory(
            [guest, *(r.DIRECTORY.history(k) for k in r.LEGACY_IDS)])))
        for key in ("unknown", guest.id):
            for fn, args in (
                (cr._process_chatroom_commands, ("[MEMORY:test]", "g", key, "reply", queue)),
                (cr._save_msg, ("g", key, "test")), (cr._send_private_whisper, (key, "test")),
                (cr._chatroom_memory_search, ("g", key, "test", {"requests": ["test"]})),
                (cr._dispatch_group_reply, ("g", {"type": "group"}, [], "x", "a", "b", queue, 3)),
                (autonomy._actor_context, (key,)), (autonomy._call_actor, (key, [])),
                (autonomy._memory_rows, (key,)), (autonomy._execute_wish_transfer, (key, 1.0)),
                (autonomy._save_private_message, (key, "test")),
                (autonomy._save_autonomy_chatroom_message, ("g", key, "[PAT:x]")),
                (moments._get_recent_memories, (key, 1)),
                (lounge_actor_context.build_lounge_actor_context, (key, "test", [])),
                (chatroom.recall_chatroom_memories, ("test", "g", key)),
                (chatroom.save_chatroom_memory, ("g", key, "test")),
                (schedule.process_schedule_commands, ("test", None, key)),
                (agent_delegation.agent_delegation_mgr._deliver_actor_message, ({"actor": key}, "test")),
            ):
                kwargs = {"rps_actor": key} if fn == cr._dispatch_group_reply else {}
                with self.subTest(fn=fn, key=key), self.assertRaises(r.IdentityError):
                    await fn(*args, **kwargs)
        for room in ("d", "missing", "x"):
            with self.assertRaises(r.IdentityError):
                await cr._save_msg(room, r.PRIMARY, "test")
            with self.assertRaises(r.IdentityError):
                await cr._process_chatroom_commands("[MEMORY:test]", room, r.PRIMARY, "reply", queue)
        with patch.object(cr, "build_aion_group_context", AsyncMock()) as builder:
            with self.assertRaises(r.IdentityError):
                await cr._reply_aion("d", [], 3, "test", "red", queue)
            builder.assert_not_called()
        with self.assertRaises(r.IdentityError):
            await cr.edit_resend_chatroom_message("u", cr.MsgEditResend(content="x"))
        with self.assertRaises(r.IdentityError):
            await cr.regenerate_chatroom_message("v", cr.MsgRegenerate())
        with self.assertRaises(r.IdentityError):
            await cr.send_message("g", cr.MsgSend(content="x", sender=r.PRIMARY))
        with self.assertRaises(r.IdentityError):
            await cr.trigger_ai_chat("d", cr.AiChatTrigger())
        with patch.object(cr, "get_chatroom_names", return_value=("读者", "同名", "同名")):
            with self.assertRaises(r.IdentityError):
                await cr.send_message("g", cr.MsgSend(content="[转账给同名：3元]"))
            with self.assertRaises(r.IdentityError):
                await cr._process_chatroom_commands("[MEMORY:记录][转账：3元][转账给同名：5元]", "g",
                                                     r.PRIMARY, "reply", queue)
        self.assertEqual(before, await self.snapshot())
        self.assertTrue(queue.empty())
        stream.assert_not_called()
        preview.assert_not_called()
        self.broadcast.assert_not_called()

    async def test_only_the_speakers_wallet_pays_the_user(self):
        with patch.object(self.cr, "get_chatroom_names", return_value=("读者", "同名", "同名")):
            await self.cr._process_chatroom_commands("[转账给读者：3元]", "g", r.COMPANION, "pay", asyncio.Queue())
        async with self.db.get_db() as db:
            self.assertEqual([("connor_wallet_ai", -3)], await (await db.execute(
                "SELECT record_type, amount FROM bookkeeping")).fetchall())

    async def test_voice_and_svg_recheck_the_persisted_speaker(self):
        from fastapi import HTTPException
        from routes import settings, web_cards
        async with self.db.get_db() as db:
            await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at,attachments) "
                             "VALUES('card','g','aion','正文<meta>隐藏</meta>',5,?)",
                             ('[{"type":"web_card","id":"svg","revision":1}]',))
            await db.commit()
        request = settings.TTSEnsureRequest(msg_id="card", text="替换", sender=r.COMPANION, voice="edge:test")
        synth = self.enterContext(patch("tts.synthesize_message_tts", AsyncMock()))
        with patch.object(settings, "_ondemand_tts_cache_exists", return_value=True):
            with self.assertRaises(HTTPException):
                await settings.tts_ensure(request)
        synth.assert_not_called()
        request.sender = r.PRIMARY
        with patch.object(settings, "_ondemand_tts_cache_exists", side_effect=[False, True]):
            self.assertTrue((await settings.tts_ensure(request))["ok"])
        self.assertEqual(synth.await_args.args[:2], ("card", "正文"))
        synth.reset_mock()

        async def change_audience(*args, **kwargs):
            async with self.db.get_db() as db:
                await db.execute("UPDATE chatroom_rooms SET type='connor_1v1' WHERE id='g'")
                await db.commit()
            return "<svg/>"

        with (patch("capabilities.is_capability_enabled", return_value=True),
              patch.object(web_cards, "load_card_svg_source", return_value="<svg/>"),
              patch("ai_providers.simple_ai_call", side_effect=change_audience) as model,
              patch.object(web_cards, "save_interactive_svg_card") as save):
            before = await self.snapshot()
            for _ in range(2):
                with self.assertRaises(r.IdentityError):
                    await web_cards.change_card("chatroom", "card", "svg", web_cards.CardChange(revision=1, instruction="变色"))
            model.assert_awaited_once()
            save.assert_not_called()
        with self.assertRaises(r.IdentityError):
            await settings.tts_ensure(request)
        synth.assert_not_called()
        self.broadcast.assert_not_called()
        self.assertEqual(before[0], (await self.snapshot())[0])

    async def test_mixed_room_cannot_be_overwritten_or_trigger_a_transfer(self):
        cr = self.cr
        async with self.db.get_db() as db:
            await db.executemany("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,'d',?,'旧信',?)",
                                 [("ok", r.COMPANION, 4), ("foreign", r.PRIMARY, 5)])
            await db.commit()
        before = await self.snapshot()
        with patch.object(cr, "_with_link_previews", AsyncMock()) as preview:
            with self.assertRaises(r.IdentityError):
                await cr.send_message("d", cr.MsgSend(content="[转账：3元]"))
            with self.assertRaises(r.IdentityError):
                await cr.edit_resend_chatroom_message("m", cr.MsgEditResend(content="替换"))
            with self.assertRaises(r.IdentityError):
                await cr.regenerate_chatroom_message("ok", cr.MsgRegenerate())
            preview.assert_not_called()
        self.broadcast.assert_not_called()
        self.assertEqual(before, await self.snapshot())

    async def test_source_readers_agree_and_invalid_selection_is_atomic(self):
        from routes import memories, memory_library
        from fastapi import HTTPException
        from private_messages import insert_private_message
        from active_memory_search import open_memory_source
        async with self.db.get_db() as db:
            await db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES('p','P',1,1)")
            await db.executemany("INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,'p',?,'正文',2)",
                                 [("ok","assistant"), ("wrong","foreign"), (None,"user")])
            await db.executemany("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,'g',?,'原文',3)",
                                 [("shared",r.COMPANION), ("visitor","foreign")])
            await db.execute("INSERT INTO memories(id,content,created_at,source_start_ts,source_end_ts) VALUES('a','原文',5,1,4)")
            await db.execute("INSERT INTO chatroom_memories(id,room_id,scope,content,created_at) VALUES('b','d','connor','内容',5)")
            await db.commit()
        before = await self.snapshot()
        async with self.db.get_db() as db:
            with self.assertRaisesRegex(ValueError, "无效的私聊消息角色"):
                await insert_private_message(db, dict(id="bad", conv_id="p", role="foreign", content="x", created_at=9))
            await db.commit()
        valid = ["private:ok", "chatroom:shared"]
        self.assertEqual([row["id"] for row in (await memories.get_memory_source("a"))["messages"]], valid)
        for bad in ("chatroom:m", "chatroom:visitor", "chatroom:u", "private:wrong", "private:gone", "bad"):
            with self.subTest(bad=bad):
                self.assertEqual(await open_memory_source(r.PRIMARY, bad), [])
                with self.assertRaises(r.IdentityError):
                    await memories.save_memory_source_selection("a", memories.MemorySourceSelection(source_message_ids=valid+[bad]))
                with self.assertRaises(HTTPException):
                    await memory_library.save_sources("main", "a", memory_library.SourceSelection(source_message_ids=valid+[bad]))
        self.assertEqual(before, await self.snapshot())
        self.broadcast.assert_not_called()
        result = await memories.save_memory_source_selection("a", memories.MemorySourceSelection(source_message_ids=valid))
        self.assertEqual((result["selected_count"], result["source_start_ts"], result["source_end_ts"]), (2, 2, 3))
        self.assertEqual([row["id"] for row in (await memories.get_memory_source("a"))["messages"]], valid)
        await self.cr.save_memory_source_selection("b", self.cr.MemorySourceSelection(source_message_ids=["chatroom:m"]))
        self.assertEqual([row["id"] for row in (await self.cr.get_memory_source("b"))["messages"]], ["chatroom:m"])

    async def test_legacy_memory_management_and_source_permissions(self):
        cr = self.cr
        async with self.db.get_db() as db:
            await db.executemany("INSERT INTO chatroom_memories(id,room_id,scope,content,created_at) VALUES(?,'d',?,?,5)",
                                 [("s","foreign","private"), ("l",r.COMPANION,"allowed")])
            await db.commit()
        self.assertEqual([row["id"] for row in await cr.list_room_memories("d")], ["l"])
        for op in (cr.get_memory_source, cr.get_memory_source_legacy, cr.toggle_memory_unresolved, cr.delete_memory):
            self.assertFalse((await op("s"))["ok"])
        self.assertFalse((await cr.update_memory("s", cr.MemoryUpdate(content="bad")))["ok"])
        with self.assertRaises(r.IdentityError):
            await cr.create_memory("g", cr.MemoryCreate(content="ambiguous"))
        with self.assertRaises(r.IdentityError):
            await cr.save_memory_source_selection("l", cr.MemorySourceSelection(source_message_ids=["chatroom:u"]))
        self.assertTrue((await cr.toggle_memory_unresolved("l"))["unresolved"])
        async with self.db.get_db() as db:
            self.assertEqual(("private", 0), await (await db.execute(
                "SELECT content,unresolved FROM chatroom_memories WHERE id='s'")).fetchone())

    async def test_source_before_reply_and_concurrent_user_turn(self):
        import memory_coverage as cov
        cr = self.cr
        with patch("chatroom.get_embedding", AsyncMock(return_value=None)), patch.object(cr, "_chatroom_sys_msg", AsyncMock()):
            await cr._process_chatroom_commands("[MEMORY:纸船]", "d", r.COMPANION, "reply", asyncio.Queue(), trigger_id="m")
        async with self.db.get_db() as db:
            refs = ["chatroom:m", "chatroom:reply"]
            self.assertEqual(set(refs), await cov.covered_message_ids(db, cov.OWNER_SECOND, refs + ["chatroom:n"]))
            self.assertEqual(0, await cov.mark_covered(db, cov.OWNER_SECOND, refs))
            for invalid in ("foreign", "resident:unregistered", "resident:aion", f"resident:{r.Resident('未登记').id}"):
                self.assertEqual(0, await cov.mark_covered(db, invalid, refs))
            self.assertEqual([(cov.OWNER_SECOND,)], await (await db.execute(
                "SELECT DISTINCT owner_id FROM memory_message_coverage")).fetchall())
            self.assertEqual(set(), await cov.covered_message_ids(db, cov.OWNER_MAIN, refs))
            with self.assertRaises(r.IdentityError):
                await cov.filter_uncovered_messages(db, "resident:unregistered", [{"id": "m"}])
            await db.execute("ALTER TABLE memory_message_coverage RENAME COLUMN owner_id TO broken")
            with self.assertRaises(sqlite3.OperationalError) as raised:
                await cov.filter_uncovered_messages(db, cov.OWNER_SECOND, [{"id": "m"}])
            self.assertIn("owner_id", str(raised.exception))

    async def test_private_boundary_and_version_stamp_are_not_migration_guards(self):
        from routes import chat
        from private_reply import prepare_private_reply
        for forged in (r.COMPANION, "unknown", "user"):
            with self.assertRaises(r.IdentityError):
                prepare_private_reply({"role": "assistant", "sender": forged, "content": "test"})
        with self.assertRaises(r.IdentityError):
            await chat._save_private_message("p", "id", "foreign", "test", 1)
        async with self.db.get_db() as db:
            await db.execute("PRAGMA user_version=99")
            await self.db._stamp_schema_version(db)
            self.assertEqual(await self.db.read_schema_version(db), 99)
