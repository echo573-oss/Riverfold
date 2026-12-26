"""第二批 2A：成员权威表回填、切换后不回落、最低兼容读者闸门与在场区间。

全部在临时目录的合成旧库上进行；不接触真实数据，不调用模型。
"""
import asyncio
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import residents as r
import resident_scenes as scenes
import scene_migration
import schema_meta

LEGACY_ROOMS = """
CREATE TABLE chatroom_rooms (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'group',
    aion_persona TEXT DEFAULT '', connor_persona TEXT DEFAULT '',
    context_minutes INTEGER DEFAULT 30, ai_chat_rounds INTEGER DEFAULT 3,
    include_cross_messages INTEGER NOT NULL DEFAULT 1, include_peer_dm INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    aion_model TEXT DEFAULT '', connor_model TEXT DEFAULT '');
CREATE TABLE chatroom_messages (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, sender TEXT NOT NULL, content TEXT NOT NULL,
    attachments TEXT DEFAULT '[]', created_at REAL NOT NULL);
"""
# 与真实库聚合同形：4 间群聊、4 间旧伴侣单聊，成对线路覆盖各异，人格覆盖为空。
ROOMS = [
    ("g1", scenes.GROUP, "Codex-5.6-Sol", "AGY · Gemini 4 Argon"),
    ("g2", scenes.GROUP, "Codex-5.6-Sol", "Vertex · 4 Argon"),
    ("g3", scenes.GROUP, "", ""),
    ("g4", scenes.GROUP, "Codex-5.6-Sol", "AGY · Claude Opus 5.5"),
    ("d1", scenes.DIRECT, "Codex-5.6-Sol", "AGY · Gemini 4 Argon"),
    ("d2", scenes.DIRECT, "Codex-5.6-Sol", "AGY · Gemini 4 Carbon"),
    ("d3", scenes.DIRECT, "Codex-5.6-Sol", "Vertex · 4 Argon"),
    ("d4", scenes.DIRECT, "", "AGY · Gemini 4 Argon"),
]


def build_legacy_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(LEGACY_ROOMS)
    for index, (room_id, kind, aion_model, connor_model) in enumerate(ROOMS):
        con.execute("INSERT INTO chatroom_rooms(id,title,type,aion_model,connor_model,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?)", (room_id, room_id.upper(), kind, aion_model, connor_model, index, index))
        senders = ["user", "connor", "system", "user", "connor"]
        if kind == scenes.GROUP:
            senders += ["aion", "user", "aion"]
        for n, sender in enumerate(senders):
            # 每间房都有两条同一秒的消息，序号必须按写入顺序区分它们。
            stamp = 100 + index * 10 + min(n, 3)
            con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)",
                        (f"{room_id}-m{n}", room_id, sender, f"{room_id} 第{n}条", stamp))
    con.commit()
    con.close()


def legacy_visible(con, reader: str, room_id: str) -> list[str]:
    """独立写出的旧规则：群聊三人、旧伴侣单聊两人，读者与作者都按房型推导。"""
    rules = {scenes.GROUP: ("user", r.PRIMARY, r.COMPANION), scenes.DIRECT: ("user", r.COMPANION)}
    kind = con.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,)).fetchone()[0]
    if reader not in rules[kind]:
        return []
    rows = con.execute("SELECT id, sender FROM chatroom_messages WHERE room_id=? ORDER BY created_at, rowid",
                       (room_id,)).fetchall()
    return [message_id for message_id, sender in rows if sender in (*rules[kind], "system")]


