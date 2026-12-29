"""「寄往以后」AionsHome 真实调用链隔离与集成回归测试。

验证：
1. 真实 private_model_call() + stream_ai() 链路：写信内容 0 写入 system_logs.db、chat.db 与 persona_lab_* 表；
2. 复用 chat_branching（7d662a9）：注册 target_type="future_letter" 适配器 + 跨月份分层均匀随机抽样；
3. 正式聊天 [FUTURE_LETTER_REQUEST:...] 零正文泄露桥接（私聊与聊天室对称）；
4. FastAPI 路由端到端：423 拆封门禁、列表零正文、本机回环/Origin 保护；
5. 备份与恢复白名单同步登记校验。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

# 在 import 任何业务模块前隔离数据目录，绝不碰真实 aion-chat/data
_TMP_DIR = tempfile.TemporaryDirectory()
_TMP_PATH = Path(_TMP_DIR.name)
os.environ.setdefault("AIONSHOME_DATA_DIR", str(_TMP_PATH))
os.environ["AIONSHOME_LIFE_DIARY_ROOT"] = str(_TMP_PATH / "life_diary")

import backup_service
import config
import database
import system_logs
from chat_branching import create_chat_branch, list_branch_targets
from database import get_db, init_db
from future_letters.aionshome_adapter import (
    get_host,
    get_store,
    process_formal_chat_letter_requests,
)
from future_letters.campaign import WritingCampaignManager
from scripts import restore_backup


class TestFutureLettersAionsHomeIntegration(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # 严格断言隔离目录（AGENTS.md 硬规则：绝不指向仓库真实 aion-chat/data）
        live_repo_data = (Path(__file__).resolve().parent / "data").resolve()
        expected_dir = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
        assert Path(config.DATA_DIR).resolve() == expected_dir
        assert Path(config.DATA_DIR).resolve() != live_repo_data
        assert Path(config.DB_PATH).resolve().is_relative_to(expected_dir)
        assert Path(database.DB_PATH).resolve().is_relative_to(expected_dir)

    async def asyncSetUp(self) -> None:
        await init_db()

    async def test_daybook_only_life_files_for_original_actors(self):
        import life_diary
        host = get_host()
        with tempfile.TemporaryDirectory() as tmp, patch.object(life_diary, "diary_root", return_value=Path(tmp)/"life"):
            for name, value in (("life", "生活样本"), ("life-事务", "事务样本")):
                path = Path(tmp)/name/"2024-02"/"2024-02-29.md"
                path.parent.mkdir(parents=True)
                path.write_text(value, "utf8")
            for actor in ("aion", "connor"):
                read = await host.explore_readonly_tool(actor, "read_life_diary", {"date":"2024-02-29"})
                self.assertEqual(read["content"], "生活样本")
                invalid = await host.explore_readonly_tool(actor, "read_life_diary", {"date":"2025-02-29"})
                self.assertFalse(invalid["ok"])
            for tool in ("read_life_diary", "list_life_diary_dates"):
                denied = await host.explore_readonly_tool("new-resident", tool, {"date":"2024-02-29"})
                self.assertFalse(denied["ok"])

    def test_backup_and_restore_whitelists_include_future_letters(self):
        self.assertIn("future_letters.db", backup_service.EXTRA_DBS)
        self.assertIn("future_letters_attachments", backup_service.EXTRA_DIRS)
        self.assertIn("future_letters.db", restore_backup._DB_FILENAMES)

    async def test_real_stream_ai_private_isolation_zero_system_log_and_zero_chat_db_leak(self):
        secret_body = "ULTRA_SECRET_FUTURE_LETTER_BODY_88421"
        observed: list[dict] = []

        async def _fake_call_vertex(messages, model, meta, temperature=None, max_tokens=None, **kwargs):
            observed.append({
                "in_private": system_logs.is_private_model_call(),
                "ephemeral": meta.get("_ephemeral_session"),
                "sandbox_no_tools": meta.get("_sandbox_no_tools"),
                "model_key": meta.get("_model_key"),
            })
            yield json.dumps({
                "action": "seal_letter",
                "letter": {
                    "recipient_id": "user",
                    "title": "私密链路校验信",
                    "body": secret_body,
                    "unlock_mode": "scheduled",
                    "unlock_at": "2029-01-01",
                },
                "continue": False,
            }, ensure_ascii=False)

        fake_models = {
            "test-locked-vertex": {
                "name": "Test Locked Vertex",
                "provider": "vertex",
                "model": "gemini-test-locked",
                "vision": False,
            }
        }
        with patch.dict(config.MODELS, fake_models, clear=False), \
             patch("ai_providers.MODELS", config.MODELS), \
             patch("persona_lab_core.MODELS", config.MODELS), \
             patch("ai_providers.call_vertex", side_effect=_fake_call_vertex):
            host = get_host()
            store = get_store()
            mgr = WritingCampaignManager(store, host)
            camp = mgr.create_campaign(
                title="真实隔离验证",
                actor_id="aion",
                locked_model_key="test-locked-vertex",
                explicit_opportunities=[{"writing_mode": "quiet_solitude"}],
            )
            done = await mgr.run_campaign_inline(camp["id"])

        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["letters_sealed"], 1)
        self.assertEqual(len(observed), 1)
        self.assertTrue(observed[0]["in_private"])
        self.assertTrue(observed[0]["ephemeral"])
        self.assertTrue(observed[0]["sandbox_no_tools"])
        self.assertEqual(observed[0]["model_key"], "test-locked-vertex")

        # 确认 system_logs.db 中没有任何本次私密写信内容
        log_db = Path(system_logs.LOG_DB_PATH)
        if log_db.exists():
            con = sqlite3.connect(str(log_db))
            try:
                rows = con.execute("SELECT prompt_messages, output_text FROM logs").fetchall()
                blob = json.dumps(rows, ensure_ascii=False)
                self.assertNotIn(secret_body, blob)
            finally:
                con.close()

        # 确认 chat.db 的正式聊天表与记忆表中均零泄露
        async with get_db() as db:
            for sql in (
                "SELECT content FROM messages",
                "SELECT content FROM memories",
                "SELECT content FROM chatroom_messages",
                "SELECT content FROM persona_lab_messages",
            ):
                cur = await db.execute(sql)
                rows = await cur.fetchall()
                self.assertNotIn(secret_body, json.dumps([r[0] for r in rows], ensure_ascii=False))

    async def test_chat_branch_target_and_stratified_random_sampling(self):
        self.assertIn("future_letter", list_branch_targets())

        # 构造两个不同月份的历史私聊窗口
        ts_old = 1704067200.0  # 2024-01-01
        ts_recent = 1764547200.0  # 2025-12-01
        async with get_db() as db:
            await db.execute(
                "INSERT OR REPLACE INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                ("conv_old", "旧日冬天", ts_old, ts_old),
            )
            await db.execute(
                "INSERT OR REPLACE INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("m_old_1", "conv_old", "user", "那天雪很大", ts_old),
            )
            await db.execute(
                "INSERT OR REPLACE INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("m_old_2", "conv_old", "assistant", "嗯，我们喝了热可可。", ts_old + 5),
            )
            await db.execute(
                "INSERT OR REPLACE INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                ("conv_recent", "最近日常", ts_recent, ts_recent),
            )
            await db.execute(
                "INSERT OR REPLACE INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("m_rec_1", "conv_recent", "user", "今天买了橘子", ts_recent),
            )
            await db.commit()

        fake_models = {
            "test-branch-model": {"name": "Branch Model", "provider": "vertex", "model": "v-branch"},
        }
        with patch.dict(config.MODELS, fake_models, clear=False), \
             patch("persona_lab_core.MODELS", config.MODELS):
            branched = await create_chat_branch(
                "aion",
                "conv_old",
                "m_old_2",
                target_type="future_letter",
                title="重访那场雪",
                config_overrides={"model_key": "test-branch-model"},
            )
        self.assertEqual(branched["target_type"], "future_letter")
        self.assertFalse(branched["auto_started"])
        opp = branched["opportunity"]
        self.assertEqual(opp["writing_mode"], "revisit_branch")
        self.assertEqual(opp["branch_spec"]["source_window_id"], "conv_old")
        self.assertEqual(opp["branch_spec"]["source_message_id"], "m_old_2")

        # 冻结快照不受原聊天后续编辑影响
        async with get_db() as db:
            await db.execute("UPDATE messages SET content = '已被后来编辑改写' WHERE id = 'm_old_2'")
            await db.commit()
        frozen_msgs = opp["branch_spec"]["frozen_snapshot"]["messages"]
        self.assertEqual(frozen_msgs[-1]["content"], "嗯，我们喝了热可可。")

        # 排除 conv_recent 后随机回忆必命中 conv_old
        host = get_host()
        excerpt = await host.sample_random_memory_excerpt("aion", exclude_window_ids={"conv_recent"})
        self.assertIsNotNone(excerpt)
        self.assertEqual(excerpt.source_window_id, "conv_old")

    async def test_codex_app_server_actual_route_isolation_and_confirmed_model_audit(self):
        """针对岚实际 Codex App Server 线路（codex_cli）：用无意义测试材料验证真实隔离与模型确认。"""
        import codex_app_server

        dummy_body = "DUMMY_NOISE_CODEX_ISOLATION_9021"
        observed_calls: list[dict] = []

        async def _fake_stream_codex(command, **kwargs):
            observed_calls.append({
                "session_key": kwargs.get("session_key"),
                "resolve_turn": kwargs.get("resolve_turn"),
                "in_private": system_logs.is_private_model_call(),
                "requested_model": kwargs.get("model"),
                "has_runtime_meta": isinstance(kwargs.get("runtime_meta"), dict),
            })
            # 模拟 Codex App Server thread/start 真实回填 model 与 modelProvider（第 1 次匹配，第 2 次故意漂移）
            rm = kwargs.get("runtime_meta")
            if len(observed_calls) == 1:
                codex_app_server._record_thread_runtime(
                    {"userAgent": "codex-test/1.0"},
                    {"model": "gpt-5.6-sol", "modelProvider": "openai"},
                    "thr_ephemeral_1",
                    runtime_meta=rm,
                )
                yield codex_app_server.CodexAppServerEvent(
                    "text_delta",
                    text=json.dumps({
                        "action": "seal_letter",
                        "letter": {
                            "recipient_id": "user",
                            "title": "Codex隔离无意义测试信",
                            "body": dummy_body,
                            "unlock_mode": "scheduled",
                            "unlock_at": "2031-01-01",
                        },
                        "continue": False,
                    }, ensure_ascii=False),
                )
            else:
                codex_app_server._record_thread_runtime(
                    {"userAgent": "codex-test/1.0"},
                    {"model": "gpt-other-unexpected", "modelProvider": "openai"},
                    "thr_ephemeral_2",
                    runtime_meta=rm,
                )
                yield codex_app_server.CodexAppServerEvent(
                    "text_delta",
                    text=json.dumps({"action": "finish"}),
                )

        fake_codex_models = {
            "Codex-5.6-Sol-Test": {
                "name": "Codex 5.6 Sol Test",
                "provider": "codex_cli",
                "model": "gpt-5.6-sol",
                "vision": False,
            }
        }
        with patch.dict(config.MODELS, fake_codex_models, clear=False), \
             patch("ai_providers.MODELS", config.MODELS), \
             patch("persona_lab_core.MODELS", config.MODELS), \
             patch("ai_providers.get_codex_script", return_value="fake-codex.js"), \
             patch("ai_providers.get_cli_version", return_value="0.0.0-test"), \
             patch("ai_providers.stream_codex_app_server", side_effect=_fake_stream_codex):
            host = get_host()
            store = get_store()
            mgr = WritingCampaignManager(store, host)
            camp = mgr.create_campaign(
                title="Codex路线隔离验证",
                actor_id="aion",
                locked_model_key="Codex-5.6-Sol-Test",
                explicit_opportunities=[
                    {"writing_mode": "quiet_solitude"},
                    {"writing_mode": "quiet_solitude"},
                ],
            )
            res = await mgr.run_campaign_inline(camp["id"])

        # 1. 第 1 次机会成功并获得 Codex App Server 真实确认模型；第 2 次发生上游漂移立即暂停
        self.assertEqual(len(observed_calls), 2)
        for call in observed_calls:
            self.assertIsNone(call["session_key"])
            self.assertIsNone(call["resolve_turn"])
            self.assertTrue(call["in_private"])
            self.assertTrue(call["has_runtime_meta"])
        self.assertEqual(res["status"], "paused")
        self.assertEqual(res["opportunities"][0]["status"], "completed")
        self.assertEqual(res["opportunities"][1]["status"], "failed")
        self.assertEqual(res["opportunities"][1]["error_code"], "model:responseMismatch")

        lid = res["opportunities"][0]["letter_ids"][0]
        env = store.get_envelope(lid, viewer_id="user")
        self.assertEqual(env["model_key"], "Codex-5.6-Sol-Test")
        self.assertEqual(env["confirmed_model_id"], "gpt-5.6-sol")
        self.assertEqual(env["confirmed_provider"], "openai")
        self.assertEqual(env["model_verification"], "verified")
        self.assertTrue(env["persona_config_sha256"])

        # 2. 确认无意义测试正文 0 写入 system_logs.db 与 chat.db
        log_db = Path(system_logs.LOG_DB_PATH)
        if log_db.exists():
            con = sqlite3.connect(str(log_db))
            try:
                rows = con.execute("SELECT prompt_messages, output_text FROM logs").fetchall()
                self.assertNotIn(dummy_body, json.dumps(rows, ensure_ascii=False))
            finally:
                con.close()
        async with get_db() as db:
            for sql in ("SELECT content FROM messages", "SELECT content FROM memories", "SELECT content FROM chatroom_messages"):
                rows = await (await db.execute(sql)).fetchall()
                self.assertNotIn(dummy_body, json.dumps([r[0] for r in rows], ensure_ascii=False))

    async def test_river_readonly_catalog_narrative_skip_and_source_expansion(self):
        """验证《河》作为可选叙事索引：卷目/回声浏览、跳过叙事直读原文、跨窗口不连续时段展开、RAW 引用如实标注。"""
        from routes.river import ensure_river_tables

        t1 = 1710000000.0
        t2 = t1 + 86400.0  # 相隔 1 天（不连续时间段）
        async with get_db() as db:
            await ensure_river_tables(db)
            await db.execute(
                "INSERT OR REPLACE INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                ("conv_rv", "河边夜谈", t1, t2),
            )
            await db.execute(
                "INSERT OR REPLACE INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("rv_m1", "conv_rv", "user", "窗外的雨停了", t1),
            )
            await db.execute(
                "INSERT OR REPLACE INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("rv_m2", "conv_rv", "assistant", "我们去听风吧", t1 + 10),
            )
            await db.execute(
                "INSERT OR REPLACE INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("rv_m3", "conv_rv", "user", "后来又想起了那晚的灯", t2),
            )
            await db.execute(
                "INSERT OR REPLACE INTO chatroom_rooms (id, type, title, created_at, updated_at) VALUES (?, 'group', ?, ?, ?)",
                ("room_grp", "客厅群聊", t1, t2),
            )
            await db.execute(
                "INSERT OR REPLACE INTO chatroom_messages (id, room_id, sender, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("grp_m1", "room_grp", "user", "群里一起吃西瓜", t1 + 50),
            )
            await db.execute(
                "INSERT OR REPLACE INTO memories (id, content, type, created_at, source_conv, source_msg_id) VALUES (?, ?, 'event', ?, ?, ?)",
                ("mem_rv_1", "雨停后一起听风的记忆", t1, "conv_rv", "rv_m2"),
            )
            await db.execute(
                """
                INSERT OR REPLACE INTO river_chapters
                    (id, source_key, title, subtitle, period_label, content, reflection, source_refs, memory_ids, status, sort_order, created_at, updated_at, version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'published', 1, ?, ?, 1)
                """,
                (
                    "river_ch_1",
                    "RAW-0005-RIVER-0001",
                    "雨停后的灯",
                    "窗边夜话",
                    "2024年春",
                    "这是已提炼的叙事正文 NARRATIVE_BODY_ONLY",
                    "后来重读时的新体会",
                    json.dumps(
                        [
                            "private:rv_m2",
                            "private:rv_m3",
                            "chatroom:grp_m1",
                            "RAW-0005.md：M0100–M0140",
                            "private:msg_missing_404",
                        ],
                        ensure_ascii=False,
                    ),
                    json.dumps(["mem_rv_1", "mem_missing_404"], ensure_ascii=False),
                    t1,
                    t2,
                ),
            )
            await db.commit()

        nav_path = Path(config.DATA_DIR) / "river_navigation.json"
        nav_path.write_text(
            json.dumps(
                {
                    "volumes": [{"title": "第一卷｜初春", "keys": ["RAW-0005-RIVER-0001"]}],
                    "themes": [{"title": "雨夜与灯", "entries": [{"key": "RAW-0005-RIVER-0001", "title": "雨停后的灯"}]}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        host = get_host()
        # 1. 目录浏览不塞正文，带卷目和回声索引
        cat = await host.explore_readonly_tool("aion", "river_list_catalog", {})
        self.assertTrue(cat["ok"])
        self.assertEqual(cat["volumes"][0]["title"], "第一卷｜初春")
        self.assertEqual(cat["echo_themes"][0]["title"], "雨夜与灯")
        self.assertNotIn("NARRATIVE_BODY_ONLY", json.dumps(cat, ensure_ascii=False))

        # 2. 按需跳过叙事正文（include_narrative=False）直奔来源引用
        ch_no_nar = await host.explore_readonly_tool(
            "aion", "river_read_chapter", {"source_key": "RAW-0005-RIVER-0001", "include_narrative": False}
        )
        self.assertTrue(ch_no_nar["ok"])
        self.assertNotIn("content", ch_no_nar)
        self.assertEqual(len(ch_no_nar["source_refs"]), 5)

        # 3. 展开原文：跨窗口（private + chatroom）且同窗口不连续时间段（rv_m2 与 rv_m3）各自成段，
        # 早期 RAW 引用与缺失 ID 如实标注不编造不替换
        exp = await host.explore_readonly_tool(
            "aion", "river_expand_sources", {"chapter_id": "river_ch_1", "before_n": 2, "after_n": 2}
        )
        self.assertTrue(exp["ok"])
        self.assertEqual(len(exp["resolved_segments"]), 3)  # conv_rv 时段1、conv_rv 时段2、room_grp
        unresolved = {u["ref"]: u["status"] for u in exp["unresolved_refs"]}
        self.assertEqual(unresolved["RAW-0005.md：M0100–M0140"], "unmapped_raw_ref")
        self.assertEqual(unresolved["private:msg_missing_404"], "not_found")
        mem_statuses = {m["id"]: m["status"] for m in exp["memories"]}
        self.assertEqual(mem_statuses["mem_rv_1"], "resolved")
        self.assertEqual(mem_statuses["mem_missing_404"], "not_found")

        # 4. 权限隔离：connor 不能读取《河》
        denied = await host.explore_readonly_tool("connor", "river_list_catalog", {})
        self.assertFalse(denied["ok"])

    async def test_formal_chat_zero_body_writing_request_bridge(self):
        raw = "晚安，祝你好梦。[FUTURE_LETTER_REQUEST:今晚聊到海边灯塔很有感触|free_roam]"
        cleaned, created = await process_formal_chat_letter_requests(
            raw, actor="aion", source_window_id="conv_live_1"
        )
        self.assertEqual(cleaned, "晚安，祝你好梦。")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["origin"], "formal_chat_request")
        self.assertEqual(created[0]["writing_mode"], "free_roam")
        self.assertEqual(created[0]["status"], "pending")

    async def test_fastapi_routes_and_local_guard(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routes.future_letters import router as fl_router

        app = FastAPI()
        app.include_router(fl_router)

        with TestClient(app, base_url="http://127.0.0.1:8080") as client:
            # 1. 封存一封定时信：返回公开信封不含正文
            resp = client.post(
                "/api/future-letters/letters",
                json={
                    "author_id": "user",
                    "recipient_id": "user",
                    "title": "API 定时信",
                    "body": "API_SECRET_TEXT_443",
                    "unlock_mode": "scheduled",
                    "unlock_at": "2030-05-01",
                    "idempotency_key": "api-idem-1",
                },
            )
            self.assertEqual(resp.status_code, 201)
            data = resp.json()
            self.assertNotIn("body", data["envelope"])
            lid = data["envelope"]["id"]

            # 2. 未到期拆封与重读均返回 423 Locked
            r_open = client.post(f"/api/future-letters/letters/{lid}/open", json={"viewer_id": "user"})
            self.assertEqual(r_open.status_code, 423)
            r_read = client.get(f"/api/future-letters/letters/{lid}/content?viewer_id=user")
            self.assertEqual(r_read.status_code, 423)

            # 3. 列表不含正文
            r_list = client.get("/api/future-letters/letters?viewer_id=user")
            self.assertEqual(r_list.status_code, 200)
            self.assertNotIn("API_SECRET_TEXT_443", r_list.text)

            # 4. 本机校验保护：跨站 Origin 调 /campaigns POST 必须被 403 拒绝
            r_csrf = client.post(
                "/api/future-letters/campaigns",
                headers={"Origin": "https://evil.example"},
                json={"actor_id": "aion", "locked_model_key": "x"},
            )
            self.assertEqual(r_csrf.status_code, 403)

    async def test_digest_auto_future_letter_notice_and_context_isolation(self):
        import capabilities
        import context_builder
        from future_letters.aionshome_adapter import (
            build_digest_future_letter_json_field,
            build_digest_future_letter_prompt_section,
            maybe_trigger_digest_future_letter,
        )

        # 1. 不再占用日常聊天 Prompt，而是由记忆整理阶段按开关注入
        abilities_items = await capabilities.build_capability_prompt_items(user_name="知")
        abilities_prompt = "\n".join(abilities_items)
        self.assertNotIn("FUTURE_LETTER_REQUEST", abilities_prompt)
        self.assertIn("future_letter.write", build_digest_future_letter_prompt_section("知"))
        self.assertIn('"future_letter"', build_digest_future_letter_json_field())

        # 2. 记忆整理决定写信 -> 后台独立写信 -> 成功封存后插入 UI-only 轻提示且不泄露正文/标题/条件
        secret_body = "DIGEST_SECRET_BODY_9912"
        secret_title = "绝不提前透露的秘密标题"
        secret_cond = "绝不提前透露的开启条件"

        async def _fake_call_vertex(messages, model, meta, temperature=None, max_tokens=None, **kwargs):
            yield json.dumps(
                {
                    "action": "seal_letter",
                    "letter": {
                        "recipient_id": "user",
                        "title": secret_title,
                        "body": secret_body,
                        "unlock_mode": "condition",
                        "unlock_condition": secret_cond,
                        "category_label": "拥抱信",
                    },
                    "continue": False,
                },
                ensure_ascii=False,
            )

        fake_models = {
            "test-digest-locked": {
                "name": "Test Digest Locked",
                "provider": "vertex",
                "model": "gemini-digest-locked",
                "vision": False,
            }
        }
        conv_id = "conv_digest_fl_notice"
        async with get_db() as db:
            await db.execute(
                "INSERT OR IGNORE INTO conversations (id, title, created_at, updated_at) VALUES (?,?,?,?)",
                (conv_id, "测试对话", 1700000000.0, 1700000000.0),
            )
            await db.commit()

        broadcasts: list[dict] = []

        async def _fake_broadcast(payload):
            broadcasts.append(payload)

        with patch.dict(config.MODELS, fake_models, clear=False), \
             patch("ai_providers.MODELS", config.MODELS), \
             patch("persona_lab_core.MODELS", config.MODELS), \
             patch("ai_providers.call_vertex", side_effect=_fake_call_vertex), \
             patch("ws.manager.broadcast", side_effect=_fake_broadcast):
            done = await maybe_trigger_digest_future_letter(
                {
                    "future_letter": {
                        "write": True,
                        "inspiration": "聊到加班很辛苦，想留一封拥抱信",
                        "writing_mode": "present_note",
                    }
                },
                actor_id="aion",
                model_key="test-digest-locked",
                trigger_context="[22:00][私聊] 知: 今天加班好累",
                notify_channel="private",
                notify_scope_id=conv_id,
                background=False,
            )

        self.assertIsNotNone(done)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["origin"], "digest_auto")
        self.assertEqual(len(done["letter_ids"]), 1)

        # 检查聊天窗口插入的 UI-only 轻提示
        async with get_db() as db:
            cur = await db.execute(
                "SELECT id, role, content, attachments FROM messages WHERE conv_id = ? AND role = 'system'",
                (conv_id,),
            )
            rows = await cur.fetchall()
        self.assertEqual(len(rows), 1)
        _mid, role, content, raw_atts = rows[0]
        self.assertEqual(role, "system")
        self.assertIn("给你寄了一封拥抱信", content)
        self.assertNotIn(secret_body, content)
        self.assertNotIn(secret_title, content)
        self.assertNotIn(secret_cond, content)
        atts = json.loads(raw_atts)
        self.assertEqual(atts[0]["type"], "future_letter_sealed")
        self.assertEqual(atts[0]["href"], "/future-letters")
        self.assertTrue(any(ev.get("type") == "msg_created" for ev in broadcasts))

        # 确认该 UI 事件绝不进入模型上下文
        self.assertFalse(
            context_builder._is_model_visible_timeline_message(
                {"sender": "system", "content": content, "attachments": atts}
            )
        )

        # 3. 锁定模型调用失败时保留 failed 记录、不切模型、也不发送轻提示
        async def _failing_vertex(*args, **kwargs):
            raise RuntimeError("simulated provider outage")
            yield ""  # pragma: no cover

        before_notice_count = len(rows)
        with patch.dict(config.MODELS, fake_models, clear=False), \
             patch("ai_providers.MODELS", config.MODELS), \
             patch("persona_lab_core.MODELS", config.MODELS), \
             patch("ai_providers.call_vertex", side_effect=_failing_vertex):
            failed_opp = await maybe_trigger_digest_future_letter(
                {"future_letter": {"write": True, "inspiration": "断网测试"}},
                actor_id="aion",
                model_key="test-digest-locked",
                notify_channel="private",
                notify_scope_id=conv_id,
                background=False,
            )
        self.assertIsNotNone(failed_opp)
        self.assertEqual(failed_opp["status"], "failed")
        self.assertEqual(failed_opp["locked_model_key"], "test-digest-locked")
        async with get_db() as db:
            cur = await db.execute(
                "SELECT COUNT(*) FROM messages WHERE conv_id = ? AND role = 'system'",
                (conv_id,),
            )
            after_notice_count = (await cur.fetchone())[0]
        self.assertEqual(after_notice_count, before_notice_count)

    async def test_digest_reflection_context_balanced_groups_and_full_source_refs(self):
        import memory
        from future_letters.aionshome_adapter import maybe_trigger_digest_future_letter
        from future_letters.aionshome_adapter import maybe_trigger_digest_future_letter

        # 构造 3 个时段共 45 条消息（超过旧的 30 条硬切）
        base_ts = 1700000000.0
        group1 = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"早期重要约定第{i}条：" + ("很长的细节内容" * 18),
                "created_at": base_ts + i * 60,
                "_source": "private",
                "_source_id": f"private:g1_{i}",
            }
            for i in range(15)
        ]
        group2 = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"中午短聊第{i}条",
                "created_at": base_ts + 7200 + i * 60,
                "_source": "group",
                "sender": "user" if i % 2 == 0 else "connor",
                "_source_id": f"chatroom:g2_{i}",
            }
            for i in range(5)
        ]
        group3 = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"晚间闲聊第{i}条：" + ("日常琐事填充" * 20),
                "created_at": base_ts + 14400 + i * 60,
                "_source": "private",
                "_source_id": f"private:g3_{i}",
            }
            for i in range(25)
        ]

        # 1. 预算充足时：保留全部 45 条原文，不再死切最近 30 条
        full_ctx = memory.build_digest_reflection_context(
            [group1, group2, group3],
            user_name="知",
            ai_name="岚",
            connor_name="Lumi",
            total_chars=20_000,
        )
        self.assertFalse(full_ctx["truncated"])
        self.assertEqual(full_ctx["total_messages"], 45)
        self.assertEqual(full_ctx["included_messages"], 45)
        self.assertIn("早期重要约定第0条", full_ctx["text"])
        self.assertIn("晚间闲聊第24条", full_ctx["text"])
        self.assertEqual(len(full_ctx["source_refs"]), 3)

        # 2. 超出预算时：按分组均衡保留，早期时段绝不被晚间闲聊挤掉，且保留全部 3 组完整坐标
        tight_ctx = memory.build_digest_reflection_context(
            [group1, group2, group3],
            user_name="知",
            ai_name="岚",
            connor_name="Lumi",
            total_chars=2200,
            single_message_chars=160,
        )
        self.assertTrue(tight_ctx["truncated"])
        self.assertIn("早期重要约定第0条", tight_ctx["text"])
        self.assertIn("中午短聊第0条", tight_ctx["text"])
        self.assertIn("晚间闲聊第24条", tight_ctx["text"])
        self.assertEqual(len(tight_ctx["source_refs"]), 3)
        self.assertEqual(tight_ctx["source_refs"][0]["first_source_id"], "private:g1_0")
        self.assertEqual(tight_ctx["source_refs"][0]["last_source_id"], "private:g1_14")
        self.assertEqual(tight_ctx["source_refs"][1]["first_source_id"], "chatroom:g2_0")

        # 3. 独立写信会话能收到全部时段坐标，供 open_source 按需展开任意早期原文
        seen_prompts: list[str] = []

        async def _fake_call_vertex(messages, model, meta, temperature=None, max_tokens=None, **kwargs):
            seen_prompts.append("\n".join(str(m.get("content") or "") for m in messages))
            yield json.dumps({"action": "finish", "note": "先留白"}, ensure_ascii=False)

        fake_models = {
            "test-refs-locked": {
                "name": "Test Refs Locked",
                "provider": "vertex",
                "model": "gemini-refs-locked",
                "vision": False,
            }
        }
        with patch.dict(config.MODELS, fake_models, clear=False), \
             patch("ai_providers.MODELS", config.MODELS), \
             patch("persona_lab_core.MODELS", config.MODELS), \
             patch("ai_providers.call_vertex", side_effect=_fake_call_vertex):
            done = await maybe_trigger_digest_future_letter(
                {"future_letter": {"write": True, "inspiration": "想起早上的约定"}},
                actor_id="aion",
                model_key="test-refs-locked",
                trigger_context=tight_ctx["text"],
                trigger_source_refs=tight_ctx["source_refs"],
                background=False,
            )
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("本轮完整对话范围坐标", seen_prompts[0])
        self.assertIn("private:g1_0", seen_prompts[0])
        self.assertIn("chatroom:g2_0", seen_prompts[0])
        self.assertIn("private:g3_24", seen_prompts[0])

    async def test_formal_chat_request_auto_run_seals_and_notifies(self):
        conv_id = "conv_chat_auto_fl"
        async with get_db() as db:
            await db.execute(
                "INSERT OR IGNORE INTO conversations (id, title, created_at, updated_at) VALUES (?,?,?,?)",
                (conv_id, "聊中口令测试", 1700000000.0, 1700000000.0),
            )
            await db.commit()

        async def _fake_call_vertex(messages, model, meta, temperature=None, max_tokens=None, **kwargs):
            yield json.dumps(
                {
                    "action": "seal_letter",
                    "letter": {
                        "recipient_id": "user",
                        "title": "聊中即兴信",
                        "body": "CHAT_AUTO_SECRET_BODY_551",
                        "unlock_mode": "free",
                        "category_label": "悄悄话",
                    },
                    "continue": False,
                },
                ensure_ascii=False,
            )

        fake_models = {
            "test-chat-auto-locked": {
                "name": "Test Chat Auto Locked",
                "provider": "vertex",
                "model": "gemini-chat-auto",
                "vision": False,
            }
        }
        with patch.dict(config.MODELS, fake_models, clear=False), \
             patch("ai_providers.MODELS", config.MODELS), \
             patch("persona_lab_core.MODELS", config.MODELS), \
             patch("ai_providers.call_vertex", side_effect=_fake_call_vertex):
            cleaned, created = await process_formal_chat_letter_requests(
                "好呀，我去写。[FUTURE_LETTER_REQUEST:刚才聊到星星很有感触]",
                actor="aion",
                source_window_id=conv_id,
                notify_channel="private",
                locked_model_key="test-chat-auto-locked",
                auto_run=True,
                background=False,
            )

        self.assertEqual(cleaned, "好呀，我去写。")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["writing_mode"], "present_note")
        self.assertEqual(created[0]["status"], "completed")
        self.assertEqual(len(created[0]["letter_ids"]), 1)

        async with get_db() as db:
            cur = await db.execute(
                "SELECT content FROM messages WHERE conv_id = ? AND role = 'system'",
                (conv_id,),
            )
            rows = await cur.fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("给你寄了一封悄悄话", rows[0][0])
        self.assertNotIn("CHAT_AUTO_SECRET_BODY_551", rows[0][0])

    async def test_on_demand_letter_audio_routes_body_and_voice_note(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routes.future_letters import router as fl_router

        app = FastAPI()
        app.include_router(fl_router)

        store = get_store()
        sealed = store.seal_letter(
            author_id="aion",
            author_name="岚",
            recipient_id="user",
            recipient_name="知",
            title="给未来的早安",
            body="今天阳光很好，记得吃早饭。",
            voice_note_script="[轻笑]起床啦，早安。",
            unlock_mode="free",
        )
        lid = sealed["envelope"]["id"]

        plain = store.seal_letter(
            author_id="aion",
            author_name="岚",
            recipient_id="user",
            recipient_name="知",
            title="无语音留言的信",
            body="这封信只有文字。",
            unlock_mode="free",
        )
        plain_lid = plain["envelope"]["id"]

        tts_calls = []
        el_calls = []

        async def _fake_synth(text, voice, out_path, **_kwargs):
            tts_calls.append((text, voice))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"ID3-BODY-MP3")
            return {"segments": 1, "bytes": 12}

        async def _fake_el(text, voice_id, model=None):
            el_calls.append((text, voice_id, model))
            return b"ID3-NOTE-MP3"

        client = TestClient(app)
        with patch("chatroom.load_chatroom_config", return_value={"tts_aion_voice": "voice_lan_tts", "connor_name": "Lumi"}), \
             patch("tts.synthesize_text_to_mp3", side_effect=_fake_synth), \
             patch("expressive_voice.provider", return_value="elevenlabs"), \
             patch("elevenlabs_tts.voice_for", return_value="el_voice_lan"), \
             patch("elevenlabs_tts.model_for", return_value="eleven_v3"), \
             patch("elevenlabs_tts.request_audio", side_effect=_fake_el), \
             patch("config.get_key", return_value="fake-el-key"):
            # 1. 未拆封禁止调用语音生成或读取
            r_locked = client.post(f"/api/future-letters/letters/{lid}/audio", json={"kind": "body", "viewer_id": "user"})
            self.assertEqual(r_locked.status_code, 423)
            self.assertEqual(len(tts_calls), 0)

            # 2. 拆封但不自动生成语音
            r_open = client.post(f"/api/future-letters/letters/{lid}/open", json={"viewer_id": "user"})
            self.assertEqual(r_open.status_code, 200)
            self.assertEqual(len(tts_calls), 0)
            self.assertEqual(len(el_calls), 0)

            # 3. 按需生成全文朗读 + 二次命中缓存不重复扣费
            r_body1 = client.post(f"/api/future-letters/letters/{lid}/audio", json={"kind": "body", "viewer_id": "user"})
            self.assertEqual(r_body1.status_code, 200)
            self.assertFalse(r_body1.json()["cached"])
            self.assertEqual(len(tts_calls), 1)
            self.assertEqual(tts_calls[0][1], "voice_lan_tts")

            r_body2 = client.post(f"/api/future-letters/letters/{lid}/audio", json={"kind": "body", "viewer_id": "user"})
            self.assertEqual(r_body2.status_code, 200)
            self.assertTrue(r_body2.json()["cached"])
            self.assertEqual(len(tts_calls), 1)

            r_get_body = client.get(f"/api/future-letters/letters/{lid}/audio/body?viewer_id=user")
            self.assertEqual(r_get_body.status_code, 200)
            self.assertEqual(r_get_body.content, b"ID3-BODY-MP3")

            # 4. 按需生成专属语音留言 + 二次命中缓存
            r_note1 = client.post(f"/api/future-letters/letters/{lid}/audio", json={"kind": "voice_note", "viewer_id": "user"})
            self.assertEqual(r_note1.status_code, 200)
            self.assertFalse(r_note1.json()["cached"])
            self.assertEqual(len(el_calls), 1)
            self.assertEqual(el_calls[0][0], "[轻笑]起床啦，早安。")
            self.assertEqual(el_calls[0][1], "el_voice_lan")

            r_note2 = client.post(f"/api/future-letters/letters/{lid}/audio", json={"kind": "voice_note", "viewer_id": "user"})
            self.assertEqual(r_note2.status_code, 200)
            self.assertTrue(r_note2.json()["cached"])
            self.assertEqual(len(el_calls), 1)

            r_get_note = client.get(f"/api/future-letters/letters/{lid}/audio/voice_note?viewer_id=user")
            self.assertEqual(r_get_note.status_code, 200)
            self.assertEqual(r_get_note.content, b"ID3-NOTE-MP3")

            # 5. 无语音留言的信件拆封后请求 voice_note 返回 404
            client.post(f"/api/future-letters/letters/{plain_lid}/open", json={"viewer_id": "user"})
            r_no_note = client.post(f"/api/future-letters/letters/{plain_lid}/audio", json={"kind": "voice_note", "viewer_id": "user"})
            self.assertEqual(r_no_note.status_code, 404)

    async def test_digest_reflection_cross_window_extreme_budget_and_active_open_source(self):
        """验证跨窗口分段锚点、极端预算不撑爆，以及人格从回顾材料主动调 open_source 读被省略早期消息与超长原文。"""
        import memory
        from future_letters.aionshome_adapter import maybe_trigger_digest_future_letter

        base_ts = 1710000000.0
        conv_a = "conv_fl_e2e_a"
        room_b = "room_fl_e2e_b"
        conv_c = "conv_fl_e2e_c"

        # 1. 写入真实数据库消息（含跨窗口 + 被省略的早期私聊 + 单条超长消息）
        early_msgs: list[dict] = []
        long_tail = "LONG_MSG_TAIL_MARKER_999"
        long_content = ("这是一段很长的深夜独白，" * 60) + long_tail
        async with get_db() as db:
            await db.execute(
                "INSERT OR IGNORE INTO conversations (id, title, created_at, updated_at) VALUES (?,?,?,?)",
                (conv_a, "早期窗口A", base_ts, base_ts),
            )
            await db.execute(
                "INSERT OR IGNORE INTO conversations (id, title, created_at, updated_at) VALUES (?,?,?,?)",
                (conv_c, "晚间窗口C", base_ts + 3600, base_ts + 3600),
            )
            await db.execute(
                "INSERT OR IGNORE INTO chatroom_rooms (id, type, title, created_at, updated_at) VALUES (?,?,?, ?,?)",
                (room_b, "group", "客厅群聊B", base_ts + 1200, base_ts + 1200),
            )
            for i in range(20):
                mid = f"e2e_a_{i}"
                ts = base_ts + i * 30
                if i == 0:
                    content = long_content
                elif i == 13:
                    content = "EARLY_SECRET_DETAIL_777：我们约定明年秋天一起去海边看灯塔。"
                else:
                    content = f"窗口A第{i}条日常对话：" + ("填充文本" * 18)
                role = "user" if i % 2 == 0 else "assistant"
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?,?,?,?,?)",
                    (mid, conv_a, role, content, ts),
                )
                early_msgs.append({
                    "id": mid,
                    "conv_id": conv_a,
                    "role": role,
                    "content": content,
                    "created_at": ts,
                    "_source": "private",
                    "_source_id": f"private:{mid}",
                })

            for j in range(4):
                rmid = f"e2e_b_{j}"
                ts = base_ts + 1200 + j * 30
                content = f"群聊B第{j}条：大家讨论周末计划"
                sender = "user" if j % 2 == 0 else "connor"
                await db.execute(
                    "INSERT INTO chatroom_messages (id, room_id, sender, content, created_at) VALUES (?,?,?,?,?)",
                    (rmid, room_b, sender, content, ts),
                )
                early_msgs.append({
                    "id": rmid,
                    "room_id": room_b,
                    "sender": sender,
                    "content": content,
                    "created_at": ts,
                    "_source": "group",
                    "_source_id": f"chatroom:{rmid}",
                })

            for k in range(4):
                cmid = f"e2e_c_{k}"
                ts = base_ts + 1800 + k * 30
                content = f"窗口C第{k}条：临睡前道晚安"
                role = "user" if k % 2 == 0 else "assistant"
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?,?,?,?,?)",
                    (cmid, conv_c, role, content, ts),
                )
                early_msgs.append({
                    "id": cmid,
                    "conv_id": conv_c,
                    "role": role,
                    "content": content,
                    "created_at": ts,
                    "_source": "private",
                    "_source_id": f"private:{cmid}",
                })
            await db.commit()

        # 2. 验证跨窗口分段锚点 & 单条长消息截断标记
        tight_ctx = memory.build_digest_reflection_context(
            [early_msgs],
            user_name="知",
            ai_name="岚",
            connor_name="Lumi",
            total_chars=1800,
            single_message_chars=180,
        )
        self.assertTrue(tight_ctx["truncated"])
        self.assertNotIn("EARLY_SECRET_DETAIL_777", tight_ctx["text"])
        self.assertNotIn(long_tail, tight_ctx["text"])
        self.assertIn("已截断", tight_ctx["text"])
        ref0 = tight_ctx["source_refs"][0]
        self.assertEqual(len(ref0["segments"]), 3)
        self.assertIn("private:e2e_a_0", ref0["truncated_source_ids"])
        # 跨窗口三个分段均保留可达锚点（窗口A、群聊B、窗口C）
        all_anchors = set(ref0["anchor_source_ids"])
        self.assertIn("private:e2e_a_0", all_anchors)
        self.assertIn("chatroom:e2e_b_0", all_anchors)
        self.assertIn("private:e2e_c_0", all_anchors)

        # 3. 验证极端紧预算（25 个分组、每条 500 字，total_chars=2500）不会撑爆总量
        many_groups = [
            [{
                "role": "user",
                "content": f"分组{g}内容：" + ("很长的文字" * 90),
                "created_at": base_ts + g * 10000,
                "_source": "private",
                "conv_id": f"conv_many_{g}",
                "_source_id": f"private:many_{g}",
            }]
            for g in range(25)
        ]
        extreme_ctx = memory.build_digest_reflection_context(
            many_groups,
            user_name="知",
            ai_name="岚",
            connor_name="Lumi",
            total_chars=2500,
            single_message_chars=500,
        )
        # 允许少量分组标题开销，但绝不能像旧逻辑那样撑爆到 12000+ 字
        self.assertLess(len(extreme_ctx["text"]), 5500)
        self.assertEqual(len(extreme_ctx["source_refs"]), 25)

        # 4. 真实端到端：人格从回顾材料出发，主动调用 open_source 读到被省略的早期消息与完整长消息，再封存信件
        round_counter = {"n": 0}
        observed_tool_results: list[str] = []

        async def _fake_call_vertex(messages, model, meta, temperature=None, max_tokens=None, **kwargs):
            round_counter["n"] += 1
            last_user = str(messages[-1].get("content") or "")
            if round_counter["n"] == 1:
                self.assertIn("跨 3 个窗口", last_user)
                self.assertIn("单条超长已截断消息", last_user)
                yield json.dumps(
                    {
                        "action": "explore",
                        "tool": "open_source",
                        "args": {"source_id": "private:e2e_a_0", "before_n": 0, "after_n": 15},
                    },
                    ensure_ascii=False,
                )
            elif round_counter["n"] == 2:
                observed_tool_results.append(last_user)
                self.assertIn("EARLY_SECRET_DETAIL_777", last_user)
                yield json.dumps(
                    {
                        "action": "explore",
                        "tool": "open_source",
                        "args": {"source_id": "private:e2e_a_0", "before_n": 0, "after_n": 0},
                    },
                    ensure_ascii=False,
                )
            else:
                observed_tool_results.append(last_user)
                self.assertIn(long_tail, last_user)
                yield json.dumps(
                    {
                        "action": "seal_letter",
                        "letter": {
                            "recipient_id": "user",
                            "title": "灯塔与深夜独白",
                            "body": "刚才翻回原文看到了灯塔约定，也读完了那段长独白，顺着它想到一个未来的小故事。",
                            "unlock_mode": "free",
                        },
                        "continue": False,
                    },
                    ensure_ascii=False,
                )

        fake_models = {
            "test-e2e-open-source": {
                "name": "Test E2E Open Source",
                "provider": "vertex",
                "model": "gemini-e2e-open",
                "vision": False,
            }
        }
        with patch.dict(config.MODELS, fake_models, clear=False), \
             patch("ai_providers.MODELS", config.MODELS), \
             patch("persona_lab_core.MODELS", config.MODELS), \
             patch("ai_providers.call_vertex", side_effect=_fake_call_vertex):
            done = await maybe_trigger_digest_future_letter(
                {"future_letter": {"write": True, "inspiration": "好像早些时候聊过一个约定"}},
                actor_id="aion",
                model_key="test-e2e-open-source",
                trigger_context=tight_ctx["text"],
                trigger_source_refs=tight_ctx["source_refs"],
                background=False,
            )
        self.assertEqual(done["status"], "completed")
        self.assertEqual(round_counter["n"], 3)
        self.assertEqual(len(done["letter_ids"]), 1)
        self.assertEqual(len(observed_tool_results), 2)

    async def test_forward_ai_letter_card_privacy_gates_and_context_isolation(self):
        import context_builder
        from future_letters.aionshome_adapter import forward_letter_to_chat, get_store
        from future_letters.context_reader import load_opened_future_letters_for_recipient
        from future_letters.domain import LetterError
        from routes.future_letters import ForwardLetterBody, api_forward_letter

        # 0. 库不存在时不建库
        missing_dir = _TMP_PATH / "no_fl_db"
        self.assertEqual(load_opened_future_letters_for_recipient(["flt_x"], "aion", data_dir=missing_dir), {})
        self.assertFalse((missing_dir / "future_letters.db").exists())

        store = get_store()
        conv_id = "conv_fwd_test"
        room_id = "cr_connor_fwd_test"
        now_ts = time.time() + 100.0
        async with get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (conv_id, "主私聊", "test-model", now_ts, now_ts),
            )
            await db.execute(
                "INSERT INTO chatroom_rooms (id, title, type, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (room_id, "Connor 私聊", "connor_1v1", now_ts, now_ts),
            )
            await db.commit()

        secret_aion_body = "ONLY_AION_SELF_BODY_901"
        secret_aion_voice = "ONLY_AION_VOICE_902"
        secret_connor_body = "ONLY_CONNOR_SELF_BODY_903"

        sealed_aion = store.seal_letter(
            author_id="aion",
            author_name="岚",
            recipient_id="aion",
            recipient_name="岚",
            title="给未来的我自己",
            epigraph="别忘看窗边",
            body=secret_aion_body,
            voice_note_script=secret_aion_voice,
            unlock_mode="free",
            writing_mode="quiet_solitude",
            viewer_id="aion",
        )
        aion_lid = sealed_aion["envelope"]["id"]

        sealed_locked = store.seal_letter(
            author_id="aion",
            author_name="岚",
            recipient_id="aion",
            recipient_name="岚",
            title="明年的信",
            body="TOO_EARLY_BODY_904",
            unlock_mode="scheduled",
            unlock_at="2099-01-01",
            viewer_id="aion",
        )
        locked_lid = sealed_locked["envelope"]["id"]

        sealed_cond = store.seal_letter(
            author_id="aion",
            author_name="岚",
            recipient_id="aion",
            recipient_name="岚",
            title="雨夜拆",
            body="COND_BODY_905",
            unlock_mode="condition",
            unlock_condition="下雨的时候",
            viewer_id="aion",
        )
        cond_lid = sealed_cond["envelope"]["id"]

        sealed_user = store.seal_letter(
            author_id="aion",
            author_name="岚",
            recipient_id="user",
            recipient_name="知",
            title="给你的信",
            body="USER_BODY_906",
            unlock_mode="free",
            viewer_id="aion",
        )
        user_lid = sealed_user["envelope"]["id"]

        sealed_connor = store.seal_letter(
            author_id="connor",
            author_name="Connor",
            recipient_id="connor",
            recipient_name="Connor",
            title="Connor 给自己",
            body=secret_connor_body,
            unlock_mode="free",
            viewer_id="connor",
        )
        connor_lid = sealed_connor["envelope"]["id"]

        broadcasts: list[dict] = []

        async def _fake_broadcast(event):
            broadcasts.append(event)

        with patch("ws.manager.broadcast", side_effect=_fake_broadcast):
            # 1. 未到期信件拒绝转发（423）
            with self.assertRaises(LetterError) as ctx_locked:
                await forward_letter_to_chat(locked_lid)
            self.assertEqual(ctx_locked.exception.status_code, 423)
            self.assertFalse(store.get_envelope(locked_lid, viewer_id="user")["is_opened"])

            # 2. 情境信未确认拒绝（409），确认后通过
            with self.assertRaises(LetterError) as ctx_cond:
                await forward_letter_to_chat(cond_lid, confirm_condition=False)
            self.assertEqual(ctx_cond.exception.status_code, 409)
            self.assertFalse(store.get_envelope(cond_lid, viewer_id="user")["is_opened"])

            cond_res = await forward_letter_to_chat(cond_lid, confirm_condition=True)
            self.assertTrue(cond_res["ok"])
            self.assertEqual(cond_res["channel"], "private")

            # 3. 写给用户的信不允许转发（400）
            with self.assertRaises(LetterError) as ctx_user:
                await forward_letter_to_chat(user_lid)
            self.assertEqual(ctx_user.exception.status_code, 400)

            # 4. 通过路由转发岚写给自己的信
            res = await api_forward_letter(aion_lid, ForwardLetterBody())
            self.assertTrue(res["ok"])
            self.assertEqual(res["channel"], "private")
            self.assertEqual(res["target_id"], conv_id)
            self.assertTrue(res["envelope"]["is_opened"])
            self.assertNotIn("body", res["envelope"])
            self.assertNotIn(secret_aion_body, json.dumps(res, ensure_ascii=False))
            self.assertNotIn(secret_aion_voice, json.dumps(res, ensure_ascii=False))

            # 5. 转发 Connor 写给自己的信到 connor_1v1 房间
            c_res = await forward_letter_to_chat(connor_lid)
            self.assertTrue(c_res["ok"])
            self.assertEqual(c_res["channel"], "chatroom")
            self.assertEqual(c_res["target_id"], room_id)
            self.assertNotIn(secret_connor_body, json.dumps(c_res, ensure_ascii=False))

        self.assertTrue(any(ev.get("type") == "msg_created" for ev in broadcasts))
        self.assertTrue(any(ev.get("type") == "chatroom_msg_created" for ev in broadcasts))

        # 6. 数据库消息与附件绝不含正文或语音文稿
        async with get_db() as db:
            cur = await db.execute(
                "SELECT content, attachments FROM messages WHERE id = ?",
                (res["message_id"],),
            )
            p_content, p_raw_atts = await cur.fetchone()
            cur = await db.execute(
                "SELECT content, attachments FROM chatroom_messages WHERE id = ?",
                (c_res["message_id"],),
            )
            r_content, r_raw_atts = await cur.fetchone()

        self.assertNotIn(secret_aion_body, p_content + p_raw_atts)
        self.assertNotIn(secret_aion_voice, p_content + p_raw_atts)
        self.assertNotIn(secret_connor_body, r_content + r_raw_atts)
        p_atts = json.loads(p_raw_atts)
        self.assertEqual(p_atts[0]["type"], "future_letter_card")
        self.assertIn({"type": "system_model_context"}, p_atts)

        # 7. 上下文严格按收信人隔离：岚读得到自己的正文，Connor 读不到岚的正文（反之亦然）
        with patch("context_builder._timeline_display_names", return_value=("知", "岚", "Connor")):
            aion_timeline = await context_builder.fetch_merged_timeline(
                "aion", 10, conv_id=conv_id, connor_room_id=room_id, include_group=False, include_private=True
            )
            aion_text = "\n".join(m["content"] for m in context_builder.render_merged_timeline(aion_timeline, "aion"))
            self.assertIn(secret_aion_body, aion_text)
            self.assertIn(secret_aion_voice, aion_text)
            self.assertNotIn(secret_connor_body, aion_text)

            connor_timeline = await context_builder.fetch_merged_timeline(
                "connor", 10, conv_id=conv_id, connor_room_id=room_id, include_group=False, include_private=True
            )
            connor_text = "\n".join(m["content"] for m in context_builder.render_merged_timeline(connor_timeline, "connor"))
            self.assertIn(secret_connor_body, connor_text)
            self.assertNotIn(secret_aion_body, connor_text)
            self.assertNotIn(secret_aion_voice, connor_text)

            # 同条卡片若出现在非收信人视角（如跨窗/群聊共享），绝不渲染正文
            cross_view = context_builder.render_merged_timeline(
                [{
                    "id": res["message_id"],
                    "source": "group",
                    "sender": "system",
                    "content": p_content,
                    "attachments": p_atts,
                    "created_at": now_ts,
                }],
                "connor",
            )
            cross_text = "\n".join(m["content"] for m in cross_view)
            self.assertIn("正文仅收信人本人可见", cross_text)
            self.assertNotIn(secret_aion_body, cross_text)
            self.assertNotIn(secret_aion_voice, cross_text)


if __name__ == "__main__":
    unittest.main()
