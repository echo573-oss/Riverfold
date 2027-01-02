"""阶段一验收测试：双人格通用测试窗口、独立表物理隔离、只读记忆召回、配置覆盖与工具拦截。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

# 必须在 import 任何业务模块前确保 AIONSHOME_DATA_DIR 指向隔离临时目录
_TMP_BASE = Path(r"D:\Temp") if Path(r"D:\Temp").exists() else Path(tempfile.gettempdir())
if not os.environ.get("AIONSHOME_DATA_DIR"):
    os.environ["AIONSHOME_DATA_DIR"] = tempfile.mkdtemp(prefix="aionshome_plab_s1_", dir=str(_TMP_BASE))
_TMP_ROOT = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
_REAL_DATA_DIR = (Path(__file__).resolve().parent / "data").resolve()

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import ai_providers
import chatroom
import config
import context_builder
import database
import memory
import persona_lab_adapters
import persona_lab_core
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routes.persona_lab import router as persona_lab_router


def _assert_test_isolation():
    for label, p in (
        ("DATA_DIR", config.DATA_DIR),
        ("config.DB_PATH", config.DB_PATH),
        ("database.DB_PATH", database.DB_PATH),
    ):
        resolved = Path(p).resolve()
        assert not resolved.is_relative_to(_REAL_DATA_DIR), f"{label} 指向真实数据目录: {resolved}"
        assert resolved.is_relative_to(_TMP_ROOT), f"{label} 未位于隔离临时目录: {resolved}"


_assert_test_isolation()


class TestPersonaLabStage1(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _assert_test_isolation()
        # 每个用例使用独立干净数据库
        self._case_dir = Path(tempfile.mkdtemp(prefix="case_", dir=str(_TMP_ROOT)))
        self._orig_data_dir = config.DATA_DIR
        self._orig_config_db = config.DB_PATH
        self._orig_db_path = database.DB_PATH
        config.DATA_DIR = self._case_dir
        config.DB_PATH = self._case_dir / "chat.db"
        database.DB_PATH = config.DB_PATH
        await database.init_db()

        # 准备可识别的正式记忆（岚 vs Lumi 各自独立）
        now = time.time()
        async with database.get_db() as db:
            await db.execute(
                """
                INSERT INTO memories (id, type, content, keywords, importance, created_at)
                VALUES (?, 'event', ?, ?, 5, ?)
                """,
                ("mem_aion_real_1", "岚和知去年秋天在北山公园看银杏并喝了热桂花拿铁", "银杏,桂花拿铁,北山公园", now - 3600),
            )
            await db.execute(
                """
                INSERT INTO chatroom_memories (id, room_id, scope, content, keywords, importance, created_at)
                VALUES (?, 'room_lumi_1', 'connor', ?, ?, 5, ?)
                """,
                ("mem_lumi_real_1", "Lumi和知约定周末一起调试复古胶片相机与黑胶唱片机", "胶片相机,黑胶唱片机,周末", now - 3600),
            )
            await db.commit()

        # 构造测试用模型池（不依赖外部 API）
        self._orig_models = dict(config.MODELS)
        config.MODELS.clear()
        config.MODELS.update({
            "Codex-Test": {"name": "Codex Test", "provider": "codex_cli", "model": "gpt-test-codex"},
            "HTTP-Test": {"name": "HTTP Test", "provider": "custom_openai", "model": "gpt-test-http"},
            "Gemini-CLI-Blocked": {"name": "Gemini CLI", "provider": "gemini_cli", "model": "gemini-cli-test"},
            "Unverified-CLI": {"name": "Unverified CLI", "provider": "unverified_cli", "model": "cli-test"},
        })

    async def asyncTearDown(self):
        config.MODELS.clear()
        config.MODELS.update(self._orig_models)
        config.DATA_DIR = self._orig_data_dir
        config.DB_PATH = self._orig_config_db
        database.DB_PATH = self._orig_db_path
        shutil.rmtree(self._case_dir, ignore_errors=True)

    async def test_shared_core_and_provider_capability_gates(self):
        # 1. 双人格均通过同一套注册表与共享核心创建窗口
        personas = persona_lab_core.list_persona_adapters()
        ids = {p["persona_id"] for p in personas}
        self.assertIn("aion", ids)
        self.assertIn("connor", ids)

        # 2. Gemini CLI 因工具无法硬隔离而被策略拦截，拒绝建窗
        with self.assertRaises(ValueError):
            await persona_lab_core.create_lab_window(
                "aion", config_overrides={"model_key": "Gemini-CLI-Blocked"}
            )

        # 3. 非 Codex 线路传 Base Instructions 与 Verbosity 不得假装生效
        win_http = await persona_lab_core.create_lab_window(
            "aion",
            config_overrides={
                "model_key": "HTTP-Test",
                "base_instructions_mode": "replace",
                "base_instructions": "SHOULD_NOT_APPLY",
                "verbosity": "high",
                "temperature": 0.7,
                "max_tokens": 2048,
                "api_key": "sk-secret-should-be-stripped",
                "access_token": "tok-secret",
            },
        )
        snap = win_http["config_snapshot"]
        self.assertEqual(snap["base_instructions_mode"], "unsupported")
        self.assertIsNone(snap["base_instructions"])
        self.assertIsNone(snap["verbosity"])
        self.assertEqual(snap["temperature"], 0.7)
        self.assertEqual(snap["max_tokens"], 2048)
        self.assertIn("base_instructions", snap["ignored_unsupported"])
        self.assertIn("verbosity", snap["ignored_unsupported"])
        # 凭据不得出现在快照或覆盖中
        serialized = json.dumps(win_http, ensure_ascii=False)
        self.assertNotIn("sk-secret-should-be-stripped", serialized)
        self.assertNotIn("tok-secret", serialized)

        # 4. Codex 线路支持独立 Base Instructions 与 Verbosity，但忽略 temperature
        win_codex = await persona_lab_core.create_lab_window(
            "connor",
            config_overrides={
                "model_key": "Codex-Test",
                "base_instructions_mode": "replace",
                "base_instructions": "CUSTOM_CODEX_BASE_INSTRUCTIONS_ONLY",
                "verbosity": "low",
                "reasoning_effort": "high",
                "temperature": 1.2,
            },
        )
        snap_c = win_codex["config_snapshot"]
        self.assertEqual(snap_c["base_instructions"], "CUSTOM_CODEX_BASE_INSTRUCTIONS_ONLY")
        self.assertEqual(snap_c["verbosity"], "low")
        self.assertEqual(snap_c["reasoning_effort"], "high")
        self.assertIsNone(snap_c["temperature"])
        self.assertIn("temperature", snap_c["ignored_unsupported"])

    async def test_dual_persona_memory_recall_and_strict_zero_leak_isolation(self):
        # 禁用真实 embedding / sentinel 外部请求，让真实数据库检索走词法召回路径
        async def _fake_embed(_text, **_kwargs):
            return None

        async def _fake_digest(_recent):
            return {"keywords": ["银杏", "桂花拿铁", "胶片相机", "黑胶唱片机"], "topic": "回忆测试", "is_search_needed": False}

        captured_calls: list[dict] = []

        async def _fake_stream_ai(messages, model_key, meta=None, temperature=None, max_tokens=None, cancel_event=None, **kwargs):
            captured_calls.append({
                "model_key": model_key,
                "messages": list(messages),
                "meta": dict(meta or {}),
                "temperature": temperature,
                "max_tokens": max_tokens,
            })
            if meta is not None:
                meta["prompt_tokens"] = 120
                meta["completion_tokens"] = 45
                meta["system_log_id"] = f"syslog_{len(captured_calls)}"
            # 故意尝试输出主动记忆写入与设备控制指令，检验测试窗口是否彻底拦截
            yield "好的我记得！[MEMORY:LAB_LEAK_CANARY_MEMORY_999][HOME:打开客厅灯][TOY:6] 咱们继续聊。"

        aion_canary = "LAB_CANARY_AION_7741"
        connor_canary = "LAB_CANARY_CONNOR_8852"

        win_aion = await persona_lab_core.create_lab_window(
            "aion",
            config_overrides={
                "model_key": "Codex-Test",
                "persona_mode": "append",
                "persona_text": "EXTRA_AION_LAB_PERSONA_MARKER",
                "base_instructions_mode": "replace",
                "base_instructions": "AION_CUSTOM_BASE_INSTR",
            },
        )
        win_connor = await persona_lab_core.create_lab_window(
            "connor",
            config_overrides={
                "model_key": "HTTP-Test",
                "persona_mode": "append",
                "persona_text": "EXTRA_CONNOR_LAB_PERSONA_MARKER",
            },
        )

        # 验证正式配置未被修改
        orig_settings_snapshot = dict(config.SETTINGS)
        orig_base_file = ai_providers._CODEX_COMPANION_INSTRUCTIONS_FILE.read_text(encoding="utf-8")

        with (
            patch.object(memory, "get_embedding", _fake_embed),
            patch.object(chatroom, "get_embedding", _fake_embed),
            patch.object(persona_lab_adapters, "instant_digest", _fake_digest),
            patch.object(context_builder, "instant_digest", _fake_digest),
            patch.object(persona_lab_core, "stream_ai", _fake_stream_ai),
        ):
            aion_events = [
                ev async for ev in persona_lab_core.run_lab_turn_stream(
                    win_aion["id"], f"还记得北山公园的银杏和桂花拿铁吗？{aion_canary}"
                )
            ]
            connor_events = [
                ev async for ev in persona_lab_core.run_lab_turn_stream(
                    win_connor["id"], f"周末调试胶片相机和黑胶唱片机吧！{connor_canary}"
                )
            ]

        aion_done = next(e for e in aion_events if e["type"] == "done")
        connor_done = next(e for e in connor_events if e["type"] == "done")

        # 1. 验证工具与记忆写入指令被彻底拦截并记录
        self.assertEqual(aion_done["status"], "ok")
        self.assertGreaterEqual(len(aion_done["blocked_tools"]), 3)
        blocked_kinds = {b["kind"] for b in aion_done["blocked_tools"]}
        self.assertTrue({"memory_write", "smart_home", "toy_control"}.issubset(blocked_kinds))
        self.assertTrue(all(b["executed"] is False for b in aion_done["blocked_tools"]))
        self.assertNotIn("[MEMORY:", aion_done["message"]["content"])
        self.assertNotIn("[HOME:", aion_done["message"]["content"])

        # 2. 验证岚测试窗召回了岚的正式记忆，未越权读取 Lumi 记忆
        aion_call = captured_calls[0]
        aion_prompt_text = "\n".join(str(m.get("content") or "") for m in aion_call["messages"])
        self.assertIn("北山公园看银杏", aion_prompt_text)
        self.assertNotIn("复古胶片相机", aion_prompt_text)
        self.assertIn("EXTRA_AION_LAB_PERSONA_MARKER", aion_prompt_text)
        self.assertEqual(aion_call["meta"].get("_codex_base_instructions_override"), "AION_CUSTOM_BASE_INSTR")
        self.assertEqual(aion_call["meta"].get("_lab_session_key"), f"plab:aion:{win_aion['id']}:candidate_model")
        self.assertTrue(aion_call["meta"].get("_sandbox_no_tools"))

        # 3. 验证 Lumi 测试窗召回了 Lumi 有权访问的真实记忆，未越权读取岚记忆
        connor_call = captured_calls[1]
        connor_prompt_text = "\n".join(str(m.get("content") or "") for m in connor_call["messages"])
        self.assertIn("复古胶片相机", connor_prompt_text)
        self.assertNotIn("北山公园看银杏", connor_prompt_text)
        self.assertIn("EXTRA_CONNOR_LAB_PERSONA_MARKER", connor_prompt_text)
        self.assertNotIn("_codex_base_instructions_override", connor_call["meta"])

        # 4. 核验 Codex Base Instructions 覆盖确实写入隔离文件而不污染正式文件
        resolved_file = ai_providers._resolve_codex_instructions_file(aion_call["meta"])
        self.assertNotEqual(resolved_file, ai_providers._CODEX_COMPANION_INSTRUCTIONS_FILE)
        self.assertEqual(resolved_file.read_text(encoding="utf-8"), "AION_CUSTOM_BASE_INSTR")
        self.assertEqual(ai_providers._CODEX_COMPANION_INSTRUCTIONS_FILE.read_text(encoding="utf-8"), orig_base_file)
        self.assertEqual(dict(config.SETTINGS), orig_settings_snapshot)

        # 5. 强隔离检查：正式消息表、正式记忆表、合并时间线、双向记忆检索均零泄漏
        async with database.get_db() as db:
            for tbl in ("messages", "chatroom_messages", "conversations", "chatroom_rooms"):
                cnt = (await (await db.execute(f"SELECT COUNT(*) FROM {tbl}")).fetchone())[0]
                self.assertEqual(cnt, 0, f"正式表 {tbl} 不应被测试窗口写入")
            mem_rows = await (await db.execute("SELECT content FROM memories")).fetchall()
            cr_mem_rows = await (await db.execute("SELECT content FROM chatroom_memories")).fetchall()
            all_formal_mem_text = " ".join(r[0] for r in mem_rows + cr_mem_rows)
            self.assertNotIn("LAB_LEAK_CANARY_MEMORY_999", all_formal_mem_text)
            self.assertNotIn(aion_canary, all_formal_mem_text)
            self.assertNotIn(connor_canary, all_formal_mem_text)

        merged_aion = await context_builder.fetch_merged_timeline("aion", 30)
        merged_connor = await context_builder.fetch_merged_timeline("connor", 30)
        merged_dump = json.dumps(merged_aion + merged_connor, ensure_ascii=False)
        self.assertNotIn(aion_canary, merged_dump)
        self.assertNotIn(connor_canary, merged_dump)

        # 6. 同一人格不同测试窗口互相隔离
        win_aion_2 = await persona_lab_core.create_lab_window(
            "aion", config_overrides={"model_key": "HTTP-Test", "include_memory_recall": False}
        )
        with patch.object(persona_lab_core, "stream_ai", _fake_stream_ai):
            _ = [ev async for ev in persona_lab_core.run_lab_turn_stream(win_aion_2["id"], "第二个窗口你好")]
        call_3_text = "\n".join(str(m.get("content") or "") for m in captured_calls[2]["messages"])
        self.assertNotIn(aion_canary, call_3_text)

        # 7. 未提供缓存统计的 Provider 保持 None 而非 0
        self.assertIsNone(aion_done["usage"]["cached_tokens"])
        self.assertIsNone(aion_done["usage"]["cache_hit"])
        self.assertEqual(aion_done["usage"]["input_tokens"], 120)

    async def test_concurrent_dual_persona_isolation_clone_and_restart_recovery(self):
        # 双人格并发运行不串线，独立取消信号只取消目标窗口
        started_aion = asyncio.Event()
        started_connor = asyncio.Event()

        async def _slow_stream(messages, model_key, meta=None, cancel_event=None, **kwargs):
            wid = (meta or {}).get("_lab_window_id")
            if (meta or {}).get("_lab_persona_id") == "aion":
                started_aion.set()
            else:
                started_connor.set()
            for step in range(20):
                if cancel_event and cancel_event.is_set():
                    return
                await asyncio.sleep(0.02)
                if step == 2:
                    yield f"reply_from_{wid}"

        win_a = await persona_lab_core.create_lab_window(
            "aion", config_overrides={"model_key": "HTTP-Test", "include_memory_recall": False}
        )
        win_c = await persona_lab_core.create_lab_window(
            "connor", config_overrides={"model_key": "HTTP-Test", "include_memory_recall": False}
        )

        async def _collect(wid, text):
            return [ev async for ev in persona_lab_core.run_lab_turn_stream(wid, text)]

        with patch.object(persona_lab_core, "stream_ai", _slow_stream):
            t_a = asyncio.create_task(_collect(win_a["id"], "并发测试A"))
            t_c = asyncio.create_task(_collect(win_c["id"], "并发测试C"))
            await asyncio.wait_for(asyncio.gather(started_aion.wait(), started_connor.wait()), timeout=2.0)
            # 只取消岚的测试窗，不应影响 Lumi 的测试窗
            self.assertTrue(persona_lab_core.cancel_lab_generation(win_a["id"]))
            ev_a, ev_c = await asyncio.gather(t_a, t_c)

        done_a = next(e for e in ev_a if e["type"] == "done")
        done_c = next(e for e in ev_c if e["type"] == "done")
        self.assertEqual(done_a["status"], "cancelled")
        self.assertEqual(done_c["status"], "ok")
        self.assertIn(win_c["id"], done_c["message"]["content"])

        # 复制配置创建新窗口（不复制消息）
        cloned = await persona_lab_core.clone_lab_window(win_c["id"])
        self.assertNotEqual(cloned["id"], win_c["id"])
        self.assertEqual(cloned["persona_id"], "connor")
        self.assertEqual(cloned["config_snapshot"]["model_key"], "HTTP-Test")
        self.assertEqual(len(await persona_lab_core.list_lab_messages(cloned["id"])), 0)

        # 服务重启恢复：running 降级为 paused
        async with database.get_db() as db:
            await db.execute("UPDATE persona_lab_windows SET status='running' WHERE id=?", (win_c["id"],))
            await db.commit()
        recovered = await persona_lab_core.recover_interrupted_lab_windows()
        self.assertEqual(recovered, 1)
        after = await persona_lab_core.get_lab_window(win_c["id"])
        self.assertEqual(after["status"], "paused")

    def test_http_routes_smoke(self):
        app = FastAPI()
        app.include_router(persona_lab_router)
        client = TestClient(app)

        resp = client.get("/api/persona-lab/personas")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertGreaterEqual(len(body["personas"]), 2)
        self.assertTrue(any(m["model_key"] == "Unverified-CLI" and not m["allowed_in_lab"] for m in body["models"]))

        create_resp = client.post(
            "/api/persona-lab/windows",
            json={"persona_id": "aion", "title": "API测试窗", "config_overrides": {"model_key": "HTTP-Test"}},
        )
        self.assertEqual(create_resp.status_code, 200)
        wid = create_resp.json()["window"]["id"]

        clone_resp = client.post(f"/api/persona-lab/windows/{wid}/clone", json={"title": "API克隆窗"})
        self.assertEqual(clone_resp.status_code, 200)
        self.assertNotEqual(clone_resp.json()["window"]["id"], wid)

        bad_resp = client.post(
            "/api/persona-lab/windows",
            json={"persona_id": "aion", "config_overrides": {"model_key": "Gemini-CLI-Blocked"}},
        )
        self.assertEqual(bad_resp.status_code, 400)

    async def test_system_capabilities_default_off_and_explicit_toggle(self):
        # 1. 新建测试窗口默认关闭系统能力（岚与 Lumi 一致）
        win_aion_off = await persona_lab_core.create_lab_window(
            "aion", config_overrides={"model_key": "Codex-Test", "include_memory_recall": False}
        )
        win_connor_off = await persona_lab_core.create_lab_window(
            "connor", config_overrides={"model_key": "HTTP-Test", "include_memory_recall": False}
        )
        self.assertIs(win_aion_off["config_snapshot"]["include_system_capabilities"], False)
        self.assertIs(win_connor_off["config_snapshot"]["include_system_capabilities"], False)

        # 关闭系统能力时，Codex 调用携带 _isolated_companion=True，不再宣称已授权【系统能力】块
        _, meta_off, _, _ = persona_lab_core._build_provider_call_args(
            win_aion_off, win_aion_off["config_snapshot"]
        )
        self.assertIs(meta_off.get("_isolated_companion"), True)
        dev_off, _ = ai_providers._split_codex_chat_messages(
            [{"role": "system", "content": "人设"}],
            isolated_companion=bool(meta_off.get("_isolated_companion")),
        )
        self.assertNotIn("持续授权", dev_off)

        # 2. 关闭系统能力时，上下文不注入 [系统能力] 块、健康数据与正在播放音乐，但保留人设与准确时间
        aion_adapter = persona_lab_core.get_persona_adapter("aion")
        connor_adapter = persona_lab_core.get_persona_adapter("connor")
        health_called = {"n": 0}
        now_playing_called = {"n": 0}

        async def _fake_health():
            health_called["n"] += 1
            return "\n\n[用户健康数据]\n心率:80"

        async def _fake_now_playing():
            now_playing_called["n"] += 1
            return "[正在播放]\n测试歌曲"

        with (
            patch.object(persona_lab_adapters, "build_health_summary", _fake_health),
            patch.object(persona_lab_adapters, "build_now_playing_block", _fake_now_playing),
        ):
            ctx_aion_off = await aion_adapter.build_turn_context(
                window=win_aion_off,
                lab_messages=[{"role": "user", "content": "你好"}],
                user_content="你好",
                effective_config=win_aion_off["config_snapshot"],
            )
            ctx_connor_off = await connor_adapter.build_turn_context(
                window=win_connor_off,
                lab_messages=[{"role": "user", "content": "你好"}],
                user_content="你好",
                effective_config=win_connor_off["config_snapshot"],
            )

        aion_off_text = "\n".join(str(m.get("content") or "") for m in ctx_aion_off.messages)
        connor_off_text = "\n".join(str(m.get("content") or "") for m in ctx_connor_off.messages)
        self.assertNotIn("[系统能力]", aion_off_text)
        self.assertNotIn("【当前日程列表】", aion_off_text)
        self.assertNotIn("[用户健康数据]", aion_off_text)
        self.assertNotIn("[正在播放]", aion_off_text)
        self.assertIn("系统当前的准确时间是", aion_off_text)
        self.assertNotIn("[系统能力]", connor_off_text)
        self.assertNotIn("【当前日程列表】", connor_off_text)
        self.assertNotIn("[正在播放]", connor_off_text)
        self.assertIn("系统当前的准确时间是", connor_off_text)
        self.assertEqual(health_called["n"], 0)
        self.assertEqual(now_playing_called["n"], 0)

        # 兼容老快照（不含 include_system_capabilities 键）：默认仍按关闭处理
        legacy_snapshot = dict(win_aion_off["config_snapshot"])
        legacy_snapshot.pop("include_system_capabilities", None)
        ctx_legacy = await aion_adapter.build_turn_context(
            window=win_aion_off,
            lab_messages=[{"role": "user", "content": "你好"}],
            user_content="你好",
            effective_config=legacy_snapshot,
        )
        legacy_text = "\n".join(str(m.get("content") or "") for m in ctx_legacy.messages)
        self.assertNotIn("[系统能力]", legacy_text)

        # 3. 显式开启系统能力后，恢复注入 [系统能力] 块并恢复正常 Codex 开发指令
        win_aion_on = await persona_lab_core.update_lab_window_config(
            win_aion_off["id"], {"include_system_capabilities": True}
        )
        self.assertIs(win_aion_on["config_snapshot"]["include_system_capabilities"], True)
        _, meta_on, _, _ = persona_lab_core._build_provider_call_args(
            win_aion_on, win_aion_on["config_snapshot"]
        )
        self.assertNotIn("_isolated_companion", meta_on)
        dev_on, _ = ai_providers._split_codex_chat_messages(
            [{"role": "system", "content": "人设"}],
            isolated_companion=bool(meta_on.get("_isolated_companion")),
        )
        self.assertIn("持续授权你使用【系统能力】中列出的能力", dev_on)

        with (
            patch.object(persona_lab_adapters, "build_health_summary", _fake_health),
            patch.object(persona_lab_adapters, "build_now_playing_block", _fake_now_playing),
        ):
            ctx_aion_on = await aion_adapter.build_turn_context(
                window=win_aion_on,
                lab_messages=[{"role": "user", "content": "你好"}],
                user_content="你好",
                effective_config=win_aion_on["config_snapshot"],
            )
        aion_on_text = "\n".join(str(m.get("content") or "") for m in ctx_aion_on.messages)
        self.assertIn("[系统能力]", aion_on_text)
        self.assertIn("[用户健康数据]", aion_on_text)
        self.assertIn("[正在播放]", aion_on_text)
        self.assertEqual(health_called["n"], 1)
        self.assertEqual(now_playing_called["n"], 1)

        # 4. 原时空模式默认关闭系统能力与当下实时近况、开启分支前记忆与节点历史时间，但允许手动覆盖调整
        tt_default_snap = persona_lab_core.resolve_effective_config(
            aion_adapter.get_formal_config(),
            {"model_key": "HTTP-Test", "time_travel_mode": "original", "scene_anchor_ts": 1755005400.0},
            persona_id="aion",
        )
        self.assertIs(tt_default_snap["include_system_capabilities"], False)
        self.assertIs(tt_default_snap["include_live_context"], False)
        self.assertEqual(tt_default_snap["memory_recall_mode"], "branch_cutoff")
        self.assertEqual(tt_default_snap["scene_time_mode"], "branch_anchor")

        tt_manual_snap = persona_lab_core.resolve_effective_config(
            aion_adapter.get_formal_config(),
            {
                "model_key": "HTTP-Test",
                "time_travel_mode": "original",
                "scene_anchor_ts": 1755005400.0,
                "include_system_capabilities": True,
                "scene_time_mode": "current",
            },
            persona_id="aion",
        )
        self.assertIs(tt_manual_snap["include_system_capabilities"], True)
        self.assertEqual(tt_manual_snap["scene_time_mode"], "current")


if __name__ == "__main__":
    unittest.main()