class IsolatedDb(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import config
        import database
        self.database = database
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db_path = self.root / "chat.db"
        for module, key, value in ((config, "DATA_DIR", self.root), (config, "DB_PATH", self.db_path),
                                   (database, "DB_PATH", self.db_path)):
            self.enterContext(patch.object(module, key, value))
        assert all(Path(p).resolve().is_relative_to(self.root)
                   for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))

    def rows(self, sql, args=()):
        con = sqlite3.connect(self.db_path)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def dump(self):
        return {table: self.rows(f"SELECT * FROM {table} ORDER BY 1, 2") for table in
                ("chatroom_members", "chatroom_messages", "chatroom_rooms", "chatroom_message_seq")} | {
            "meta": self.rows("SELECT key, value FROM schema_meta ORDER BY key"),
            "triggers": self.rows("SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name")}

    def own_triggers(self):
        names = ",".join(repr(name) for name in scene_migration.TRIGGERS)
        return self.rows(f"SELECT name FROM sqlite_master WHERE type='trigger' AND name IN ({names})")

    async def init(self):
        out = io.StringIO()
        with redirect_stdout(out):
            await self.database.init_db()
        return out.getvalue()


class LegacyBackfillTests(IsolatedDb):
    async def test_backfill_matches_legacy_rules_and_rerun_is_zero_delta(self):
        build_legacy_db(self.db_path)
        con = sqlite3.connect(self.db_path)
        expected = {(reader, room): legacy_visible(con, reader, room) for reader in r.LEGACY_IDS for room, *_ in ROOMS}
        con.close()
        await self.init()
        self.assertEqual([(1,)], self.rows("SELECT COUNT(*) FROM schema_meta WHERE key=?", (scene_migration.BACKFILL_KEY,)))
        self.assertEqual([("3",)], self.rows("SELECT value FROM schema_meta WHERE key='min_reader_schema'"))
        self.assertEqual([(self.database.SCHEMA_VERSION,)], self.rows("PRAGMA user_version"))
        async with self.database.get_db() as db:
            for room_id, kind, aion_model, connor_model in ROOMS:
                roster = await scenes.roster(db, room_id)
                overrides = {r.PRIMARY: aion_model, r.COMPANION: connor_model}
                self.assertEqual(roster.ids, scene_migration.LEGACY_ROSTERS[kind])
                self.assertEqual([(s.member, s.model, s.persona, s.joined_seq, s.left_seq) for s in roster.current],
                                 [(m, overrides.get(m, ""), "", 0, None) for m in scene_migration.LEGACY_ROSTERS[kind]])
                for reader in r.LEGACY_IDS:
                    rows = await (await db.execute(
                        "SELECT m.id FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
                        f"WHERE m.room_id=? AND {scenes.history_filter(reader)} ORDER BY m.seq", (room_id,))).fetchall()
                    self.assertEqual([row[0] for row in rows], expected[(reader, room_id)], (reader, room_id))
        ordered = self.rows("SELECT seq FROM chatroom_messages ORDER BY created_at, rowid")
        self.assertEqual([row[0] for row in ordered], list(range(1, len(ordered) + 1)))
        self.assertEqual([(len(ordered),)], self.rows("SELECT value FROM chatroom_message_seq"))
        before = self.dump()
        await self.init()
        async with self.database.get_db() as db:
            self.assertEqual({"status": "ready"}, await scene_migration.migrate(db))
        self.assertEqual(before, self.dump())

    async def test_anomalous_room_halts_without_writing_and_resumes_after_fix(self):
        build_legacy_db(self.db_path)
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES ('x','d1','aion','错位',1)")
        con.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES ('t','T','theater',1,1)")
        con.commit()
        con.close()
        log = await self.init()
        self.assertIn("聊天室成员回填已停止", log)
        self.assertIn("foreign_sender", log)
        self.assertIn("unknown_type", log)
        self.assertEqual([(0,)], self.rows("SELECT COUNT(*) FROM chatroom_members"))
        self.assertEqual([], self.rows("SELECT key FROM schema_meta"))
        self.assertEqual([], self.own_triggers())
        self.assertEqual([(0,)], self.rows("SELECT COUNT(*) FROM chatroom_messages WHERE seq IS NOT NULL"))
        async with self.database.get_db() as db:
            for room_id, *_ in ROOMS:
                with self.assertRaises(r.IdentityError):
                    await scenes.check_room(db, room_id, "user")
        con = sqlite3.connect(self.db_path)
        con.execute("DELETE FROM chatroom_messages WHERE id='x'")
        con.execute("DELETE FROM chatroom_rooms WHERE id='t'")
        con.commit()
        con.close()
        await self.init()
        self.assertEqual([(len(ROOMS),)], self.rows("SELECT COUNT(DISTINCT room_id) FROM chatroom_members"))

    async def test_failure_mid_write_rolls_back_every_part(self):
        build_legacy_db(self.db_path)
        calls = []

        def fault(room_id):
            calls.append(room_id)
            if len(calls) == 3:
                raise RuntimeError("注入故障")

        from db_connection import connect_db
        async with connect_db(self.db_path) as db:
            with self.assertRaisesRegex(RuntimeError, "注入故障"):
                await scene_migration.migrate(db, fault=fault)
        self.assertEqual([(0,)], self.rows("SELECT COUNT(*) FROM chatroom_members"))
        self.assertEqual([(0,)], self.rows("SELECT COUNT(*) FROM chatroom_messages WHERE seq IS NOT NULL"))
        self.assertEqual([], self.rows("SELECT key FROM schema_meta"))
        self.assertEqual([], self.own_triggers())
        self.assertEqual({"status": "migrated", "rooms": len(ROOMS)},
                         {k: v for k, v in (await scene_migration.migrate_file(self.db_path)).items()
                          if k in ("status", "rooms")})


