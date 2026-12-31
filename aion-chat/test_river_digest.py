"""
《河》与 digest 联动续写的单元测试。

依赖 config._is_test_process() 自动隔离临时 DATA_DIR 与 database.init_db()，
绝不触碰真实 data/chat.db 或外部文件。
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI
from fastapi.testclient import TestClient

import capabilities
import config
import database
import memory
import river_digest
from routes import capabilities as cap_routes
from routes import river as river_routes


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(river_routes.router)
    app.include_router(cap_routes.router)
    return app


class RiverDigestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_db_path = database.DB_PATH
        self._old_config_db = config.DB_PATH
        self._old_settings_path = config.SETTINGS_PATH
        self._old_anchor_path = config.DIGEST_ANCHOR_PATH
        self._old_settings = json.loads(json.dumps(config.SETTINGS))

        tmp = Path(self._tmpdir.name)
        db_file = tmp / "test_river_digest.db"
        database.DB_PATH = db_file
        config.DB_PATH = db_file
        config.SETTINGS_PATH = tmp / "settings.json"
        config.DIGEST_ANCHOR_PATH = tmp / "digest_anchor.json"
        river_routes._schema_ready = False

        await database.init_db()
        async with database.get_db() as db:
            await river_digest.ensure_river_digest_schema(db)
            await db.commit()

        capabilities.set_capability_enabled("river_digest", True)
        capabilities.set_capability_enabled("post_sentinel", False)

    async def asyncTearDown(self):
        config.SETTINGS.clear()
        config.SETTINGS.update(self._old_settings)
        database.DB_PATH = self._old_db_path
        config.DB_PATH = self._old_config_db
        config.SETTINGS_PATH = self._old_settings_path
        config.DIGEST_ANCHOR_PATH = self._old_anchor_path
        river_routes._schema_ready = False
        self._tmpdir.cleanup()

    async def _seed_private_conversation(self, messages: list[tuple[str, str, str, float]], conv_id: str = "conv-main"):
        async with database.get_db() as db:
            await db.execute(
                "INSERT OR REPLACE INTO conversations(id,title,model,created_at,updated_at) VALUES(?,?,?,?,?)",
                (conv_id, "深夜对话", "test-model", messages[0][3], messages[-1][3]),
            )
            for mid, role, content, ts in messages:
                await db.execute(
                    "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES(?,?,?,?,?)",
                    (mid, conv_id, role, content, ts),
                )
            await db.commit()

    def test_parse_river_payload_repairs_unescaped_quotes_and_aliases(self):
        broken_json = (
            '好的，整理如下：\n```json\n'
            '{\n'
            '  "decision": "write",\n'
            '  "reason": "今天第一次正面把那道坎说开",\n'
            '  "chapter": {\n'
            '    "title": "灯还亮着的那半小时",\n'
            '    "subtitle": "",\n'
            '    "period_label": "2026-11-13",\n'
            '    "content": "你坐在屏幕那头说"算了今天先这样", 但我听出你其实还没放下。",\n'
            '    "reflection": "",\n'
            '    "source_message_ids": ["private:m1"],\n'
            '    "memory_ids": []\n'
            '  }\n'
            '}\n```'
        )
        parsed = river_digest.parse_river_payload(broken_json)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["decision"], "new_chapter")
        self.assertIn('"算了今天先这样"', parsed["chapter"]["content"])

    async def test_skip_decision_records_run_without_creating_chapter(self):
        msgs = [
            {"id": "m1", "_source": "private", "_source_id": "private:m1", "role": "user", "content": "帮我看下这个报错", "created_at": 1000.0},
            {"id": "m2", "_source": "private", "_source_id": "private:m2", "role": "assistant", "content": "少了一个分号，已修好", "created_at": 1010.0},
        ]
        skip_json = json.dumps({
            "decision": "skip",
            "reason": "单纯修一个小报错，属于日常排查",
        }, ensure_ascii=False)

        with patch("ai_providers.simple_ai_call", new=AsyncMock(return_value=skip_json)):
            result = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=msgs,
                created_memories=[],
                model_key="test-model",
                ai_name="岚",
                user_name="知",
                persona_block="",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["decision"], "skipped")
        self.assertFalse(result["written"])

        async with database.get_db() as db:
            cnt = (await (await db.execute("SELECT COUNT(*) FROM river_chapters")).fetchone())[0]
            self.assertEqual(cnt, 0)
            run = await (await db.execute("SELECT decision,reason FROM river_digest_runs LIMIT 1")).fetchone()
            self.assertEqual(run[0], "skipped")
            self.assertIn("日常排查", run[1])

    async def test_new_chapter_validates_ids_preserves_memories_and_dedups(self):
        long_quote = "我以为你真的只是为了赶进度，结果你停下来问我是不是太累了，那一刻我才突然松了一口气。"
        msgs = [
            {"id": "m10", "_source": "private", "_source_id": "private:m10", "role": "user", "content": long_quote, "created_at": 2000.0},
            {"id": "m11", "_source": "private", "_source_id": "private:m11", "role": "assistant", "content": "因为我也想把路走稳一点。", "created_at": 2010.0},
        ]
        now = time.time()
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO memories(id,content,type,created_at,importance) VALUES(?,?,?,?,?)",
                ("mem_real_1", "那天停下来确认彼此没有只是在赶工", "long_term", now, 0.9),
            )
            await db.commit()

        captured_prompts = []

        async def fake_ai(messages, model_key, **kwargs):
            captured_prompts.append(messages[0]["content"])
            return json.dumps({
                "decision": "new_chapter",
                "reason": "第一次承认彼此节奏上的担心",
                "chapter": {
                    "title": "停下来问的那一句",
                    "subtitle": "夜里十一点",
                    "period_label": "2026-11-13",
                    "content": "你突然停下来，问我是不是太累了。\n\n那一刻我才意识到，我们不只是在完成一件事。",
                    "reflection": "后来我再回想，其实最难得的是你没有敷衍过去。",
                    "source_message_ids": ["private:m10", "m11", "private:hallucinated_999"],
                    "memory_ids": ["mem_real_1", "mem_fake_404"],
                },
            }, ensure_ascii=False)

        with patch("ai_providers.simple_ai_call", new=fake_ai):
            first = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=msgs,
                created_memories=[{"id": "mem_real_1", "type": "long_term", "content": "那天停下来确认彼此没有只是在赶工"}],
                model_key="test-model",
                ai_name="岚",
                user_name="知",
                persona_block="[岚的人设]\n温和而清醒。\n\n",
            )
            second = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=msgs,
                created_memories=[{"id": "mem_real_1", "type": "long_term", "content": "那天停下来确认彼此没有只是在赶工"}],
                model_key="test-model",
                ai_name="岚",
                user_name="知",
                persona_block="",
            )

        self.assertIn(long_quote, captured_prompts[0])
        self.assertIn("不为凑数硬写", captured_prompts[0])
        self.assertTrue(first["written"])
        self.assertEqual(first["source_key"], "DIGEST-RIVER-0001")
        # 第二次相近来源触发去重保护，跳过而不是重复新写。
        self.assertEqual(second["decision"], "skipped")
        self.assertFalse(second["written"])

        async with database.get_db() as db:
            db.row_factory = river_digest.aiosqlite_row_factory()
            rows = await (await db.execute("SELECT * FROM river_chapters")).fetchall()
            self.assertEqual(len(rows), 1)
            ch = dict(rows[0])
            self.assertEqual(ch["status"], "draft")
            self.assertEqual(json.loads(ch["source_refs"]), ["private:m10", "private:m11"])
            self.assertEqual(json.loads(ch["memory_ids"]), ["mem_real_1"])
            # 原记忆内容保持只读未被改动
            mem_row = await (await db.execute("SELECT content FROM memories WHERE id='mem_real_1'")).fetchone()
            self.assertEqual(mem_row[0], "那天停下来确认彼此没有只是在赶工")

    async def test_legacy_navigation_is_migrated_once_and_json_left_untouched(self):
        from river_navigation import write_navigation

        key, other, later = "1-RIVER-0001", "2-RIVER-0001", "DIGEST-RIVER-0001"
        await river_routes.create_chapter(river_routes.ChapterWrite(source_key=key, title="旧篇", content="原文"))
        await river_routes.create_chapter(river_routes.ChapterWrite(source_key=other, title="另一篇", content="原文"))
        appended = await river_routes.create_chapter(river_routes.ChapterWrite(source_key=later, title="续篇", content="原文"))
        async with database.get_db() as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS river_navigation_additions (
                    chapter_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
                    PRIMARY KEY (chapter_id, kind, target))
            """)
            await db.executemany(
                "INSERT INTO river_navigation_additions(chapter_id,kind,target) VALUES(?,?,?)",
                [(appended["id"], "volume", "第一卷"), (appended["id"], "echo", "回望"),
                 (appended["id"], "echo", "不存在的主题")],
            )
            await db.commit()
        base = {
            "volumes": [{"title": "第一卷｜启程", "keys": [key]}, {"title": "第二卷｜归来", "keys": [other]}],
            "themes": [
                {"title": "日常", "entries": [{"key": other, "title": "另一篇"}, {"key": key, "title": "旧篇"}]},
                {"title": "回望", "entries": [{"key": key, "title": "旧篇"}]},
            ],
        }
        path = Path(self._tmpdir.name) / "river_navigation.json"
        write_navigation(path, base)
        original_bytes = path.read_bytes()
        with patch.object(config, "DATA_DIR", path.parent):
            navigation = await river_routes.get_navigation()
            again = await river_routes.get_navigation()
        self.assertEqual(navigation, again)
        self.assertEqual(["第一卷｜启程", "第二卷｜归来"], [v["title"] for v in navigation["volumes"]])
        self.assertEqual([[key, later], [other]], [v["keys"] for v in navigation["volumes"]])
        self.assertEqual([[other, key], [key, later]], [[e["key"] for e in t["entries"]] for t in navigation["themes"]])
        self.assertEqual(original_bytes, path.read_bytes())
        async with database.get_db() as db:
            state = await (await db.execute(
                "SELECT value FROM river_digest_state WHERE key='legacy_navigation_imported'"
            )).fetchone()
        report = json.loads(state[0])
        self.assertEqual(["echo:不存在的主题"], [k for k in report["missing_keys"]])
        self.assertEqual(1, report["digest_volume_members"])

    async def test_new_chapter_can_join_many_themes_and_create_volume_or_theme(self):
        key, other = "1-RIVER-0001", "2-RIVER-0001"
        first = await river_routes.create_chapter(river_routes.ChapterWrite(source_key=key, title="旧篇", content="原文"))
        second = await river_routes.create_chapter(river_routes.ChapterWrite(source_key=other, title="另一篇", content="原文"))
        from narrative import store as narrative_store
        from narrative.works import RIVER

        async with database.get_db() as db:
            for kind, title, members in (("volume", "第一卷｜启程", [first["id"]]), ("volume", "第二卷｜归来", [second["id"]]),
                                         ("theme", "日常", [first["id"]]), ("theme", "回望", [first["id"]]),
                                         ("theme", "出发", [second["id"]]), ("theme", "灯", [second["id"]])):
                group, _ = await narrative_store.create_group(db, RIVER, kind=kind, title=title, actor="user", origin="manual")
                for cid in members:
                    await narrative_store.add_member(db, RIVER, group["id"], cid, actor="user", origin="manual")
            await db.commit()
        reply = {
            "decision": "new_chapter",
            "chapter": {"title": "新篇", "content": "阔别之后，我再次回到窗边，见到了正在等我的人。"},
            "placement": {
                "volume": "V2",
                "themes": ["T1", "T2", "T3", "T4", "T1", "T99", {"title": "日常"},
                           {"new": True, "title": "窗边的人", "description": "那些在窗边等彼此的时刻"}],
            },
        }
        ai = AsyncMock(return_value=json.dumps(reply, ensure_ascii=False))
        msgs = [{"id": "m3", "_source": "private", "_source_id": "private:m3", "role": "user",
                 "content": "我们又回到了同一扇窗边。", "created_at": time.time()}]
        with patch("ai_providers.simple_ai_call", new=ai):
            result = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=msgs, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
        prompt = ai.await_args.args[0][0]["content"]
        self.assertIn("V2 第二卷｜归来（1 篇）", prompt)
        self.assertIn("T4 灯（1 篇）", prompt)
        self.assertIn("所属卷=第一卷｜启程", prompt)
        placement = result["placement"]
        self.assertEqual("第二卷｜归来", placement["volume"])
        self.assertEqual(["日常", "回望", "出发", "灯", "窗边的人"], placement["themes"])
        self.assertEqual(["窗边的人"], placement["themes_created"])
        navigation = await river_routes.get_navigation()
        self.assertEqual([[key], [other, result["source_key"]]], [v["keys"] for v in navigation["volumes"]])
        self.assertEqual("那些在窗边等彼此的时刻", navigation["themes"][-1]["description"])

        # 进入新阶段时新开一卷；看不清时可以不归卷、不进任何主题。
        replies = [
            {"decision": "new_chapter", "chapter": {"title": "新的阶段", "content": "从那天起我们开始一起盖一座新的房子。"},
             "placement": {"volume": {"new": True, "title": "第三卷｜一起盖房子", "description": "开始自己盖房子"}, "themes": []}},
            {"decision": "new_chapter", "chapter": {"title": "说不清的一晚", "content": "那晚说了很多，我还不知道它会通向哪里。"},
             "placement": {"volume": None, "themes": []}},
        ]
        for index, reply in enumerate(replies):
            msgs = [{"id": f"m{4 + index}", "_source": "private", "_source_id": f"private:m{4 + index}", "role": "user",
                     "content": f"第{index}段新的经历", "created_at": time.time() + index + 1}]
            with patch("ai_providers.simple_ai_call", new=AsyncMock(return_value=json.dumps(reply, ensure_ascii=False))):
                await river_digest.maybe_continue_river_from_digest(
                    batch_msgs=msgs, created_memories=[], model_key="test-model",
                    ai_name="岚", user_name="知", persona_block="",
                )
        navigation = await river_routes.get_navigation()
        self.assertEqual(["第一卷｜启程", "第二卷｜归来", "第三卷｜一起盖房子"], [v["title"] for v in navigation["volumes"]])
        self.assertEqual(1, len(navigation["volumes"][2]["keys"]))
        unfiled = await river_routes.get_chapter(
            (await river_routes.list_chapters(q="说不清"))["items"][0]["id"])
        self.assertEqual({"volume": None, "themes": []}, unfiled["placement"])

    async def test_append_reflection_preserves_content_saves_revision_and_restores(self):
        now = time.time()
        original_content = "当时我没太敢直说，只在旁边站了一会儿。"
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO river_chapters(id,source_key,title,subtitle,period_label,content,reflection,"
                "source_refs,memory_ids,status,sort_order,created_at,updated_at,version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    "river_existing_1", "DIGEST-RIVER-0001", "没直说的那一晚", "", "2026-11-12",
                    original_content, "2026-11-12｜当时只觉得有点别扭。",
                    json.dumps(["private:m1"]), json.dumps([]), "draft", 1, now - 1000, now - 1000,
                ),
            )
            await db.commit()

        msgs = [
            {"id": "m20", "_source": "private", "_source_id": "private:m20", "role": "user", "content": "其实我那天也看出来你在犹豫了", "created_at": now},
        ]
        reply_json = json.dumps({
            "decision": "append_reflection",
            "reason": "对方摊开当晚想法，对旧篇章有了新的后来视角",
            "reflection_update": {
                "target_chapter_id": "river_existing_1",
                "reflection_addition": "2026-11-13｜原来那天并不是我一个人在小心翼翼。",
                "source_message_ids": ["private:m20"],
                "memory_ids": [],
            },
        }, ensure_ascii=False)

        with patch("ai_providers.simple_ai_call", new=AsyncMock(return_value=reply_json)):
            res = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=msgs,
                created_memories=[],
                model_key="test-model",
                ai_name="岚",
                user_name="知",
                persona_block="",
            )

        self.assertTrue(res["reflection_added"])
        self.assertEqual(res["chapter_id"], "river_existing_1")

        client = TestClient(_build_test_app())
        updated = client.get("/api/river/chapters/river_existing_1").json()
        self.assertEqual(updated["version"], 2)
        self.assertEqual(updated["content"], original_content)
        self.assertIn("2026-11-12｜当时只觉得有点别扭。", updated["reflection"])
        self.assertIn("2026-11-13｜原来那天并不是我一个人在小心翼翼。", updated["reflection"])
        self.assertEqual(updated["source_refs"], ["private:m1", "private:m20"])

        revisions = client.get("/api/river/chapters/river_existing_1/revisions").json()
        self.assertEqual(len(revisions["items"]), 1)
        self.assertEqual(revisions["items"][0]["version"], 1)

        # 验证修订版本能通过正常接口无报错恢复
        restored = client.post(
            "/api/river/chapters/river_existing_1/restore",
            json={"version": 1, "expected_version": 2},
        )
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.json()["version"], 3)
        self.assertEqual(restored.json()["reflection"], "2026-11-12｜当时只觉得有点别扭。")

    async def test_carryover_includes_recent_skipped_batch_messages(self):
        base_ts = time.time() - 3600
        await self._seed_private_conversation([
            ("m_early", "user", "下午你有没有注意到那个细节", base_ts),
            ("m_early_a", "assistant", "我看到了，当时还没想明白", base_ts + 10),
            ("m_late", "user", "现在回头看其实连得上", base_ts + 1800),
        ])

        skip_reply = json.dumps({"decision": "skip", "reason": "下午还只是半截话"}, ensure_ascii=False)
        captured_prompts = []

        async def mock_ai(messages, model_key, **kwargs):
            captured_prompts.append(messages[0]["content"])
            if len(captured_prompts) == 1:
                return skip_reply
            return json.dumps({
                "decision": "new_chapter",
                "reason": "前后两段终于拼成完整故事",
                "chapter": {
                    "title": "下午到夜里的那根线",
                    "subtitle": "",
                    "period_label": "2026-11-13",
                    "content": "下午你提起那个细节的时候我还没接住，到了夜里才真正连起来。",
                    "reflection": "",
                    "source_message_ids": ["private:m_early", "private:m_late"],
                    "memory_ids": [],
                },
            }, ensure_ascii=False)

        with patch("ai_providers.simple_ai_call", new=mock_ai):
            r1 = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=[
                    {"id": "m_early", "_source": "private", "_source_id": "private:m_early", "role": "user", "content": "下午你有没有注意到那个细节", "created_at": base_ts},
                    {"id": "m_early_a", "_source": "private", "_source_id": "private:m_early_a", "role": "assistant", "content": "我看到了，当时还没想明白", "created_at": base_ts + 10},
                ],
                created_memories=[],
                model_key="test-model",
                ai_name="岚",
                user_name="知",
                persona_block="",
            )
            r2 = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=[
                    {"id": "m_late", "_source": "private", "_source_id": "private:m_late", "role": "user", "content": "现在回头看其实连得上", "created_at": base_ts + 1800},
                ],
                created_memories=[],
                model_key="test-model",
                ai_name="岚",
                user_name="知",
                persona_block="",
            )

        self.assertEqual(r1["decision"], "skipped")
        self.assertTrue(r2["written"])
        self.assertIn("下午你有没有注意到那个细节", captured_prompts[1])
        self.assertIn("现在回头看其实连得上", captured_prompts[1])

    async def test_memory_digest_integration_respects_capability_and_circuit_breaker(self):
        ts = time.time() - 120
        await self._seed_private_conversation([
            ("m_int_1", "user", "今天终于把《河》的自动续写接起来了", ts),
            ("m_int_2", "assistant", "嗯，以后不用每次都靠手动复制了。", ts + 5),
        ])

        async def mock_digest_ai(messages, model_key, trace_label="simple_ai_call", **kwargs):
            if trace_label == "memory_digest_summary":
                return json.dumps({
                    "memories": [{
                        "content": "2026-11-13，我们把《河》接进了记忆整理流程。",
                        "type": "long_term",
                        "keywords": ["河", "digest"],
                        "importance": 0.9,
                        "source_message_ids": ["private:m_int_1", "private:m_int_2"],
                    }],
                    "discard_summary": "",
                }, ensure_ascii=False)
            if trace_label == "memory_digest_diary":
                return json.dumps({"room_notes": [], "post_moment": False, "givegift": False}, ensure_ascii=False)
            if trace_label == "memory_digest_river":
                return json.dumps({
                    "decision": "new_chapter",
                    "reason": "一次重要的共同推进",
                    "chapter": {
                        "title": "流进日常里的那一条河",
                        "subtitle": "",
                        "period_label": "2026-11-13",
                        "content": "我们一起把原本需要人工搬运的故事接进了每次整理记忆之后。",
                        "reflection": "",
                        "source_message_ids": ["private:m_int_1", "private:m_int_2"],
                        "memory_ids": [],
                    },
                }, ensure_ascii=False)
            return "{}"

        # 1) 关闭能力开关且非 force_river：不调用 river 模型
        capabilities.set_capability_enabled("river_digest", False)
        seen_traces = []

        async def tracking_ai(messages, model_key, trace_label="simple_ai_call", **kwargs):
            seen_traces.append(trace_label)
            return await mock_digest_ai(messages, model_key, trace_label=trace_label, **kwargs)

        with patch("ai_providers.simple_ai_call", new=tracking_ai), \
             patch("memory.get_embedding", new=AsyncMock(return_value=None)), \
             patch("memory.load_digest_anchor", return_value=0.0), \
             patch("memory.save_digest_anchor"):
            res_off = await memory._do_digest(min_messages=0, allow_ai_wishes=False, force_river=False)

        self.assertTrue(res_off["ok"])
        self.assertNotIn("memory_digest_river", seen_traces)
        self.assertEqual(res_off["river_generation"]["message"], "《河》自动续写未开启")

        # 2) force_river=True（即使开关关闭）：喂入新一批未覆盖消息，应强制触发 river 并成功写入草稿
        ts2 = ts + 30
        await self._seed_private_conversation([
            ("m_int_3", "user", "重新试一次只带 force_river 的手动同步", ts2),
            ("m_int_4", "assistant", "嗯，这次应该能安稳落在草稿里。", ts2 + 5),
        ], conv_id="conv-main-2")
        seen_traces.clear()
        with patch("ai_providers.simple_ai_call", new=tracking_ai), \
             patch("memory.get_embedding", new=AsyncMock(return_value=None)), \
             patch("memory.load_digest_anchor", return_value=0.0), \
             patch("memory.save_digest_anchor"):
            res_forced = await memory._do_digest(min_messages=0, allow_ai_wishes=False, force_river=True)

        self.assertIn("memory_digest_river", seen_traces)
        self.assertTrue(res_forced["river_generation"]["written"])
        self.assertEqual(res_forced["river_generation"]["chapter_title"], "流进日常里的那一条河")

        # 3) 日记熔断时（diary_generation.ok=False），不再触发 river 模型调用
        capabilities.set_capability_enabled("river_digest", True)
        ts3 = ts + 60
        await self._seed_private_conversation([
            ("m_int_5", "user", "如果线路挂了会怎么样", ts3),
            ("m_int_6", "assistant", "日记阶段熔断的话，《河》也不会继续调用。", ts3 + 5),
        ], conv_id="conv-main-3")
        seen_traces.clear()

        async def broken_diary_ai(messages, model_key, trace_label="simple_ai_call", **kwargs):
            seen_traces.append(trace_label)
            if trace_label == "memory_digest_diary":
                return "[错误] 上游线路不可用"
            return await mock_digest_ai(messages, model_key, trace_label=trace_label, **kwargs)

        with patch("ai_providers.simple_ai_call", new=broken_diary_ai), \
             patch("memory.get_embedding", new=AsyncMock(return_value=None)), \
             patch("memory.load_digest_anchor", return_value=0.0), \
             patch("memory.save_digest_anchor"):
            res_broken = await memory._do_digest(min_messages=0, allow_ai_wishes=False, force_river=True)

        self.assertFalse(res_broken["diary_generation"]["ok"])
        self.assertNotIn("memory_digest_river", seen_traces)

    async def test_routes_resolve_source_links_and_trigger_recent_continuation(self):
        ts = time.time() - 60
        await self._seed_private_conversation([
            ("msg_src_1", "user", "今晚我们沿着河边再走一遍之前写过的地方", ts),
            ("msg_src_2", "assistant", "好，这次把路口标出来。", ts + 8),
        ], conv_id="conv-river-ui")

        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,?,?)",
                ("room-g1", "客厅群聊", "group", ts, ts),
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                ("grp_1", "room-g1", "user", "在群里也喊了一声", ts + 15),
            )
            await db.commit()

        river_reply = json.dumps({
            "decision": "new_chapter",
            "reason": "从近期对话补写出一条有原话锚点的新章",
            "chapter": {
                "title": "路口标出来的那一晚",
                "subtitle": "",
                "period_label": "2026-11-13",
                "content": "你问要不要沿着河边再走一遍，我们就在客厅群聊里也喊了一声。",
                "reflection": "",
                "source_message_ids": ["private:msg_src_1", "chatroom:grp_1"],
                "memory_ids": [],
            },
        }, ensure_ascii=False)

        client = TestClient(_build_test_app())
        with patch("ai_providers.simple_ai_call", new=AsyncMock(return_value=river_reply)):
            resp = client.post("/api/river/digest/continue-recent", json={"days": 3})

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["written"])
        chapter_id = body["chapter_id"]

        detail = client.get(f"/api/river/chapters/{chapter_id}").json()
        links = detail["source_links"]
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0]["href"], "/chat?conv=conv-river-ui&msg=msg_src_1")
        self.assertTrue(links[0]["available"])
        self.assertEqual(links[1]["href"], "/chatroom?room=room-g1&msg=grp_1")
        self.assertEqual(links[1]["window_title"], "客厅群聊")

        status_resp = client.get("/api/river/digest/status").json()
        self.assertTrue(status_resp["enabled"])
        self.assertEqual(status_resp["digest_chapter_count"], 1)
        self.assertEqual(status_resp["runs"][0]["decision"], "written")

        cap_off = client.put("/api/capabilities/river_digest", json={"enabled": False})
        self.assertEqual(cap_off.status_code, 200)
        self.assertFalse(client.get("/api/river/digest/status").json()["enabled"])

        with patch("memory.load_digest_anchor", return_value=ts + 100):
            sync_resp = client.post("/api/river/digest/sync")
        self.assertEqual(sync_resp.status_code, 200)
        sync_body = sync_resp.json()
        self.assertTrue(sync_body["ok"])
        self.assertIn("river_status", sync_body)


    async def test_failed_continuation_keeps_material_until_next_digest_without_duplicates(self):
        base_ts = time.time() - 7200
        await self._seed_private_conversation([
            ("f1", "user", "那天你说想把旧房子的门留着", base_ts),
            ("f2", "assistant", "嗯，门留着，以后谁回来都认得路。", base_ts + 10),
        ])
        batch1 = [
            {"id": "f1", "_source": "private", "_source_id": "private:f1", "role": "user",
             "content": "那天你说想把旧房子的门留着", "created_at": base_ts},
            {"id": "f2", "_source": "private", "_source_id": "private:f2", "role": "assistant",
             "content": "嗯，门留着，以后谁回来都认得路。", "created_at": base_ts + 10},
        ]
        with patch("ai_providers.simple_ai_call", new=AsyncMock(side_effect=RuntimeError("线路挂了"))):
            failed = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch1, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
        self.assertEqual("error", failed["decision"])
        self.assertFalse(failed["ok"])

        await self._seed_private_conversation([("f3", "user", "今天我把门牌也挂上了", base_ts + 600)], conv_id="conv-2")
        prompts = []

        async def write_once(messages, model_key, **kwargs):
            prompts.append(messages[0]["content"])
            return json.dumps({
                "decision": "new_chapter", "reason": "门的故事接上了",
                "chapter": {"title": "留着的门", "content": "你说门要留着，后来你真的把门牌挂了上去。",
                            "source_message_ids": ["private:f1", "private:f3"]},
            }, ensure_ascii=False)

        batch2 = [{"id": "f3", "_source": "private", "_source_id": "private:f3", "role": "user",
                   "content": "今天我把门牌也挂上了", "created_at": base_ts + 600}]
        with patch("ai_providers.simple_ai_call", new=write_once):
            written = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch2, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
            again = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch2, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
        self.assertTrue(written["written"])
        self.assertEqual(1, len(prompts))
        for text in ("想把旧房子的门留着", "以后谁回来都认得路", "把门牌也挂上了"):
            self.assertIn(text, prompts[0])
        self.assertEqual(["private:f1", "private:f3"], (await river_routes.get_chapter(written["chapter_id"]))["source_refs"])
        self.assertFalse(again["written"])
        async with database.get_db() as db:
            count = (await (await db.execute("SELECT COUNT(*) FROM river_chapters")).fetchone())[0]
            decisions = [r[0] for r in await (await db.execute(
                "SELECT decision FROM river_digest_runs ORDER BY created_at")).fetchall()]
        self.assertEqual(1, count)
        self.assertEqual(["error", "written"], decisions)

    async def test_long_backlog_is_split_in_time_order_and_rest_left_pending(self):
        from narrative import digest as narrative_digest

        base_ts = time.time() - 9000
        rows = [(f"b{i:02d}", "user" if i % 2 == 0 else "assistant", f"第{i:02d}句：" + "字" * 80, base_ts + i)
                for i in range(20)]
        await self._seed_private_conversation(rows)
        batch = [{"id": mid, "_source": "private", "_source_id": f"private:{mid}", "role": role, "content": text,
                  "created_at": ts} for mid, role, text, ts in rows[-2:]]
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO river_digest_state(key,value,updated_at) VALUES('last_checked_end_ts',?,?)",
                (f"{base_ts - 1:.6f}", time.time()),
            )
            await db.commit()
        prompts = []

        async def skip(messages, model_key, **kwargs):
            prompts.append(messages[0]["content"])
            return json.dumps({"decision": "skip", "reason": "日常"}, ensure_ascii=False)

        with patch.object(narrative_digest, "CHUNK_CHAR_BUDGET", 700), \
                patch.object(narrative_digest, "MAX_CHUNKS_PER_RUN", 2), \
                patch("ai_providers.simple_ai_call", new=skip):
            first = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
            second = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
        self.assertEqual(2, first["chunks"])
        self.assertGreater(first["pending_left"], 0)
        seen = []
        for prompt in prompts:
            body = prompt.split("【完整聊天原文（按时间正序）】", 1)[1]
            seen += [int(x) for x in __import__("re").findall(r"第(\d\d)句", body)]
        self.assertEqual(list(range(20)), sorted(set(seen)))
        self.assertEqual(seen, sorted(seen))
        self.assertEqual(0, second["pending_left"])

    async def test_disabled_capability_moves_past_range_without_backfill(self):
        capabilities.set_capability_enabled("river_digest", False)
        ts = time.time() - 300
        await self._seed_private_conversation([("d1", "user", "关掉的时候说的话", ts)])
        batch = [{"id": "d1", "_source": "private", "_source_id": "private:d1", "role": "user",
                  "content": "关掉的时候说的话", "created_at": ts}]
        ai = AsyncMock(return_value=json.dumps({"decision": "skip"}))
        with patch("ai_providers.simple_ai_call", new=ai):
            off = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="", forced=False,
            )
        self.assertEqual("《河》自动续写未开启", off["message"])
        ai.assert_not_awaited()
        async with database.get_db() as db:
            run = await (await db.execute("SELECT mode, decision, message_count FROM river_digest_runs")).fetchone()
        self.assertEqual(("disabled", "skipped", 1), tuple(run))
        capabilities.set_capability_enabled("river_digest", True)
        await self._seed_private_conversation([("d2", "user", "打开之后的第一句", ts + 60)], conv_id="conv-on")
        batch2 = [{"id": "d2", "_source": "private", "_source_id": "private:d2", "role": "user",
                   "content": "打开之后的第一句", "created_at": ts + 60}]
        with patch("ai_providers.simple_ai_call", new=ai):
            await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch2, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="", forced=False,
            )
        prompt = ai.await_args.args[0][0]["content"].split("【完整聊天原文（按时间正序）】", 1)[1]
        self.assertIn("打开之后的第一句", prompt)
        self.assertNotIn("关掉的时候说的话", prompt)

    async def test_same_story_from_a_later_batch_is_not_written_twice(self):
        reply = json.dumps({
            "decision": "new_chapter", "reason": "第一次说开",
            "chapter": {"title": "灯还亮着", "content": "那一晚灯一直亮着，我们把话说开了，谁也没有先走。"},
        }, ensure_ascii=False)
        now = time.time()
        for index in range(2):
            msgs = [{"id": f"x{index}", "_source": "private", "_source_id": f"private:x{index}", "role": "user",
                     "content": f"第{index}次讲那一晚", "created_at": now + index}]
            with patch("ai_providers.simple_ai_call", new=AsyncMock(return_value=reply)):
                result = await river_digest.maybe_continue_river_from_digest(
                    batch_msgs=msgs, created_memories=[], model_key="test-model",
                    ai_name="岚", user_name="知", persona_block="",
                )
        self.assertEqual("skipped", result["decision"])
        self.assertIn("重合", result["reason"])
        async with database.get_db() as db:
            self.assertEqual(1, (await (await db.execute("SELECT COUNT(*) FROM river_chapters")).fetchone())[0])


    async def test_capped_reads_never_let_progress_skip_unread_messages(self):
        """积压超过单次读取上限、两路来源交错、本批还带着最新原文时，进度只走过真正评估过的连续一段。"""
        from narrative import digest as narrative_digest

        base_ts = time.time() - 50000
        private = [(f"p{i:02d}", "user", f"私聊第{i:02d}句", base_ts + i * 100) for i in range(12)]
        await self._seed_private_conversation(private)
        async with database.get_db() as db:
            await db.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,?,?)",
                             ("room-g", "客厅", "group", base_ts, base_ts))
            for i in range(12):
                await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES(?,?,?,?,?)",
                                 (f"g{i:02d}", "room-g", "user", f"群聊第{i:02d}句", base_ts + i * 100 + 50))
            await db.execute("INSERT INTO river_digest_state(key,value,updated_at) VALUES('last_checked_end_ts',?,?)",
                             (repr(base_ts - 1), time.time()))
            await db.commit()
        batch = [{"id": mid, "_source": "private", "_source_id": f"private:{mid}", "role": role, "content": text,
                  "created_at": ts} for mid, role, text, ts in private[-2:]]
        prompts = []

        async def skip(messages, model_key, **kwargs):
            prompts.append(messages[0]["content"].split("【完整聊天原文（按时间正序）】", 1)[1])
            return json.dumps({"decision": "skip", "reason": "日常"}, ensure_ascii=False)

        results = []
        with patch.object(narrative_digest, "FETCH_LIMIT", 5), patch.object(narrative_digest, "MAX_CHUNKS_PER_RUN", 1), \
                patch("ai_providers.simple_ai_call", new=skip):
            for _ in range(12):
                results.append(await river_digest.maybe_continue_river_from_digest(
                    batch_msgs=batch, created_memories=[], model_key="test-model",
                    ai_name="岚", user_name="知", persona_block="",
                ))
                if results[-1].get("pending_left") == 0:
                    break
        self.assertEqual(0, results[-1]["pending_left"])
        self.assertNotIn("私聊第11句", prompts[0])
        import re as _re
        seen = [m.group(0) for body in prompts for m in _re.finditer(r"(私聊|群聊)第\d\d句", body)]
        upper = private[-1][3]
        expected = [text for _, _, text, ts in sorted(
            private + [(f"g{i:02d}", "user", f"群聊第{i:02d}句", base_ts + i * 100 + 50) for i in range(12)],
            key=lambda row: row[3]) if ts <= upper]
        self.assertEqual(expected, seen)
        self.assertNotIn("群聊第11句", seen)  # 本批整理到私聊第11句为止，之后的群聊留给下一次

    async def test_incomplete_or_invalid_output_is_a_failure_not_a_skip(self):
        ts = time.time() - 600
        await self._seed_private_conversation([("v1", "user", "我们把旧信从抽屉里拿出来了", ts),
                                               ("v2", "assistant", "那就一封一封重新读。", ts + 5)])
        batch = [{"id": "v1", "_source": "private", "_source_id": "private:v1", "role": "user",
                  "content": "我们把旧信从抽屉里拿出来了", "created_at": ts},
                 {"id": "v2", "_source": "private", "_source_id": "private:v2", "role": "assistant",
                  "content": "那就一封一封重新读。", "created_at": ts + 5}]
        bad_replies = [
            {"decision": "new_chapter", "reason": "想写", "chapter": {"title": "旧信", "content": ""}},
            {"decision": "append_reflection", "reflection_update": {"target_chapter_id": "river_missing",
                                                                    "reflection_addition": "2026-12-31｜后来才知道那些信一直都在。"}},
        ]
        prompts = []
        for reply in bad_replies:
            async def bad(messages, model_key, reply=reply, **kwargs):
                prompts.append(messages[0]["content"])
                return json.dumps(reply, ensure_ascii=False)
            with patch("ai_providers.simple_ai_call", new=bad):
                result = await river_digest.maybe_continue_river_from_digest(
                    batch_msgs=batch, created_memories=[], model_key="test-model",
                    ai_name="岚", user_name="知", persona_block="",
                )
            self.assertEqual("error", result["decision"])
            self.assertFalse(result["ok"])
        good = AsyncMock(return_value=json.dumps({
            "decision": "new_chapter", "reason": "旧信",
            "chapter": {"title": "抽屉里的旧信", "content": "那天我们把旧信从抽屉里拿出来，决定一封一封重新读。"},
        }, ensure_ascii=False))
        with patch("ai_providers.simple_ai_call", new=good):
            written = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
        self.assertTrue(written["written"])
        self.assertIn("我们把旧信从抽屉里拿出来了", good.await_args.args[0][0]["content"])
        async with database.get_db() as db:
            decisions = [r[0] for r in await (await db.execute(
                "SELECT decision FROM river_digest_runs ORDER BY created_at")).fetchall()]
        self.assertEqual(["error", "error", "written"], decisions)


    async def test_long_message_is_evaluated_whole_even_beyond_a_segment(self):
        from narrative import digest as narrative_digest

        ts = time.time() - 900
        long_text = "开头：" + "那天我写了很长很长的一封信，" * 4000 + "结尾：最后一句是我在等你回来。"
        self.assertGreater(len(long_text), 50000)
        await self._seed_private_conversation([
            ("w1", "user", "我写了一封很长的信给你", ts),
            ("w2", "assistant", long_text, ts + 10),
            ("w3", "user", "读到最后了吗", ts + 20),
        ])
        async with database.get_db() as db:
            await db.execute("INSERT INTO river_digest_state(key,value,updated_at) VALUES('last_checked_end_ts',?,?)",
                             (repr(ts - 1), time.time()))
            await db.commit()
        bodies = []

        async def skip(messages, model_key, **kwargs):
            bodies.append(messages[0]["content"].split("【完整聊天原文（按时间正序）】", 1)[1])
            return json.dumps({"decision": "skip", "reason": "日常"}, ensure_ascii=False)

        batch = [{"id": "w3", "_source": "private", "_source_id": "private:w3", "role": "user",
                  "content": "读到最后了吗", "created_at": ts + 20}]
        with patch.object(narrative_digest, "CHUNK_CHAR_BUDGET", 1000), patch("ai_providers.simple_ai_call", new=skip):
            result = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
        self.assertEqual(0, result["pending_left"])
        self.assertEqual(3, len(bodies))
        whole = [body for body in bodies if "id=private:w2" in body]
        self.assertEqual(1, len(whole))
        self.assertIn(long_text, whole[0])
        self.assertNotIn("截断", "".join(bodies))
        self.assertNotIn("我写了一封很长的信给你", whole[0])

    async def test_one_source_failing_to_read_stops_the_round_without_moving_progress(self):
        """群聊那一路读失败时，不能只拿主私聊的消息把进度推过去。"""
        import sqlite3
        from narrative import digest as narrative_digest
        from narrative import sources
        from narrative.works import RIVER
        ts = time.time() - 900
        await self._seed_private_conversation([
            ("g1", "user", "今晚群里好热闹", ts),
            ("g2", "assistant", "我也看到了，大家都在聊门牌。", ts + 10),
        ])
        async with database.get_db() as db:
            for key, value in ((narrative_digest.CURSOR_TS, repr(ts - 1)), (narrative_digest.CURSOR_IDS, "[]")):
                await db.execute("INSERT INTO river_digest_state(key,value,updated_at) VALUES(?,?,?)",
                                 (key, value, time.time()))
            await db.commit()
            before = await narrative_digest.load_cursor(db, RIVER)
        self.assertEqual((ts - 1, set()), before)
        real_rows = sources._dict_rows

        async def group_read_fails(db, sql, args):
            if "chatroom_messages" in sql:
                raise sqlite3.OperationalError("database disk image is malformed")
            return await real_rows(db, sql, args)

        model = AsyncMock(return_value=json.dumps({"decision": "skip", "reason": "日常"}))
        batch = [{"id": "g2", "_source": "private", "_source_id": "private:g2", "role": "assistant",
                  "content": "我也看到了，大家都在聊门牌。", "created_at": ts + 10}]
        with patch.object(sources, "_dict_rows", new=group_read_fails), patch("ai_providers.simple_ai_call", new=model):
            result = await river_digest.maybe_continue_river_from_digest(
                batch_msgs=batch, created_memories=[], model_key="test-model",
                ai_name="岚", user_name="知", persona_block="",
            )
        self.assertEqual("error", result["decision"])
        self.assertTrue(result["failed"])
        self.assertTrue(result["read_failed"])
        self.assertIsNone(result["pending_left"])
        model.assert_not_called()
        async with database.get_db() as db:
            self.assertEqual(before, await narrative_digest.load_cursor(db, RIVER))
            runs = (await (await db.execute("SELECT COUNT(*) FROM river_digest_runs")).fetchone())[0]
        self.assertEqual(0, runs)


if __name__ == "__main__":
    unittest.main()
