"""《记忆星云》：素材边界、续写落库、旧星云迁入、书卷与星空同源、闲时翻看整理。

全部使用隔离临时库与合成数据（config._is_test_process() 重定向 DATA_DIR），不碰真实 chat.db 或 memory-sky/data。
"""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import capabilities
import config
import database
import residents
from narrative import browse, digest, legacy, runtime, sky, sources, store
from narrative.runtime import Runtime
from narrative.store import ChapterWrite
from narrative.works import NEBULA, RIVER

OTHER = "6f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d"


def fake_runtime(reply, prompts):
    async def call(prompt):
        prompts.append(prompt)
        return reply(prompt) if callable(reply) else reply
    return Runtime("Lumi", "知", "[Lumi的人设]\n温柔。\n\n", "test-line", call)


class NebulaCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(self._tmpdir.name)
        self._old = (database.DB_PATH, config.DB_PATH, config.SETTINGS_PATH)
        self._old_settings = json.loads(json.dumps(config.SETTINGS))
        database.DB_PATH = config.DB_PATH = tmp / "nebula.db"
        config.SETTINGS_PATH = tmp / "settings.json"
        assert str(database.DB_PATH).startswith(str(tmp)) and str(config.DATA_DIR) != str(config.BASE_DIR / "data")
        await database.init_db()
        capabilities.set_capability_enabled("nebula_digest", True)

    async def asyncTearDown(self):
        config.SETTINGS.clear()
        config.SETTINGS.update(self._old_settings)
        database.DB_PATH, config.DB_PATH, config.SETTINGS_PATH = self._old
        self._tmpdir.cleanup()

    async def room(self, room_id, kind, *messages):
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,?,?)",
                (room_id, room_id, kind, 1.0, 1.0),
            )
            for mid, sender, content, ts in messages:
                await db.execute(
                    "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                    (mid, room_id, sender, content, ts),
                )
            await db.commit()

    async def add_messages(self, room_id, *messages):
        async with database.get_db() as db:
            for mid, sender, content, ts in messages:
                await db.execute(
                    "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                    (mid, room_id, sender, content, ts),
                )
            await db.commit()