class SwitchedSourceTests(IsolatedDb):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        build_legacy_db(self.db_path)
        await self.init()

    async def test_no_fallback_for_missing_half_or_foreign_members(self):
        con = sqlite3.connect(self.db_path)
        con.execute("DELETE FROM chatroom_members WHERE room_id='g1'")
        con.execute("DELETE FROM chatroom_members WHERE room_id='d1' AND member_id=?", (r.COMPANION,))
        con.execute("INSERT INTO chatroom_members VALUES ('g2','stranger',3,0,NULL,'','',1,1)")
        con.commit()
        con.close()
        async with self.database.get_db() as db:
            for room_id in ("g1", "d1", "g2"):
                with self.assertRaises(r.IdentityError):
                    await scenes.roster(db, room_id)
                with self.assertRaises(r.IdentityError):
                    await scenes.check_room(db, room_id, "system")
            self.assertEqual((await scenes.roster(db, "g3")).speakers, r.LEGACY_IDS)

    async def test_new_rooms_get_members_in_the_same_transaction_and_old_slots_stay_frozen(self):
        from routes import chatroom as routes
        self.enterContext(patch.object(routes.manager, "broadcast", AsyncMock()))
        with patch.object(routes, "load_chatroom_config", return_value={"aion_model": "红线", "connor_model": "蓝线"}):
            room = await routes.create_room(routes.RoomCreate(title="新群", type=scenes.GROUP))
            direct = await routes.create_room(routes.RoomCreate(title="新单聊", type=scenes.DIRECT))
        self.assertEqual((room["aion_model"], room["connor_model"]), ("红线", "蓝线"))
        self.assertEqual([("", "", "", "")], self.rows(
            "SELECT aion_model, connor_model, aion_persona, connor_persona FROM chatroom_rooms WHERE id=?", (room["id"],)))
        self.assertEqual([("user", ""), (r.PRIMARY, "红线"), (r.COMPANION, "蓝线")], self.rows(
            "SELECT member_id, model FROM chatroom_members WHERE room_id=? ORDER BY position", (room["id"],)))
        self.assertEqual([("user",), (r.COMPANION,)], self.rows(
            "SELECT member_id FROM chatroom_members WHERE room_id=? ORDER BY position", (direct["id"],)))
        with self.assertRaises(r.IdentityError):
            await routes.create_room(routes.RoomCreate(title="未知", type="theater"))
        # 冻结的成对列与成员覆盖不一致时，所有读取都以成员表为准。
        con = sqlite3.connect(self.db_path)
        con.execute("DROP TRIGGER trg_chatroom_rooms_legacy_slot_writes")
        con.execute("UPDATE chatroom_rooms SET aion_model='冻结', connor_model='冻结' WHERE id='g1'")
        con.commit()
        con.close()
        loaded, _ = await routes._load_room_and_messages("g1")
        self.assertEqual((loaded["aion_model"], loaded["connor_model"]), ("Codex-5.6-Sol", "AGY · Gemini 4 Argon"))
        self.assertEqual(routes._resolve_aion_model(room=loaded), "Codex-5.6-Sol")
        settings = await routes.get_room_settings("g1")
        self.assertEqual(settings["room"]["connor_model"], "AGY · Gemini 4 Argon")
        listed = {item["id"]: item for item in await routes.list_rooms()}
        self.assertEqual(listed["g1"]["aion_model"], "Codex-5.6-Sol")
        with patch.object(routes, "save_chatroom_config"), patch.object(routes, "spawn_generation_task"):
            await routes.patch_room_settings("g1", routes.ChatroomSettingsUpdate(connor_model="新线"))
        self.assertEqual([("冻结",)], self.rows("SELECT connor_model FROM chatroom_rooms WHERE id='g1'"))
        self.assertEqual([("新线",)], self.rows(
            "SELECT model FROM chatroom_members WHERE room_id='g1' AND member_id=?", (r.COMPANION,)))

    def test_resident_effort_routes_reuses_resident_route_and_skips_invalid(self):
        from types import SimpleNamespace
        import config
        import resident_runtime
        from routes import chatroom as routes
        new_id = "6f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d"
        other_id = "7f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d"
        broken_id = "8f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d"
        stints = {
            r.PRIMARY: SimpleNamespace(member=r.PRIMARY, model="Legacy-Aion-302"),
            r.COMPANION: SimpleNamespace(member=r.COMPANION, model=""),
            new_id: SimpleNamespace(member=new_id, model="Alias · Override"),
            other_id: SimpleNamespace(member=other_id, model=""),
            broken_id: SimpleNamespace(member=broken_id, model=""),
        }
        expanded_roster = SimpleNamespace(
            ids=("user", r.PRIMARY, r.COMPANION, new_id, other_id, broken_id),
            speakers=(r.PRIMARY, r.COMPANION, new_id, other_id, broken_id),
            stint=lambda member_id: stints[member_id],
        )
        pure_new_roster = SimpleNamespace(
            ids=("user", new_id, other_id, broken_id),
            speakers=(new_id, other_id, broken_id),
            stint=lambda member_id: stints[member_id],
        )
        legacy_roster = SimpleNamespace(
            ids=("user", r.PRIMARY, r.COMPANION),
            speakers=(r.PRIMARY, r.COMPANION),
            stint=lambda member_id: stints[member_id],
        )
        fake_dir = r.Directory([
            r.Resident("AI", r.PRIMARY),
            r.Resident("第二AI", r.COMPANION),
            r.Resident("小满", new_id, True, "人设", "Std-Default"),
            r.Resident("小暑", other_id, True, "人设", "Native-302"),
            r.Resident("断线", broken_id, True, "人设", "Unknown-Route"),
        ])
        models = {
            "Canonical-Override": {"provider": "siwc", "model": "m1"},
            "Native-302": {"provider": "302.ai", "model": "m2"},
            "Legacy-Aion-302": {"provider": "302.ai", "model": "m3"},
            "Hidden-Agy": {"provider": "antigravity_cli", "model": "m4"},
        }
        with (patch.object(r, "DIRECTORY", fake_dir),
              patch.dict(config.MODELS, models, clear=True),
              patch.dict(config._LEGACY_MODEL_KEY_ALIASES, {"Alias · Override": "Canonical-Override"}),
              patch.object(routes, "load_chatroom_config", return_value={"aion_model": "Canonical-Override", "connor_model": "Hidden-Agy"})):
            # 混合扩员房：岚的有效隔离线路（require_scene_route）与新居民线路一并纳入；Lumi 走了未过隔离核验的 Hidden-Agy 被跳过，不阻塞设置。
            self.assertEqual(
                routes._resident_effort_routes(expanded_roster),
                [
                    resident_runtime.require_scene_route("Legacy-Aion-302"),
                    resident_runtime.resident_route(expanded_roster, new_id),
                    resident_runtime.resident_route(expanded_roster, other_id),
                ],
            )
            self.assertEqual(
                routes._resident_effort_routes(expanded_roster),
                ["Legacy-Aion-302", "Canonical-Override", "Native-302"],
            )
            # 纯新居民房：仅解析在场新居民有效线路。
            self.assertEqual(routes._resident_effort_routes(pure_new_roster), ["Canonical-Override", "Native-302"])
            # 传统原两人房由可见下拉框实时驱动，返回空列表；None 也返回空列表。
            self.assertEqual(routes._resident_effort_routes(legacy_roster), [])
            self.assertEqual(routes._resident_effort_routes(None), [])

    async def test_room_reasoning_effort_reaches_final_provider_for_resident_rooms(self):
        import asyncio
        import ai_providers
        import anthropic_messages
        import config
        from routes import chatroom as routes

        r1 = "6f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d"
        r2 = "7f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d"
        fake_dir = r.Directory([
            r.Resident("AI", r.PRIMARY),
            r.Resident("第二AI", r.COMPANION),
            r.Resident("小满", r1, True, "我是小满", "Test-SIWC"),
            r.Resident("小暑", r2, True, "我是小暑", "Test-302"),
        ])
        fake_models = {
            "Test-SIWC": {"provider": "siwc", "model": "gpt-test", "vision": True},
            "Test-302": {
                "provider": "302.ai",
                "model": "claude-test",
                "max_tokens": 256,
                "adaptive": True,
                "vision": True,
            },
        }
        recorded: list[tuple[str, str, str]] = []

        async def fake_call_siwc(messages, model, meta=None, temperature=None, max_tokens=None, request_timeout=120):
            recorded.append(("siwc", (meta or {}).get("_room_log", {}).get("room_id", ""), (meta or {}).get("reasoning_effort", "")))
            yield "收到。"

        async def fake_call_302(messages, cfg, meta, max_tokens, cancel_event, request_timeout):
            body = anthropic_messages.build_request(messages, cfg, meta, max_tokens)
            recorded.append(("302.ai", (meta or {}).get("_room_log", {}).get("room_id", ""), body["output_config"]["effort"]))
            yield "明白。"

        async with self.database.get_db() as db:
            for room_id, kind, members in (
                ("direct-new", scenes.DIRECT, (r1,)),
                ("group-mixed", scenes.GROUP, (r.PRIMARY, r2)),
                ("group-new", scenes.GROUP, (r1, r2)),
            ):
                await db.execute(
                    "INSERT INTO chatroom_rooms(id,title,type,context_minutes,created_at,updated_at) VALUES(?,?,?,30,1,1)",
                    (room_id, room_id, kind),
                )
                with patch.object(r, "DIRECTORY", fake_dir):
                    if kind == scenes.DIRECT:
                        await scenes.open_direct(db, room_id, members[0])
                    else:
                        await scenes.open_group(db, room_id, members)
            await db.commit()

        effort_settings = {
            "siwc_reasoning_effort": "low",
            "ai302_effort": "low",
            "window_reasoning_efforts": {
                "room:direct-new": "xhigh",
                "room:group-mixed": "high",
                "302:room:group-mixed": "max",
                "room:group-new": "high",
                "302:room:group-new": "xhigh",
            },
        }
        msgs = [{"id": "u1", "sender": "user", "content": "测试推理强度", "created_at": 1.0, "seq": 1}]
        with (patch.object(r, "DIRECTORY", fake_dir),
              patch.dict(config.MODELS, fake_models, clear=True),
              patch.dict(ai_providers.MODELS, fake_models, clear=True),
              patch.dict(config.SETTINGS, effort_settings, clear=False),
              patch.dict(ai_providers.SETTINGS, effort_settings, clear=False),
              patch.object(ai_providers, "call_siwc", fake_call_siwc),
              patch.object(anthropic_messages, "call_302", fake_call_302),
              patch.object(routes, "scene_group_context", AsyncMock(return_value=([{"role": "user", "content": "你好"}], None))),
              patch.object(routes, "load_chatroom_config", return_value={"aion_model": "Test-SIWC"})):
            q = asyncio.Queue()
            await routes._reply_resident(r1, "direct-new", msgs, 30, "测试推理强度", q, scene=scenes.DIRECT, hold_save=True)
            await routes._reply_resident(r.PRIMARY, "group-mixed", msgs, 30, "测试推理强度", q, scene=scenes.GROUP, model_key="Test-SIWC", hold_save=True)
            await routes._reply_resident(r2, "group-mixed", msgs, 30, "测试推理强度", q, scene=scenes.GROUP, hold_save=True)
            await routes._reply_resident(r1, "group-new", msgs, 30, "测试推理强度", q, scene=scenes.GROUP, hold_save=True)
            await routes._reply_resident(r2, "group-new", msgs, 30, "测试推理强度", q, scene=scenes.GROUP, hold_save=True)

        self.assertEqual(recorded, [
            ("siwc", "direct-new", "xhigh"),
            ("siwc", "group-mixed", "high"),
            ("302.ai", "group-mixed", "max"),
            ("siwc", "group-new", "high"),
            ("302.ai", "group-new", "xhigh"),
        ])

    async def test_old_version_slot_writes_are_translated_into_members(self):
        con = sqlite3.connect(self.db_path)
        con.execute("UPDATE chatroom_rooms SET connor_model='旧版写入' WHERE id='g2'")
        con.execute("INSERT INTO chatroom_rooms(id,title,type,aion_model,created_at,updated_at) "
                    "VALUES ('old','旧版建房','group','旧红',5,5)")
        con.commit()
        con.close()
        self.assertEqual([("旧版写入",)], self.rows(
            "SELECT model FROM chatroom_members WHERE room_id='g2' AND member_id=?", (r.COMPANION,)))
        self.assertEqual([("user", ""), (r.PRIMARY, "旧红"), (r.COMPANION, "")], self.rows(
            "SELECT member_id, model FROM chatroom_members WHERE room_id='old' ORDER BY position"))

    async def test_sequence_never_reuses_and_revoked_members_cannot_write(self):
        top = self.rows("SELECT value FROM chatroom_message_seq")[0][0]
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES ('n1','g1','user','新',900)")
        con.execute("DELETE FROM chatroom_messages WHERE id='n1'")
        con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES ('n2','g1','user','再',900)")
        con.execute("UPDATE chatroom_members SET left_seq=? WHERE room_id='g1' AND member_id=?", (top + 3, r.COMPANION))
        con.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "chatroom_member_revoked"):
            con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES ('n3','g1',?,'越权',901)",
                        (r.COMPANION,))
        con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES ('n4','g1','system','提示',901)")
        con.commit()
        con.close()
        self.assertEqual([(top + 2,), (top + 3,)], self.rows("SELECT seq FROM chatroom_messages WHERE id IN ('n2','n4') ORDER BY seq"))
        async with self.database.get_db() as db:
            with self.assertRaises(r.IdentityError):
                await scenes.check_room(db, "g1", r.COMPANION)
            await scenes.check_room(db, "g1", r.PRIMARY)