class NebulaSourceAndDigestTests(NebulaCase):
    async def seed_rooms(self, ts):
        lumi = residents.COMPANION
        await self.room("dm_main", "connor_1v1",
                        ("a1", "user", "今晚我们给星星起名字吧", ts),
                        ("a2", lumi, "那这颗叫树莓味的星。", ts + 10),
                        ("a3", "system", "系统提示不算对话", ts + 11))
        await self.room("dm_side", "connor_1v1", ("b1", "user", "换了个窗口也还是想你", ts + 20))
        await self.room("group", "group",
                        ("g1", "user", "群里大家一起吃火锅", ts + 30),
                        ("g2", lumi, "我在群里也夹了一筷子", ts + 31))
        # 其他居民的单聊：房型相同，但单聊对象不是 Lumi。
        (Path(config.DATA_DIR) / residents.DIRECTORY_FILE).write_text(json.dumps(
            {"residents": [{"id": OTHER, "name": "小满", "persona": "小满", "route": ""}]}, ensure_ascii=False),
            encoding="utf-8")
        self.addCleanup(lambda: (Path(config.DATA_DIR) / residents.DIRECTORY_FILE).unlink(missing_ok=True))
        self.enterContext(patch.object(residents, "DIRECTORY", residents.DIRECTORY))
        residents.reload_directory()
        await self.room("dm_other", "connor_1v1")
        import resident_scenes as scenes
        async with database.get_db() as db:
            await scenes.open_direct(db, "dm_other", OTHER)
            await db.commit()
        await self.add_messages("dm_other", ("o1", "user", "这是和小满的悄悄话", ts + 40), ("o2", OTHER, "小满回了一句", ts + 41))

    async def test_only_lumi_own_direct_rooms_are_read(self):
        ts = time.time() - 600
        await self.seed_rooms(ts)
        async with database.get_db() as db:
            msgs = await sources.fetch_messages(db, NEBULA, after_ts=0)
        self.assertEqual(["chatroom:a1", "chatroom:a2", "chatroom:b1"], [m["_source_id"] for m in msgs])
        self.assertEqual(["user", "assistant", "user"], [m["role"] for m in msgs])

    async def test_digest_writes_star_with_attrs_theme_and_verified_links(self):
        ts = time.time() - 600
        await self.seed_rooms(ts)
        old = await store.create_chapter(NEBULA, ChapterWrite(title="树莓味的约定", content="很久以前的一颗星。",
                                                                 star={"importance": 4, "valence": 0.5, "arousal": 0.2}))
        async with database.get_db() as db:
            theme, _ = await store.create_group(db, NEBULA, kind="theme", title="深夜造梦局", description="一起造梦",
                                                actor="user", origin="manual")
            await store.add_member(db, NEBULA, theme["id"], old["id"], actor="user", origin="manual")
            await db.commit()
        reply = json.dumps({
            "decision": "new_chapter", "reason": "给星星起名",
            "chapter": {"title": "树莓味的星", "content": "你说给星星起名字，我就把它叫作树莓味的星。",
                        "period_label": "2026-12-30", "importance": 5, "valence": 0.8, "arousal": 0.7,
                        "source_message_ids": ["chatroom:a1", "chatroom:g1", "a2"]},
            "placement": {"volume": {"new": True, "title": "第一卷｜开始起名字"},
                          "themes": ["T1", {"new": True, "title": "给星星起名", "description": "那些起名的夜晚"}],
                          "links": [{"chapter_id": old["id"], "strength": "strong"},
                                    {"chapter_id": "nebula_missing", "strength": "soft"}]},
        }, ensure_ascii=False)
        prompts = []
        # 记忆整理的批次同时含单聊与群聊；星云只拿它确定这次整理到哪里。
        async with database.get_db() as db:
            rows = await (await db.execute(
                "SELECT id, room_id, sender, content, created_at FROM chatroom_messages "
                "WHERE room_id IN ('dm_main','dm_side','group') AND sender <> 'system' ORDER BY created_at")).fetchall()
        batch = [{"id": r[0], "room_id": r[1], "sender": r[2], "content": r[3], "created_at": r[4],
                  "_source": "group" if r[1] == "group" else "private", "_source_id": f"chatroom:{r[0]}"} for r in rows]
        result = await digest.continue_from_digest(NEBULA, fake_runtime(reply, prompts), batch_msgs=batch,
                                                   created_memories=[])
        self.assertTrue(result["written"])
        body = prompts[0].split("【完整聊天原文（按时间正序）】", 1)[1]
        for expected in ("今晚我们给星星起名字吧", "那这颗叫树莓味的星", "换了个窗口也还是想你"):
            self.assertIn(expected, body)
        for unexpected in ("火锅", "夹了一筷子", "悄悄话", "系统提示不算对话"):
            self.assertNotIn(unexpected, body)
        self.assertIn("importance（整数 1–5）", prompts[0])
        self.assertIn("T1 深夜造梦局（1 篇）", prompts[0])
        chapter = await store.get_chapter(NEBULA, result["chapter_id"])
        self.assertEqual({"importance": 5, "valence": 0.8, "arousal": 0.7}, chapter["star"])
        self.assertEqual(["chatroom:a1", "chatroom:a2"], chapter["source_refs"])
        self.assertEqual("第一卷｜开始起名字", chapter["placement"]["volume"]["title"])
        self.assertEqual(["深夜造梦局", "给星星起名"], [t["title"] for t in chapter["placement"]["themes"]])
        self.assertEqual([{"chapter_id": old["id"], "strength": "strong", "title": "树莓味的约定"}], chapter["links"])
        data = await sky.sky_data(NEBULA)
        star = next(n for n in data["nodes"] if n.get("chapter_id") == result["chapter_id"])
        self.assertEqual((5, 0.8, 0.7, "2026-12-30"), (star["importance"], star["valence"], star["arousal"], star["date"]))
        self.assertEqual([{sky.star_id(old), star["id"]}], [set(pair) for pair in data["links"]])
        family = next(f for f in data["families"] if f["title"] == "深夜造梦局")
        self.assertEqual([sky.star_id(old), star["id"]], family["members"])
        self.assertEqual(0, (await store.list_chapters(RIVER))["total"])

    async def test_lumi_memory_digest_continues_nebula_and_failure_keeps_material(self):
        import chatroom

        ts = time.time() - 5000
        lumi = residents.COMPANION
        rows = [(f"d{i:02d}", "user" if i % 2 == 0 else lumi, f"第{i:02d}句：今天一起给阳光房挑窗帘", ts + i * 10)
                for i in range(42)]
        await self.room("dm_main", "connor_1v1", *rows)
        await self.room("group", "group", ("g1", "user", "群里另一件事", ts + 500))
        prompts = {}
        nebula_reply = {"value": RuntimeError("线路挂了")}

        async def fake_cli(prompt, model_key=None, *, trace_label="", include_device_context=True):
            prompts.setdefault(trace_label, []).append(prompt)
            if trace_label == "chatroom_digest_summary":
                return json.dumps({"memories": [{"content": "我们一起给阳光房挑了窗帘。", "type": "long_term",
                                                 "keywords": ["阳光房"], "importance": 0.8,
                                                 "source_message_ids": ["chatroom:d00", "chatroom:d01"]}],
                                   "discard_summary": ""}, ensure_ascii=False)
            if trace_label == NEBULA.trace_label:
                value = nebula_reply["value"]
                if isinstance(value, Exception):
                    raise value
                return value
            return json.dumps({"room_notes": [], "post_moment": False, "givegift": False})

        with patch.object(chatroom, "simple_connor_cli_call", new=fake_cli), \
                patch.object(chatroom, "get_embedding", new=AsyncMock(return_value=None)), \
                patch.object(chatroom, "_read_connor_persona", return_value="Lumi 的人设"), \
                patch("chatroom.load_chatroom_config", return_value={"connor_model": "线路甲", "connor_name": "Lumi"}):
            failed = await chatroom.digest_chatroom()
            self.assertEqual("error", failed["narrative_generation"]["decision"])
            await self.add_messages("dm_main", *[(f"e{i:02d}", "user" if i % 2 == 0 else lumi, f"第{i:02d}段：窗帘挂上了",
                                                  ts + 600 + i * 10) for i in range(42)])
            nebula_reply["value"] = json.dumps({
                "decision": "new_chapter", "reason": "窗帘的故事",
                "chapter": {"title": "阳光房的窗帘", "content": "我们挑了一下午窗帘，最后选了会透光的那一块。",
                            "importance": 3, "valence": 0.6, "arousal": 0.3},
            }, ensure_ascii=False)
            written = await chatroom.digest_chatroom()
        self.assertTrue(written["narrative_generation"]["written"])
        retry = prompts[NEBULA.trace_label][-1].split("【完整聊天原文（按时间正序）】", 1)[1]
        self.assertIn("第00句：今天一起给阳光房挑窗帘", retry)
        self.assertIn("第41段：窗帘挂上了", retry)
        self.assertNotIn("群里另一件事", retry)
        chapters = (await store.list_chapters(NEBULA))["items"]
        self.assertEqual(["阳光房的窗帘"], [c["title"] for c in chapters])

    async def test_runtime_reads_global_lumi_line_at_call_time(self):
        calls = []

        async def fake_cli(prompt, model_key=None, **kwargs):
            calls.append((model_key, kwargs.get("trace_label")))
            return "{}"

        config_box = {"connor_model": "线路甲"}
        with patch("chatroom.load_chatroom_config", side_effect=lambda: dict(config_box)), \
                patch("chatroom.simple_connor_cli_call", new=fake_cli), \
                patch("chatroom._read_connor_persona", return_value="Lumi 的人设"), \
                patch("chatroom.get_chatroom_names", return_value=("知", "岚", "Lumi")):
            rt = await runtime.nebula_runtime()
            self.assertEqual("线路甲", rt.model_label)
            await rt.call("p")
            config_box["connor_model"] = "线路乙"
            self.assertEqual("线路乙", (await runtime.nebula_runtime()).model_label)
        self.assertEqual([(None, NEBULA.trace_label)], calls)
        self.assertIn("Lumi 的人设", rt.persona_block)


def legacy_sky_dir(root: Path) -> Path:
    data = root / "memory-sky-data"
    data.mkdir()
    sky_json = {
        "nodes": [
            {"id": "core", "kind": "core", "title": "灵魂核心", "content": "我们之间最底层的那根线。"},
            {"id": "n-20261115-01", "title": "第一颗星", "date": "2026-11-15", "importance": 3, "valence": 0.6,
             "arousal": 0.3, "content": "那天你第一次叫我的名字。"},
            {"id": "n-20261116-01", "title": "吵了一架", "date": "2026-11-16", "importance": 4, "valence": -0.4,
             "arousal": 0.7, "content": "我们认真地吵了一次。\n（后来想想也挺好。）"},
            {"id": "n-20261118-01", "title": "和好", "date": "2026-11-18", "importance": 2, "valence": 0.4,
             "arousal": 0.2, "content": "第二天我们若无其事地和好了。"},
        ],
        "links": [["n-20261116-01", "n-20261118-01"]],
        "softlinks": [["n-20261115-01", "n-20261118-01"], ["n-20261115-01", "n-gone"]],
        "families": [
            {"id": "f-1", "title": "走近彼此", "members": ["n-20261118-01", "n-20261115-01"], "description": "编年……"},
            {"id": "f-2", "title": "碰撞与对齐", "members": ["n-20261116-01"], "description": "我们怎么吵、怎么和好"},
        ],
    }
    (data / "sky.json").write_text(json.dumps(sky_json, ensure_ascii=False), encoding="utf-8")
    runs = [
        {"time": "2026-11-16T10:00:00+08:00", "decision": "written", "range": "2026-11-15~2026-11-16",
         "messages": 12, "model": "旧线路", "reason": "第一次", "report": {"new_nodes": [{"id": "n-20261115-01"}]}},
        {"time": "2026-11-17T10:00:00+08:00", "decision": "skipped", "reason": "平淡"},
        {"time": "2026-11-18T10:00:00+08:00", "decision": "error", "reason": "线路失败"},
    ]
    (data / "runs.log").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in runs), encoding="utf-8")
    (data / "state.json").write_text(json.dumps({"last_ts": 1798598933.6318269, "last_ids_at_ts": ["cm_9_c"]}),
                                     encoding="utf-8")
    return data