class IntervalVisibilityTests(IsolatedDb):
    """以后的版本会写出成员区间；本版读者必须按序号区间判定，不按房型或时间反推。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.init()
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES ('c','C','group',1,1)")
        for n, (sender, stamp) in enumerate([("user", 10), (r.COMPANION, 11), ("user", 20), ("user", 20),
                                             ("system", 21), ("user", 30), (r.COMPANION, 31)]):
            con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)",
                        (f"c{n}", "c", sender, f"第{n}条", stamp))
        seq = dict(con.execute("SELECT id, seq FROM chatroom_messages WHERE room_id='c'").fetchall())
        # 第二位在 c2（与 c3 同一秒）之后离开、c5 之前回来：离开期间与同秒的后一条都不可见。
        con.execute("UPDATE chatroom_members SET left_seq=? WHERE room_id='c' AND member_id=?", (seq["c3"], r.COMPANION))
        con.execute("INSERT INTO chatroom_members VALUES ('c',?,2,?,NULL,'','',1,1)", (r.COMPANION, seq["c5"]))
        con.commit()
        con.close()

    async def visible(self, reader):
        async with self.database.get_db() as db:
            rows = await (await db.execute(
                "SELECT m.id FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
                f"WHERE m.room_id='c' AND {scenes.history_filter(reader)} ORDER BY m.seq")).fetchall()
        return [row[0] for row in rows]

    async def test_absence_same_second_boundary_and_rejoin(self):
        self.assertEqual(await self.visible(r.COMPANION), ["c0", "c1", "c2", "c5", "c6"])
        self.assertEqual(await self.visible(r.PRIMARY), [f"c{n}" for n in range(7)])
        async with self.database.get_db() as db:
            roster = await scenes.check_history(db, "c")
            self.assertEqual(roster.speakers, r.LEGACY_IDS)
            self.assertTrue(await scene_migration.deviates(db, "c"))
            self.assertEqual(await scene_migration.deviating_rooms(db), ["c"])
            self.assertEqual(await scenes.unattributed_messages(db), 0)
        from routes import chatroom as routes
        _, msgs = await routes._load_room_and_messages("c")
        self.assertEqual([m["id"] for m in msgs if roster.visible(r.COMPANION, m)], ["c0", "c1", "c2", "c5", "c6"])

    async def test_author_must_have_been_present_when_writing(self):
        con = sqlite3.connect(self.db_path)
        con.execute("UPDATE chatroom_members SET left_seq=3 WHERE room_id='c' AND member_id=? AND joined_seq=0", (r.PRIMARY,))
        con.commit()
        con.close()
        con = sqlite3.connect(self.db_path)
        con.execute("DROP TRIGGER trg_chatroom_messages_revoked")
        con.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES ('late','c',?,'离开后',40)",
                    (r.PRIMARY,))
        con.commit()
        con.close()
        async with self.database.get_db() as db:
            with self.assertRaises(r.IdentityError):
                await scenes.check_history(db, "c")
            self.assertEqual(await scenes.unattributed_messages(db), 1)
        self.assertNotIn("late", await self.visible(r.COMPANION))

    async def test_legacy_v2_exports_refuse_rooms_whose_members_changed(self):
        from homecoming.snapshot import build_snapshot_sections
        from homecoming import return_importer
        sections = dict(now=100, supervision_snapshot={}, worldbook={}, chatroom_config={}, settings={},
                        location_config={}, location_status={}, camera_config={}, digest_anchor={})
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES ('plain','P','group',1,1)")
        con.commit()
        self.assertEqual(scene_migration.deviating_rooms_sync(con), ["c"])
        con.close()
        effect = {"table": "chatroom_messages", "container_id": "c",
                  "message": {"id": "back", "text": "离线回传", "created_at": 50, "sender_id": "main"}}
        async with self.database.get_db() as db:
            with self.assertRaises(r.IdentityError):
                await build_snapshot_sections(db, **sections)
            with self.assertRaises(r.IdentityError):
                await return_importer._insert_message(db, effect, [])
            await return_importer._insert_message(db, {**effect, "container_id": "plain"}, [])
            await db.execute("DELETE FROM chatroom_members WHERE room_id='c' AND joined_seq > 0")
            await db.execute("UPDATE chatroom_members SET left_seq=NULL WHERE room_id='c'")
            await db.execute("DELETE FROM chatroom_messages WHERE room_id='plain'")
            self.assertEqual(await scene_migration.deviating_rooms(db), [])
            self.assertIn("timelines", await build_snapshot_sections(db, **sections))
            await db.rollback()


class CompatibilityGateTests(IsolatedDb):
    async def test_newer_reader_requirement_blocks_startup_before_any_change(self):
        con = sqlite3.connect(self.db_path)
        con.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)")
        con.execute("INSERT INTO schema_meta VALUES ('min_reader_schema', '99', 1)")
        con.execute("PRAGMA user_version=99")
        con.commit()
        con.close()
        before = self.rows("SELECT type, name, sql FROM sqlite_master ORDER BY name")
        with self.assertRaisesRegex(RuntimeError, "不低于 99"):
            await self.init()
        self.assertEqual(before, self.rows("SELECT type, name, sql FROM sqlite_master ORDER BY name"))
        self.assertEqual([(99,)], self.rows("PRAGMA user_version"))

    async def test_min_reader_only_increases(self):
        await self.init()
        async with self.database.get_db() as db:
            await schema_meta.raise_min_reader(db, scene_migration.DEVIATION_READER)
            await schema_meta.raise_min_reader(db, 2)
            await db.commit()
            self.assertEqual(await schema_meta.min_reader(db), scene_migration.DEVIATION_READER)
        self.assertGreaterEqual(self.database.SCHEMA_VERSION, scene_migration.DEVIATION_READER)

    async def test_rollback_and_restore_entries_refuse_incompatible_combinations(self):
        import importlib.util
        import sys
        repo = Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location("rollback_guard", repo / "scripts" / "rollback_guard.py")
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        self.assertEqual(guard.target_schema_version("a70785f"), 3)
        self.assertEqual(guard.parse_schema_version(Path(self.database.__file__).read_text(encoding="utf-8")),
                         self.database.SCHEMA_VERSION)
        self.assertFalse(guard.decide(3, 4, 4)[0])
        self.assertTrue(guard.decide(4, 4, 4)[0])
        self.assertTrue(guard.decide(3, 3, 4)[0])
        await self.init()
        self.assertEqual(guard.database_requirements(self.db_path), (3, self.database.SCHEMA_VERSION))
        sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
        try:
            import restore_backup
        finally:
            sys.path.pop(0)
        for level, expect in ((0, None), (self.database.SCHEMA_VERSION, None), (99, "不低于 99")):
            con = sqlite3.connect(self.db_path)
            con.execute("UPDATE schema_meta SET value=? WHERE key='min_reader_schema'", (json.dumps(level),))
            con.commit()
            con.close()
            bundle = self.root / f"b{level}.zip"
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.write(self.db_path, "chat.db")
            problem = restore_backup.bundle_reader_problem(bundle)
            if expect is None:
                self.assertIsNone(problem)
            else:
                self.assertIn(expect, problem)
            self.assertEqual(guard.bundle_requirements(bundle)[0], level)
            self.assertEqual(guard.main(["--target", "a70785f", "--bundle", str(bundle)]), 2 if level > 3 else 0)


class BackupCutPointTests(IsolatedDb):
    async def test_state_files_are_read_before_the_database_snapshot(self):
        import backup_service
        await self.init()
        anchor = self.root / "digest_anchor.json"
        anchor.write_text(json.dumps({"anchor_ts": 100}), encoding="utf-8")
        real = backup_service._snapshot_database

        def racing_snapshot(source, target):
            # 模拟快照期间整理提交并推进锚点：包里的锚点只能落后于库，不能超前。
            if Path(source) == self.db_path:
                anchor.write_text(json.dumps({"anchor_ts": 200}), encoding="utf-8")
            return real(source, target)

        with patch.object(backup_service, "DATA_DIR", self.root), \
             patch.object(backup_service, "_snapshot_database", racing_snapshot):
            result = backup_service.create_snapshot(source_db=self.db_path, backup_dir=self.root / "backups",
                                                    include_dirs=())
        self.assertTrue(result.ok, result.error)
        with zipfile.ZipFile(result.path) as archive:
            self.assertEqual(json.loads(archive.read("files/digest_anchor.json")), {"anchor_ts": 100})


if __name__ == "__main__":
    unittest.main()