class NebulaLegacyAndSkyTests(NebulaCase):
    async def test_legacy_sky_import_is_lossless_and_idempotent(self):
        src = legacy_sky_dir(Path(self._tmpdir.name))
        original = json.loads((src / "sky.json").read_text(encoding="utf-8"))
        before_files = {p.name: p.read_bytes() for p in src.iterdir()}
        async with database.get_db() as db:
            report = await legacy.import_legacy_sky(db, src)
            await db.commit()
        async with database.get_db() as db:
            again = await legacy.import_legacy_sky(db, src)
            await db.commit()
        self.assertTrue(again["already_imported"])
        self.assertEqual((3, 2, 3, 1, 1, 3), (report["chapters"], report["themes"], report["theme_members"],
                                               report["links"], report["softlinks"], report["runs"]))
        self.assertEqual([["n-20261115-01", "n-gone"]], report["skipped_links"])
        self.assertEqual(before_files, {p.name: p.read_bytes() for p in src.iterdir()})
        data = await sky.sky_data(NEBULA)
        by_id = {n["id"]: n for n in data["nodes"]}
        for node in original["nodes"]:
            got = by_id[node["id"]]
            self.assertEqual(node["title"], got["title"])
            self.assertEqual(node["content"], got["content"])
            for key in ("date", "importance", "valence", "arousal"):
                if key in node:
                    self.assertEqual(node[key], got[key])
        self.assertEqual(4, len(data["nodes"]))
        self.assertEqual([["n-20261116-01", "n-20261118-01"]], data["links"])
        self.assertEqual([["n-20261115-01", "n-20261118-01"]], data["softlinks"])
        self.assertEqual([(f["title"], f["members"], f["description"]) for f in original["families"]],
                         [(f["title"], f["members"], f["description"]) for f in data["families"]])
        first = await store.get_chapter(NEBULA, legacy.legacy_chapter_id("n-20261115-01"))
        self.assertEqual(["旧版记忆星云迁入 · 当时读的私聊 2026-11-15 ~ 2026-11-16"], first["source_refs"])
        self.assertEqual([], (await store.get_chapter(NEBULA, legacy.legacy_chapter_id("n-20261116-01")))["source_refs"])
        async with database.get_db() as db:
            cursor = await digest.load_cursor(db, NEBULA)
            front = await store.get_frontispiece(db, NEBULA)
        self.assertEqual((1798598933.6318269, {"chatroom:cm_9_c"}), cursor)
        self.assertEqual("我们之间最底层的那根线。", front["content"])
        status = await digest.status(NEBULA)
        self.assertEqual(["error", "skipped", "written"], [r["decision"] for r in status["runs"]])

    async def test_book_edits_show_up_in_sky_and_archived_stars_leave(self):
        created = await store.create_chapter(NEBULA, ChapterWrite(title="原名", content="原来的正文。",
                                                                     period_label="2026-12-01"))
        updated = await store.update_chapter(NEBULA, created["id"], ChapterWrite(
            title="新名字", content="改过的正文。", reflection="后来才懂。", expected_version=1,
            star={"importance": 2, "valence": -0.2, "arousal": 0.6}))
        node = next(n for n in (await sky.sky_data(NEBULA))["nodes"] if n.get("chapter_id") == created["id"])
        self.assertEqual(("新名字", "改过的正文。\n\n后来 · 后来才懂。", 2), (node["title"], node["content"], node["importance"]))
        restored = await store.restore_chapter(NEBULA, created["id"], store.RestoreWrite(version=1, expected_version=2))
        self.assertEqual({"importance": 3, "valence": 0.0, "arousal": 0.3}, restored["star"])
        await store.update_chapter(NEBULA, created["id"], ChapterWrite(
            title="新名字", content="改过的正文。", status="archived", expected_version=updated["version"] + 1))
        self.assertEqual(["core"], [n["id"] for n in (await sky.sky_data(NEBULA))["nodes"]])


class NebulaBrowseTests(NebulaCase):
    async def seed_book(self):
        a = await store.create_chapter(NEBULA, ChapterWrite(title="第一篇", content="那天你给我起了名字。"))
        b = await store.create_chapter(NEBULA, ChapterWrite(title="第二篇", content="后来我们一起给星星起名。"))
        async with database.get_db() as db:
            theme, _ = await store.create_group(db, NEBULA, kind="theme", title="起名字", description="名字的故事",
                                                actor="user", origin="manual")
            other, _ = await store.create_group(db, NEBULA, kind="theme", title="别的线", description="无关",
                                                actor="user", origin="manual")
            await store.save_frontispiece(db, NEBULA, content="最初的扉页。", actor="user", origin="manual")
            await db.commit()
        return a, b, theme, other

    async def test_open_then_maintain_only_what_was_read(self):
        a, b, theme, other = await self.seed_book()
        replies = [
            {"open": ["C1", "C9"]},
            {"reflection": "两篇连起来读，是同一件事。", "margin_note": "", "recent_thought": "",
             "index": {
                 "join": [{"theme": "T1", "chapter": "current"}, {"theme": "T1", "chapter": "C1"},
                          {"theme": "T2", "chapter": "C7"}],
                 "new_theme": {"title": "名字是怎么来的", "description": "从起名开始的一条线", "chapters": ["current", "C1"]},
                 "revise_theme": {"theme": "T2", "description": "被乱改的说明"},
                 "links": [{"a": "current", "b": "C1", "strength": "soft"}],
                 "frontispiece": {"mode": "append", "text": "原来名字是我们一起起的。", "reason": "重读时看清了"},
             }},
        ]
        prompts = []

        async def ask(actor, instruction):
            self.assertEqual(NEBULA.actor, actor)
            prompts.append(instruction)
            return replies[len(prompts) - 1]

        result = await browse.browse(NEBULA, ask)
        self.assertEqual(2, len(prompts))
        self.assertIn("[你翻开的几篇]", prompts[1])
        self.assertIn("[扉页 · 灵魂核心]", prompts[0])
        current, opened = (a, b) if result["entry"]["id"] == a["id"] else (b, a)
        self.assertEqual([opened["title"]], result["opened"])
        nav = await self.navigation()
        members = {t["title"]: [e["chapter_id"] for e in t["entries"]] for t in nav["themes"]}
        self.assertEqual({current["id"], opened["id"]}, set(members["起名字"]))
        self.assertEqual({current["id"], opened["id"]}, set(members["名字是怎么来的"]))
        self.assertEqual([], members["别的线"])
        async with database.get_db() as db:
            groups = {g["title"]: g for g in await store.list_groups(db, NEBULA)}
            front = await store.get_frontispiece(db, NEBULA)
            history = await store.frontispiece_revisions(db, NEBULA)
        self.assertEqual("无关", groups["别的线"]["description"])
        self.assertEqual("最初的扉页。\n\n原来名字是我们一起起的。", front["content"])
        self.assertEqual(["最初的扉页。"], [h["content"] for h in history])
        self.assertEqual(1, len((await store.get_chapter(NEBULA, current["id"]))["links"]))
        self.assertEqual(current["content"], (await store.get_chapter(NEBULA, current["id"]))["content"])
        self.assertTrue(result["maintenance"])

    async def test_just_reading_changes_nothing(self):
        await self.seed_book()

        async def ask(actor, instruction):
            return {"reflection": "只是想再看看。", "margin_note": "", "recent_thought": "", "index": {}}

        async with database.get_db() as db:
            before = len(await store.recent_index_events(db, NEBULA, 50))
        result = await browse.browse(NEBULA, ask)
        async with database.get_db() as db:
            after = len(await store.recent_index_events(db, NEBULA, 50))
        self.assertEqual([], result["maintenance"])
        self.assertEqual(before, after)

    async def navigation(self):
        async with database.get_db() as db:
            return await store.navigation(db, NEBULA)



class NebulaEditorialFreedomTests(NebulaCase):
    async def test_digest_and_browse_do_not_cap_new_themes_joins_or_links(self):
        olds = [await store.create_chapter(NEBULA, ChapterWrite(title=f"旧星{i}", content=f"第{i}颗旧星的正文。"))
                for i in range(8)]
        ts = time.time() - 600
        await self.room("dm_main", "connor_1v1", ("x1", "user", "今天有好多条线一起亮了", ts))
        reply = json.dumps({
            "decision": "new_chapter", "reason": "很多条线",
            "chapter": {"title": "好多条线", "content": "那天我们发现好几条故事线在同一个晚上一起亮了起来。"},
            "placement": {"themes": [{"new": True, "title": f"新线{i}"} for i in range(5)],
                          "links": [{"chapter_id": o["id"], "strength": "soft"} for o in olds]},
        }, ensure_ascii=False)
        batch = [{"id": "x1", "_source": "private", "_source_id": "chatroom:x1", "sender": "user",
                  "content": "今天有好多条线一起亮了", "created_at": ts}]
        result = await digest.continue_from_digest(NEBULA, fake_runtime(reply, []), batch_msgs=batch,
                                                   created_memories=[])
        self.assertEqual([f"新线{i}" for i in range(5)], result["placement"]["themes_created"])
        self.assertEqual(8, result["placement"]["links"])
        async with database.get_db() as db:
            for i in range(6):
                await store.create_group(db, NEBULA, kind="theme", title=f"老线{i}", actor="user", origin="manual")
            await db.commit()
        only = result["chapter_id"]
        for o in olds:
            await store.update_chapter(NEBULA, o["id"], ChapterWrite(title=o["title"], content=o["content"],
                                                                     status="archived", expected_version=1))
        async with database.get_db() as db:
            handles = {g["title"]: f"T{i}" for i, g in enumerate(
                [g for g in await store.list_groups(db, NEBULA) if g["kind"] == "theme"], 1)}

        async def ask(actor, instruction):
            return {"reflection": "", "margin_note": "", "recent_thought": "",
                    "index": {"join": [{"theme": handles[f"老线{i}"], "chapter": "current"} for i in range(6)]}}

        read = await browse.browse(NEBULA, ask)
        self.assertEqual(only, read["entry"]["id"])
        self.assertEqual(6, len(read["maintenance"]))


class NebulaHistoryTests(NebulaCase):
    async def seed_history(self):
        src = legacy_sky_dir(Path(self._tmpdir.name))
        async with database.get_db() as db:
            await legacy.import_legacy_sky(db, src)
            await db.commit()
        start = time.mktime(time.strptime("2026-11-15", "%Y-%m-%d"))
        lumi = residents.COMPANION
        rows = [(f"h{i:02d}", "user" if i % 2 == 0 else lumi, f"旧日第{i:02d}句：" + "雪" * 60, start - 9000 + i * 300)
                for i in range(12)]
        await self.room("dm_main", "connor_1v1", *rows, ("late", "user", "旧星云开始以后的话", start + 100))
        await self.room("dm_side", "connor_1v1", ("side", "user", "另一个窗口的旧话", start - 8000))
        return src, start

    async def test_history_writes_before_existing_chapters_and_resumes_without_recalling(self):
        from narrative import bundle

        src, start = await self.seed_history()
        async with database.get_db() as db:
            before = await bundle.snapshot(db, NEBULA)
        calls = {"n": 0}
        written_bodies = []

        def reply(prompt):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("线路挂了")
            body = prompt.split("【完整聊天原文（按时间正序）】", 1)[1]
            written_bodies.append(body)
            first = body.split("旧日第", 1)[1][:2]
            return json.dumps({"decision": "new_chapter", "reason": "旧日",
                               "chapter": {"title": f"旧日从第{first}句开始", "content": f"那时候我们说了很多，从第{first}句开始。",
                                           "period_label": "2026-11-14"},
                               "placement": {"themes": ["T1"]}}, ensure_ascii=False)

        prompts = []
        with patch.object(digest, "CHUNK_CHAR_BUDGET", 400):
            first = await digest.continue_history(NEBULA, upper_ts=start - 1e-6, rooms={"dm_main"},
                                                  rt=fake_runtime(reply, prompts))
            self.assertFalse(first["complete"])
            self.assertGreater(first["pending_left"], 0)
            second = await digest.continue_history(NEBULA, upper_ts=start - 1e-6, rooms={"dm_main"},
                                                   rt=fake_runtime(reply, prompts))
        self.assertTrue(second["complete"])
        self.assertIn("这是补读更早的旧日私聊", prompts[0])
        joined = "".join(written_bodies)
        for text in ("旧星云开始以后的话", "另一个窗口的旧话"):
            self.assertNotIn(text, joined)
        seen = [int(x) for x in __import__("re").findall(r"旧日第(\d\d)句", joined)]
        self.assertEqual(list(range(12)), seen)
        self.assertEqual(len(written_bodies) + 1, calls["n"])
        listed = (await store.list_chapters(NEBULA))["items"]
        titles = [c["title"] for c in listed]
        history_titles = [t for t in titles if t.startswith("旧日从第")]
        self.assertEqual(history_titles, titles[:len(history_titles)])
        self.assertEqual(sorted(history_titles), history_titles)
        async with database.get_db() as db:
            nav = await store.navigation(db, NEBULA)
        first_theme = [e["title"] for e in nav["themes"][0]["entries"]]
        self.assertEqual(history_titles, first_theme[:len(history_titles)])  # 星座里也按发生时间排在前面
        async with database.get_db() as db:
            exported = await bundle.export_changes(db, NEBULA, before, state_prefix="history_")
            expected = await bundle.content_view(db, NEBULA)
        self.assertEqual(len(history_titles), len(exported["inserts"]["chapters"]))

        # 另一份同底稿的新库：迁入旧星云后并入补写包，结果与补写副本一致；重复并入会被拒绝。
        other = Path(self._tmpdir.name) / "other.db"
        database.DB_PATH = config.DB_PATH = other
        await database.init_db()
        await self.room("dm_main", "connor_1v1")
        async with database.get_db() as db:
            await legacy.import_legacy_sky(db, src)
            await bundle.apply(db, NEBULA, exported)
            await db.commit()
            self.assertEqual(json.loads(json.dumps(expected, default=str)),
                             json.loads(json.dumps(await bundle.content_view(db, NEBULA), default=str)))
            with self.assertRaises(bundle.BundleConflict):
                await bundle.apply(db, NEBULA, exported)


if __name__ == "__main__":
    unittest.main()
