import json
import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
import ai_providers
import system_logs


class SystemLogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = patch.object(system_logs, "LOG_DB_PATH", Path(folder.name) / "logs.db")
        db.start()
        self.addCleanup(db.stop)
        broadcast = patch.object(system_logs, "_broadcast", new=AsyncMock())
        broadcast.start()
        self.addCleanup(broadcast.stop)

    async def test_background_provider_call_records_prompt_and_usage(self):
        async def respond(request):
            return httpx.Response(200, text='data: ' + json.dumps({
                "choices": [{"delta": {"content": "hello"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
            }) + '\n\ndata: [DONE]\n\n')

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
        meta = {}
        with patch("ai_providers.httpx.AsyncClient", return_value=client):
            chunks = [c async for c in ai_providers.call_siliconflow(
                [{"role": "user", "content": "wake up"}], "test-model", meta)]
        self.assertEqual(chunks, ["hello"])
        self.assertIn("system_log_id", meta)
        from system_logs import list_logs
        entry = next(e for e in list_logs() if e["log_id"] == meta["system_log_id"])
        self.assertEqual(entry["status"], "success")
        self.assertEqual(entry["usage"]["total_tokens"], 14)
        self.assertEqual(entry["prompt_messages"][0]["content"], "wake up")

    async def test_persistence_retention_and_chat_details_share_one_entry(self):
        self.assertEqual(system_logs.LIMIT, 100)
        for i in range(105):
            system_logs.save_log({"log_id": str(i), "started_at": i, "status": "success"})
        entries = system_logs.list_logs()
        self.assertEqual(len(entries), 100)
        self.assertEqual([entries[0]["log_id"], entries[-1]["log_id"]], ["104", "5"])
        system_logs.enrich_debug({"usage": {"system_log_id": "104"}, "recall_topic": "wake"})
        app = FastAPI()
        app.include_router(system_logs.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            entries = (await client.get("/api/system-logs")).json()
            self.assertEqual(len(entries), 100)
            self.assertEqual(entries[0]["recall_topic"], "wake")
            self.assertEqual((await client.delete("/api/system-logs")).status_code, 200)
            self.assertEqual((await client.get("/api/system-logs")).json(), [])

    async def test_retention_is_grouped_per_room(self):
        for i in range(105):
            system_logs.save_log({"log_id": f"p{i}", "started_at": i, "status": "success"})
        for i in range(105):
            system_logs.save_log({"log_id": f"r{i}", "room_id": "r1", "started_at": 1000 + i, "status": "success"})
        with system_logs._connect() as db:
            total = db.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
        self.assertEqual(total, 200)
        room = system_logs.list_logs("r1")
        self.assertEqual(len(room), 100)
        self.assertEqual([room[0]["log_id"], room[-1]["log_id"]], ["r104", "r5"])
        everything = system_logs.list_logs()
        self.assertEqual(len(everything), 100)
        self.assertEqual(everything[0]["log_id"], "r104")

    async def test_legacy_table_gains_room_column_and_backfills(self):
        legacy = Path(tempfile.mkdtemp()) / "legacy.db"
        con = sqlite3.connect(legacy)
        con.execute("CREATE TABLE logs (id TEXT PRIMARY KEY, started REAL, payload TEXT)")
        con.execute("INSERT INTO logs VALUES (?,?,?)",
                    ("old1", 1, json.dumps({"log_id": "old1", "room_id": "r9", "started_at": 1})))
        con.execute("INSERT INTO logs VALUES (?,?,?)",
                    ("old2", 2, json.dumps({"log_id": "old2", "started_at": 2})))
        con.commit()
        con.close()
        with patch.object(system_logs, "LOG_DB_PATH", legacy):
            self.assertEqual([e["log_id"] for e in system_logs.list_logs("r9")], ["old1"])
            self.assertEqual([e["log_id"] for e in system_logs.list_logs()], ["old2", "old1"])
        with sqlite3.connect(legacy) as con:
            columns = [row[1] for row in con.execute("PRAGMA table_info(logs)")]
        self.assertIn("room", columns)

    async def test_enrich_debug_keeps_room_column_in_sync(self):
        system_logs.save_log({"log_id": "x1", "started_at": 1, "room_id": "r1", "status": "success"})
        system_logs.enrich_debug({"usage": {"system_log_id": "x1"}, "recall_topic": "wake"})
        with system_logs._connect() as db:
            room = db.execute("SELECT room FROM logs WHERE id = 'x1'").fetchone()[0]
        self.assertEqual(room, "r1")
        self.assertEqual(system_logs.list_logs("r1")[0]["recall_topic"], "wake")

    async def test_room_keeps_each_kitchen_call_and_enrichment_preserves_dispatched_prompts(self):
        import kitchen_chat
        from capabilities import build_capability_prompt_items, format_ability_block
        sent = []
        def client(*args, **kwargs):
            def respond(request):
                sent.append(json.loads(request.content)["messages"])
                reply = "[KITCHEN:查看]" if len(sent)==1 else "库存看好啦。"
                delta = {"choices":[{"delta":{"content":reply},"finish_reason":"stop"}]}
                return httpx.Response(200,text="data: "+json.dumps(delta)+"\n\ndata: [DONE]\n\n")
            return real_client(transport=httpx.MockTransport(respond))
        real_client = httpx.AsyncClient
        room = "test-room"
        meta = {"_room_log":{"room_id":room,"actor":"aion","msg_id":"same-reply"}}
        snapshot = dict(enabled=True,epoch=1,items=[],menus=[],proposals=[],preferences={},pending=[],errors=[])
        def generate(messages):
            return ai_providers.stream_ai(messages,"test-model",meta)
        with patch.dict(ai_providers.MODELS,{"test-model":{"provider":"siliconflow","model":"test"}}), \
             patch.object(ai_providers.httpx,"AsyncClient",side_effect=client), \
             patch.object(ai_providers,"with_current_device_context",side_effect=lambda msgs:msgs+[{"role":"user","content":"当前设备样例"}]), \
             patch.object(kitchen_chat.kitchen,"enabled",return_value=True), \
             patch.object(kitchen_chat.kitchen,"state",AsyncMock(return_value=snapshot)), \
             patch.object(kitchen_chat.kitchen,"snapshot",AsyncMock(return_value=snapshot)), \
             patch("kitchen_sentinel.flush_pending",AsyncMock()):
            with patch("capabilities.is_capability_enabled", side_effect=lambda name: name in {"cam_check", "schedule"}):
                abilities = await build_capability_prompt_items("用户", include_kitchen=True)
            messages = [
                {"role":"user","content":format_ability_block(abilities)},
                {"role":"assistant","content":"好的，需要时我会使用这些指令。"},
                {"role":"user","content":"今天吃啥？"},
            ]
            text = "".join([s async for s in kitchen_chat.chat_stream(
                messages,generate,actor="aion",scope="chatroom",
                parent_id=room,query="今天吃啥？",queue=asyncio.Queue(),state={})])
        self.assertEqual(text,"库存看好啦。")
        queue, manager = asyncio.Queue(), AsyncMock()
        await system_logs.emit_chat_debug(queue,{"type":"debug","usage":meta,"prompt_messages":[],"prompt_count":0},manager)
        second,first = system_logs.list_logs(room)
        self.assertEqual([first["call_number"],second["call_number"]],[1,2])
        self.assertNotEqual(first["log_id"],second["log_id"])
        self.assertEqual([first["prompt_messages"],second["prompt_messages"]],sent)
        for dispatched in sent:
            prompt = ai_providers._build_cli_prompt(dispatched)
            self.assertEqual(prompt.count(kitchen_chat.ABILITY), 1)
            self.assertLess(prompt.index("【可用指令】"), prompt.index(kitchen_chat.ABILITY))
            self.assertLess(prompt.index(kitchen_chat.ABILITY), prompt.index("[ALARM:"))
            self.assertLess(prompt.index(kitchen_chat.ABILITY), prompt.index("今天吃啥？"))
        self.assertFalse(any("[小厨房本次查询]" in m["content"] for m in sent[0]))
        receipt_index = next(i for i,m in enumerate(sent[1]) if m["content"].startswith("[小厨房本次查询]"))
        self.assertEqual(sent[1][receipt_index - 1], {"role":"assistant","content":"[KITCHEN:查看]"})
        self.assertEqual(queue.get_nowait()["prompt_messages"],sent[1])
        self.assertEqual(manager.broadcast.await_args.args[0]["data"]["prompt_messages"],sent[1])
        self.assertEqual(system_logs.list_logs("other-room"),[])
        system_logs.clear_logs("other-room")
        self.assertEqual(len(system_logs.list_logs(room)),2)

    async def test_concurrent_cli_calls_record_their_own_final_text_and_instructions(self):
        profile = self.enterContext(tempfile.TemporaryDirectory())
        instructions = Path(profile)/"agent.md"
        instructions.write_text("角色指令",encoding="utf-8")
        @system_logs.logged_ai_call("test-cli")
        async def provider(prompt):
            yield "starting"
            await asyncio.sleep(0)
            await system_logs.record_cli_prompt("实际发送："+prompt,instructions_file=instructions,developer="工具指令")
            yield "ok"
        async def consume(value):
            return [chunk async for chunk in provider(value)]
        await asyncio.gather(consume("first"),consume("second"))
        prompts = [e["prompt_messages"] for e in system_logs.list_logs()]
        self.assertEqual({p[-1]["content"] for p in prompts},{"实际发送：first","实际发送：second"})
        self.assertTrue(all([m["content"] for m in p[:2]]==["角色指令","工具指令"] for p in prompts))

    async def test_error_chunks_exceptions_and_closed_streams_are_recorded(self):
        @system_logs.logged_ai_call("test")
        async def stream(messages, model, meta=None):
            yield "[测试错误 503] unavailable"
            raise RuntimeError("disconnected")

        with self.assertRaises(RuntimeError):
            async for _ in stream([], "test"):
                pass
        self.assertEqual(system_logs.list_logs()[0]["status"], "error")
        self.assertIn("disconnected", system_logs.list_logs()[0]["error_text"])

        @system_logs.logged_ai_call("test")
        async def cancelled(messages, model):
            yield "partial"
            await asyncio.sleep(60)

        generator = cancelled([], "test")
        self.assertEqual(await anext(generator), "partial")
        self.assertEqual(system_logs.list_logs()[0]["status"], "running")
        await generator.aclose()
        self.assertEqual(system_logs.list_logs()[0]["status"], "cancelled")

    async def test_provider_error_is_preserved_when_consumer_closes_the_stream(self):
        error_text = "[AntigravityCLI错误] ACP：语音读取失败"

        @system_logs.logged_ai_call("antigravity_acp")
        async def provider(messages, model):
            yield error_text

        generator = provider([], "test")
        self.assertEqual(await anext(generator), error_text)
        await generator.aclose()
        entry = system_logs.list_logs()[0]
        self.assertEqual(entry["status"], "error")
        self.assertEqual(entry["error_text"], error_text)

    async def test_sentinel_calls_are_logged_without_serializing_credentials(self):
        from memory import _call_sentinel_text

        async def respond(request):
            return httpx.Response(200, json={"choices": [{"message": {"content": "stay"}}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
        with patch("memory.httpx.AsyncClient", return_value=client):
            result = await _call_sentinel_text({
                "use_openai": True, "base_url": "https://example.invalid",
                "api_key": "secret-test-key", "model": "sentinel-test",
            }, "Should I wake up?")
        self.assertEqual(result, "stay")
        entries = system_logs.list_logs()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["model"], "sentinel-test")
        self.assertNotIn("secret-test-key", json.dumps(entries))

    async def test_scope_filtering_and_clearing_separates_private_and_chatroom(self):
        system_logs.save_log({"log_id": "priv1", "started_at": 1, "status": "success"})
        system_logs.save_log({"log_id": "priv_empty", "room_id": "", "started_at": 2, "status": "success"})
        system_logs.save_log({"log_id": "room_a", "room_id": "room-a", "started_at": 3, "status": "success"})
        system_logs.save_log({"log_id": "room_b", "room_id": "room-b", "started_at": 4, "status": "success"})

        app = FastAPI()
        app.include_router(system_logs.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            priv = (await client.get("/api/system-logs?scope=private")).json()
            self.assertEqual([e["log_id"] for e in priv], ["priv_empty", "priv1"])

            empty_room = (await client.get("/api/system-logs?room_id=")).json()
            self.assertEqual([e["log_id"] for e in empty_room], ["priv_empty", "priv1"])

            room_a = (await client.get("/api/system-logs?room_id=room-a")).json()
            self.assertEqual([e["log_id"] for e in room_a], ["room_a"])

            rooms_all = (await client.get("/api/system-logs?scope=chatroom")).json()
            self.assertEqual([e["log_id"] for e in rooms_all], ["room_b", "room_a"])

            mismatch = (await client.get("/api/system-logs?scope=private&room_id=room-a")).json()
            self.assertEqual(mismatch, [])

            invalid = await client.get("/api/system-logs?scope=invalid")
            self.assertEqual(invalid.status_code, 400)

            all_logs = (await client.get("/api/system-logs")).json()
            self.assertEqual([e["log_id"] for e in all_logs], ["room_b", "room_a", "priv_empty", "priv1"])

            self.assertEqual((await client.delete("/api/system-logs?scope=private")).status_code, 200)
            self.assertEqual((await client.get("/api/system-logs?scope=private")).json(), [])
            self.assertEqual(
                [e["log_id"] for e in (await client.get("/api/system-logs?scope=chatroom")).json()],
                ["room_b", "room_a"],
            )

            system_logs.save_log({"log_id": "priv2", "started_at": 5, "status": "success"})
            self.assertEqual((await client.delete("/api/system-logs?room_id=room-a")).status_code, 200)
            self.assertEqual([e["log_id"] for e in (await client.get("/api/system-logs?room_id=room-a")).json()], [])
            self.assertEqual([e["log_id"] for e in (await client.get("/api/system-logs?scope=private")).json()], ["priv2"])
            self.assertEqual([e["log_id"] for e in (await client.get("/api/system-logs?room_id=room-b")).json()], ["room_b"])

            self.assertEqual((await client.delete("/api/system-logs?scope=chatroom")).status_code, 200)
            self.assertEqual((await client.get("/api/system-logs?scope=chatroom")).json(), [])
            self.assertEqual([e["log_id"] for e in (await client.get("/api/system-logs?scope=private")).json()], ["priv2"])

    async def test_room_log_context_binds_and_clears_over_generation(self):
        from types import SimpleNamespace

        @system_logs.logged_ai_call("test")
        async def stream(messages, model, meta=None):
            yield "ok"

        with system_logs.room_log_context("room-ctx"):
            _ = [c async for c in stream([], "m-ctx")]

        fake_gen = SimpleNamespace(surface="chatroom", target="room-gen")
        with patch("generation_control.current_generation", return_value=fake_gen):
            _ = [c async for c in stream([], "m-gen")]
            with system_logs.room_log_context(None):
                _ = [c async for c in stream([], "m-private-override")]
                with system_logs.room_log_context("room-inner"):
                    _ = [c async for c in stream([], "m-inner")]
            _ = [c async for c in stream([], "m-gen-after")]

        self.assertEqual([e["model"] for e in system_logs.list_logs("room-ctx")], ["m-ctx"])
        self.assertEqual([e["model"] for e in system_logs.list_logs("room-inner")], ["m-inner"])
        self.assertEqual([e["model"] for e in system_logs.list_logs("room-gen")], ["m-gen-after", "m-gen"])
        priv = system_logs.list_logs(scope="private")
        self.assertEqual([e["model"] for e in priv], ["m-private-override"])
        self.assertNotIn("room_id", priv[0])

    async def test_schedule_broadcast_trigger_debug_room_id(self):
        import schedule

        broadcast = AsyncMock()
        with patch.object(schedule.manager, "broadcast", broadcast):
            await schedule._broadcast_trigger_debug(
                msg_id="m_priv",
                model_key="test-model",
                usage_meta=None,
                prompt_messages=[{"role": "user", "content": "hi"}],
            )
            priv_payload = broadcast.await_args_list[-1].args[0]["data"]
            self.assertNotIn("room_id", priv_payload)

            await schedule._broadcast_trigger_debug(
                msg_id="m_room",
                model_key="test-model",
                usage_meta=None,
                prompt_messages=[{"role": "user", "content": "hi"}],
                room_id="room-1",
            )
            room_payload = broadcast.await_args_list[-1].args[0]["data"]
            self.assertEqual(room_payload["room_id"], "room-1")

    async def test_normal_requests_record_runtime_info_generation_params_and_redaction(self):
        from system_logs import list_logs

        async def sf_respond(request):
            body = json.loads(request.content.decode("utf-8"))
            self.assertEqual(body["temperature"], 0.42)
            self.assertEqual(body["max_tokens"], 2048)
            return httpx.Response(200, text="\n".join([
                "data: " + json.dumps({
                    "id": "chatcmpl-99",
                    "model": "deepseek-ai/DeepSeek-V3",
                    "system_fingerprint": "fp_sf_01",
                    "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
                }),
                "data: [DONE]",
                "",
            ]))

        sf_client = httpx.AsyncClient(transport=httpx.MockTransport(sf_respond), trust_env=False)
        sf_meta = {}
        with patch("ai_providers.httpx.AsyncClient", return_value=sf_client), \
             patch("ai_providers.get_key", return_value="sk-secret-sf-token"):
            chunks = [c async for c in ai_providers.call_siliconflow(
                [{"role": "user", "content": "hello"}],
                "deepseek-ai/DeepSeek-V3",
                sf_meta,
                temperature=0.42,
                max_tokens=2048,
            )]
        self.assertEqual(chunks, ["hi"])
        sf_entry = next(e for e in list_logs() if e["log_id"] == sf_meta["system_log_id"])
        self.assertEqual(sf_entry["runtime_info"]["provider"], "siliconflow")
        self.assertEqual(sf_entry["runtime_info"]["model_version"], "unknown")
        self.assertEqual(sf_entry["runtime_info"]["model_version_status"], "unknown")
        self.assertEqual(sf_entry["runtime_info"]["response_model"], "deepseek-ai/DeepSeek-V3")
        self.assertEqual(sf_entry["runtime_info"]["system_fingerprint"], "fp_sf_01")
        self.assertEqual(sf_entry["runtime_info"]["response_id"], "chatcmpl-99")
        self.assertEqual(sf_entry["generation_params"]["fields"]["temperature"], {"status": "sent", "value": 0.42})
        self.assertEqual(sf_entry["generation_params"]["fields"]["max_tokens"], {"status": "sent", "value": 2048})
        self.assertEqual(sf_entry["generation_params"]["fields"]["top_p"]["status"], "unsupported")
        self.assertEqual(sf_entry["generation_params"]["fields"]["reasoning_effort"]["status"], "unsupported")

        sf_client_unsent = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text="data: " + json.dumps({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}) + "\n\ndata: [DONE]\n\n")
        ), trust_env=False)
        sf_meta_unsent = {}
        with patch("ai_providers.httpx.AsyncClient", return_value=sf_client_unsent), \
             patch("ai_providers.get_key", return_value="sk-secret-sf-token"):
            _ = [c async for c in ai_providers.call_siliconflow([{"role": "user", "content": "hi"}], "m", sf_meta_unsent)]
        unsent_entry = next(e for e in list_logs() if e["log_id"] == sf_meta_unsent["system_log_id"])
        self.assertEqual(unsent_entry["generation_params"]["fields"]["temperature"]["status"], "not_sent")
        self.assertEqual(unsent_entry["generation_params"]["fields"]["max_tokens"]["status"], "not_sent")

        async def gem_respond(request):
            return httpx.Response(200, text="\n".join([
                "data: " + json.dumps({
                    "modelVersion": "gemini-2.5-pro-002",
                    "responseId": "resp_gem_1",
                    "candidates": [{"content": {"parts": [{"text": "gem ok"}]}}],
                    "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5},
                }),
                "",
            ]))

        gem_client = httpx.AsyncClient(transport=httpx.MockTransport(gem_respond), trust_env=False)
        gem_meta = {}
        with patch("ai_providers.httpx.AsyncClient", return_value=gem_client), \
             patch("ai_providers.get_key", return_value="AIzaSySecretKey123456"):
            gem_chunks = [c async for c in ai_providers.call_gemini(
                [{"role": "user", "content": "ping"}],
                "gemini-2.5-pro",
                gem_meta,
                temperature=0.6,
            )]
        self.assertEqual(gem_chunks, ["gem ok"])
        gem_entry = next(e for e in list_logs() if e["log_id"] == gem_meta["system_log_id"])
        self.assertEqual(gem_entry["runtime_info"]["model_version"], "gemini-2.5-pro-002")
        self.assertEqual(gem_entry["runtime_info"]["model_version_status"], "available")
        self.assertNotIn("AIzaSySecretKey123456", json.dumps(gem_entry, ensure_ascii=False))
        self.assertIn("key=%2A%2A%2A", gem_entry["runtime_info"]["endpoint"])

    async def test_private_chat_text_commands_async_backfill_and_temperature_forwarding(self):
        import ast
        from routes import chat as chat_routes
        from system_logs import collect_turn_tools, list_logs, save_log

        # 确认 chat.py 中所有 stream_ai 调用均传入 temperature（关键字或第 4 个位置参数）
        chat_src = Path(chat_routes.__file__).read_text(encoding="utf-8")
        chat_tree = ast.parse(chat_src)
        stream_ai_calls = []
        for node in ast.walk(chat_tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "stream_ai":
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                has_temp = ("temperature" in kw_names) or (len(node.args) >= 4)
                stream_ai_calls.append((node.lineno, has_temp))
        self.assertGreaterEqual(len(stream_ai_calls), 2)
        for lineno, has_temp in stream_ai_calls:
            self.assertTrue(has_temp, f"chat.py:{lineno} stream_ai missing temperature")
        # 发送、编辑重发、重新生成都把请求里的 temperature 交给回复核心，核心原样转给模型线路
        # （B1 之前这里数两份副本里的 getattr 写法）；三个入口实际转到模型的值由 test_private_reply_entries 验证。
        turns = [node for node in ast.walk(chat_tree)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_PrivateTurn"]
        self.assertEqual(len(turns), 3)
        for node in turns:
            self.assertIn("temperature", {kw.arg for kw in node.keywords}, f"chat.py:{node.lineno}")
        self.assertEqual(chat_src.count("temperature=turn.temperature"), 1)

        log_id = "priv_txt_1"
        save_log({
            "log_id": log_id,
            "source": "chat",
            "room_id": None,
            "model": "test-model",
            "status": "success",
            "started_at": 100.0,
            "finished_at": 101.0,
            "duration_ms": 1000.0,
            "tool_executions": [],
        })

        turn_tools = []
        with collect_turn_tools(turn_tools):
            finalized, call_map = await chat_routes._finalize_private_turn_tools(
                raw_model_output="好呀，我记下了。[MEMORY:用户喜欢冰美式] 我查下天气[WEATHER:杭州]",
                usage_meta={"system_log_id": log_id},
                ai_msg_id="msg_ai_1",
                turn_id="turn_priv_1",
                turn_tools=turn_tools,
                kitchen_state={"tool_records": [{
                    "call_id": "kitchen_1",
                    "mechanism": "text_command",
                    "tool_name": "kitchen",
                    "raw_command": "[KITCHEN:查看]",
                    "parsed_action": "kitchen_menu",
                    "arguments": {"scope": "private"},
                    "result": "今日菜单：冰美式",
                    "status": "success",
                    "sequence": 1,
                }]},
                music_cards=None,
                luckin_results=None,
                lounge_visits=None,
                saved_memories=[{"id": "mem_1", "memory_kind": "preference", "content": "用户喜欢冰美式"}],
                supervision_command=None,
                has_error=False,
            )

        self.assertEqual(len(finalized), 3)
        mem_rec = next(r for r in finalized if r["tool_name"] == "memory_write")
        self.assertEqual(mem_rec["mechanism"], "text_command")
        self.assertEqual(mem_rec["raw_command"], "[MEMORY:用户喜欢冰美式]")
        self.assertEqual(mem_rec["parsed_action"], "write_memory")
        self.assertEqual(mem_rec["status"], "success")
        self.assertEqual(mem_rec["result"]["id"], "mem_1")

        weather_rec = next(r for r in finalized if r["tool_name"] == "weather")
        self.assertEqual(weather_rec["raw_command"], "[WEATHER:杭州]")
        self.assertEqual(weather_rec["arguments"], {"city": "杭州"})
        self.assertEqual(weather_rec["status"], "pending")

        fake_cur = AsyncMock()
        fake_cur.fetchall = AsyncMock(return_value=[])
        fake_db = AsyncMock()
        fake_db.execute = AsyncMock(return_value=fake_cur)
        fake_db_ctx = AsyncMock()
        fake_db_ctx.__aenter__ = AsyncMock(return_value=fake_db)
        fake_db_ctx.__aexit__ = AsyncMock(return_value=False)

        with patch.object(chat_routes, "query_amap_weather_for_cities", new=AsyncMock(return_value="杭州：晴 24°C")), \
             patch.object(chat_routes, "get_db", return_value=fake_db_ctx), \
             patch.object(chat_routes, "load_worldbook", return_value={"ai_name": "Aion", "user_name": "用户"}), \
             patch.object(chat_routes, "load_codex_custom_instructions", return_value=""), \
             patch.object(chat_routes.manager, "any_tts_enabled", return_value=False), \
             patch.object(chat_routes, "stream_ai") as mock_stream:
            async def _empty_stream(*args, **kwargs):
                if False:
                    yield ""
            mock_stream.side_effect = _empty_stream
            await chat_routes.perform_weather_check(
                "conv_1",
                "test-model",
                ["杭州"],
                source_log_id=log_id,
                call_id=call_map["weather"],
                turn_id="turn_priv_1",
            )

        updated = next(e for e in list_logs() if e["log_id"] == log_id)
        updated_weather = next(r for r in updated["tool_executions"] if r["call_id"] == call_map["weather"])
        self.assertEqual(updated_weather["status"], "success")
        self.assertEqual(updated_weather["result"], "杭州：晴 24°C")

    async def test_mcp_read_write_approval_and_failure_logging(self):
        import mcp_approvals
        import mcp_chat
        from system_logs import collect_turn_tools, list_logs, save_log

        srv = {
            "name": "notes",
            "enabled": True,
            "chat_read_grants": {"aion": ["notes_list"]},
            "chat_write_grants": {"aion": ["notes_add"]},
        }
        tools_meta = [
            {"name": "notes_list", "description": "list notes", "inputSchema": {"type": "object", "properties": {"tag": {"type": "string"}}}},
            {"name": "notes_add", "description": "add note", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
        ]

        # 1) MCP 只读成功
        turn_tools = []
        with collect_turn_tools(turn_tools), \
             patch.object(mcp_chat, "is_capability_enabled", return_value=True), \
             patch.object(mcp_chat.mcp_manager, "list_servers", return_value=[srv]), \
             patch.object(mcp_chat.mcp_manager, "connect", new=AsyncMock(return_value=tools_meta)), \
             patch.object(mcp_chat.mcp_manager, "call_tool", new=AsyncMock(return_value={"ok": True, "items": ["a", "b"]})), \
             patch.object(mcp_chat, "_select_read_tool", new=AsyncMock(return_value=("notes_list", {"tag": "work"}))):
            res = await mcp_chat.maybe_read_mcp_context("帮我查 @notes 里的工作笔记", "m1", actor="aion")
        self.assertIn("[MCP 读取回执：notes / notes_list]", res)
        self.assertEqual(len(turn_tools), 1)
        self.assertEqual(turn_tools[0]["mechanism"], "mcp")
        self.assertEqual(turn_tools[0]["status"], "success")
        self.assertEqual(turn_tools[0]["arguments"], {"tag": "work"})

        # 2) MCP 读取失败 + Bearer token 脱敏
        err_tools = []
        with collect_turn_tools(err_tools), \
             patch.object(mcp_chat, "is_capability_enabled", return_value=True), \
             patch.object(mcp_chat.mcp_manager, "list_servers", return_value=[srv]), \
             patch.object(mcp_chat.mcp_manager, "connect", new=AsyncMock(return_value=tools_meta)), \
             patch.object(mcp_chat.mcp_manager, "call_tool", new=AsyncMock(side_effect=RuntimeError("auth failed: Bearer secret_jwt_xyz"))), \
             patch.object(mcp_chat, "_select_read_tool", new=AsyncMock(return_value=("notes_list", {"tag": "work"}))):
            err_res = await mcp_chat.maybe_read_mcp_context("查 @notes", "m1", actor="aion")
        self.assertIn("本次读取失败", err_res)
        self.assertEqual(err_tools[0]["status"], "error")
        self.assertNotIn("secret_jwt_xyz", err_tools[0]["error"])
        self.assertIn("***", err_tools[0]["error"])

        # 3) MCP 写入提案 + 审批执行后回填日志
        active_entry = {
            "log_id": "mcp_write_log_1",
            "source": "chat",
            "room_id": None,
            "model": "m1",
            "status": "success",
            "started_at": 200.0,
            "finished_at": 201.0,
            "duration_ms": 1000.0,
            "tool_executions": [],
        }
        save_log(active_entry)
        staged_items = []

        async def _fake_select_write(*args, **kwargs):
            trace = mcp_chat._chooser_trace_ctx.get()
            if isinstance(trace, dict):
                trace["meta"] = {"system_log_id": "mcp_write_log_1"}
                trace["raw_choice"] = '{"tool":"notes_add","arguments":{"text":"买牛奶"}}'
            return "notes_add", {"text": "买牛奶"}

        async def _fake_stage(**kwargs):
            item = mcp_approvals.PendingWrite(
                approval_id="apr_test_1",
                nonce="n1",
                created_at=200.5,
                **kwargs,
            )
            staged_items.append(item)
            return item

        token = system_logs._active_call.set(active_entry)
        write_tools = []
        try:
            with collect_turn_tools(write_tools), \
                 patch.object(mcp_chat, "is_capability_enabled", return_value=True), \
                 patch.object(mcp_chat.mcp_manager, "list_servers", return_value=[srv]), \
                 patch.object(mcp_chat.mcp_manager, "connect", new=AsyncMock(return_value=tools_meta)), \
                 patch.object(mcp_chat, "_select_read_tool", side_effect=_fake_select_write), \
                 patch.object(mcp_chat.approval_registry, "stage", side_effect=_fake_stage):
                msg = await mcp_chat.maybe_stage_mcp_write(
                    "帮我用 @notes 记一下买牛奶", "m1", actor="aion", scope_type="private", scope_id="c1",
                )
        finally:
            system_logs._active_call.reset(token)

        self.assertIn("[MCP 写入待确认]", msg)
        self.assertEqual(len(staged_items), 1)
        self.assertEqual(staged_items[0].source_log_id, "mcp_write_log_1")
        staged_entry = next(e for e in list_logs() if e["log_id"] == "mcp_write_log_1")
        self.assertEqual(staged_entry["tool_executions"][0]["status"], "staged")

        with patch.object(mcp_approvals, "is_capability_enabled", return_value=True), \
             patch.object(mcp_approvals.mcp_manager, "list_servers", return_value=[srv]), \
             patch.object(mcp_approvals.mcp_manager, "connect", new=AsyncMock(return_value=tools_meta)), \
             patch.object(mcp_approvals.mcp_manager, "call_tool", new=AsyncMock(return_value=[{"type": "text", "text": "written ok"}])):
            exec_res = await mcp_approvals.execute_approved_write(staged_items[0])
        self.assertEqual(exec_res, "written ok")
        done_entry = next(e for e in list_logs() if e["log_id"] == "mcp_write_log_1")
        self.assertEqual(done_entry["tool_executions"][0]["status"], "success")
        self.assertEqual(done_entry["tool_executions"][0]["result"], "written ok")

    async def test_playground_standard_tool_calls_multi_round_and_failure(self):
        from routes import playground as pg
        from system_logs import list_logs

        req = pg.RunRequest(server="demo_srv", instruction="去看看并汇报", conv_id="c1", model="pg-test")
        model_cfg = {"provider": "custom_openai", "model": "gpt-tool-test"}
        tools_spec = [{"type": "function", "function": {"name": "read_board", "parameters": {"type": "object"}}}]

        round_responses = [
            {
                "id": "pg_resp_1",
                "model": "gpt-tool-test-v2",
                "system_fingerprint": "fp_pg_1",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "choices": [{
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {"id": "call_ok_1", "type": "function", "function": {"name": "read_board", "arguments": '{"page": 1}'}},
                            {"id": "call_fail_2", "type": "function", "function": {"name": "bad_tool", "arguments": '{"bad": true}'}},
                        ],
                    }
                }],
            },
            {
                "id": "pg_resp_2",
                "model": "gpt-tool-test-v2",
                "system_fingerprint": "fp_pg_1",
                "usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24},
                "choices": [{"message": {"content": "我看完了，第一个成功，第二个失败了。", "tool_calls": None}}],
            },
        ]

        async def _mock_call_tool(srv_name, tool_name, args):
            if tool_name == "bad_tool":
                raise RuntimeError("tool crashed api_key=sk-playground-secret")
            return [{"text": "post1"}, {"text": "post2"}]

        real_async_client = httpx.AsyncClient
        with patch.object(pg.mcp_manager, "is_connected", return_value=True), \
             patch.object(pg.mcp_manager, "get_tools_for_ai", return_value=tools_spec), \
             patch.object(pg.mcp_manager, "call_tool", side_effect=_mock_call_tool), \
             patch.object(pg, "_get_model_cfg", return_value=model_cfg), \
             patch.object(pg, "_playground_endpoint", return_value=("https://api.example.com/v1/chat/completions?api_key=sk-url-secret", {"Authorization": "Bearer secret"})), \
             patch.object(pg, "_get_recent_chat", new=AsyncMock(return_value=[])), \
             patch.object(pg, "_get_recent_memories", new=AsyncMock(return_value=[])), \
             patch.object(pg, "load_worldbook", return_value={"ai_name": "Aion", "user_name": "用户"}), \
             patch.object(pg, "_stream_ai_text", new=AsyncMock(side_effect=AssertionError("should not stream"))), \
             patch.object(pg, "_insert_system_message", new=AsyncMock()), \
             patch.object(pg, "get_db", side_effect=lambda: AsyncMock(__aenter__=AsyncMock(return_value=AsyncMock()), __aexit__=AsyncMock(return_value=False))), \
             patch("routes.playground.httpx.AsyncClient") as client_cls:
            async def _post_handler(request):
                payload = round_responses.pop(0)
                return httpx.Response(200, json=payload)

            client_cls.side_effect = lambda *a, **kw: real_async_client(transport=httpx.MockTransport(_post_handler), trust_env=False)
            resp = await pg.run_instruction(req)
            events = []
            async for chunk in resp.body_iterator:
                events.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8"))

        full_sse = "".join(events)
        self.assertIn("我看完了", full_sse)
        pg_logs = [e for e in list_logs() if e.get("provider") == "playground_tools"]
        self.assertGreaterEqual(len(pg_logs), 2)
        first_round = next(e for e in pg_logs if e.get("tool_executions"))
        self.assertEqual(first_round["runtime_info"]["response_model"], "gpt-tool-test-v2")
        self.assertNotIn("sk-url-secret", first_round["runtime_info"]["endpoint"])
        self.assertEqual(first_round["generation_params"]["fields"]["temperature"], {"status": "sent", "value": 0.8})
        tools = first_round["tool_executions"]
        self.assertEqual(len(tools), 2)
        self.assertEqual(tools[0]["mechanism"], "tool_calls+mcp")
        self.assertEqual(tools[0]["call_id"], "call_ok_1")
        self.assertEqual(tools[0]["status"], "success")
        self.assertIn("post1", tools[0]["result"])
        self.assertEqual(tools[1]["call_id"], "call_fail_2")
        self.assertEqual(tools[1]["status"], "error")
        self.assertNotIn("sk-playground-secret", tools[1]["error"])

    def test_truncation_sanitization_and_retention_limit(self):
        from system_logs import LIMIT, build_generation_params, build_tool_execution, list_logs, save_log

        gp_unavail = build_generation_params(
            actual_sent={"temperature": 0.7},
            unavailable=("top_p",),
            unsupported=("seed", "reasoning_effort"),
        )
        self.assertEqual(gp_unavail["fields"]["temperature"], {"status": "sent", "value": 0.7})
        self.assertEqual(gp_unavail["fields"]["max_tokens"], {"status": "not_sent", "value": None})
        self.assertEqual(gp_unavail["fields"]["top_p"], {"status": "unavailable", "value": None})
        self.assertEqual(gp_unavail["fields"]["seed"], {"status": "unsupported", "value": None})

        cli_tool = build_tool_execution(
            call_id="cli_call_1",
            mechanism="cli_native",
            tool_name="view_file",
            raw_command={"tool": "view_file", "path": "/tmp/a.txt"},
            parsed_action="view_file",
            arguments={"path": "/tmp/a.txt"},
            result="ok",
            status="success",
            duration_ms=42.5,
        )
        self.assertEqual(cli_tool["mechanism"], "cli_native")
        self.assertEqual(cli_tool["status"], "success")

        huge_text = "R" * 20000
        rec = build_tool_execution(
            call_id="trunc_1",
            mechanism="tool_calls",
            tool_name="huge_tool",
            raw_command={"url": "https://x.test/path?token=my_secret_tok"},
            parsed_action="huge_tool",
            arguments={"auth": "Bearer super_secret_999"},
            result=huge_text,
            status="error",
            error="E" * 5000 + " api_key=sk-err-secret",
        )
        self.assertTrue(rec["result_truncated"])
        self.assertEqual(rec["result_original_chars"], 20000)
        self.assertLess(len(rec["result"]), 20000)
        self.assertTrue(rec["error_truncated"])
        self.assertNotIn("my_secret_tok", json.dumps(rec))
        self.assertNotIn("super_secret_999", json.dumps(rec))
        self.assertNotIn("sk-err-secret", json.dumps(rec))

        for i in range(LIMIT + 5):
            save_log({
                "log_id": f"ret_{i}",
                "source": "chat",
                "room_id": None,
                "model": "m",
                "status": "success",
                "started_at": float(i),
                "finished_at": float(i) + 0.1,
                "duration_ms": 100.0,
                "runtime_info": {"provider": "test", "model_id": "m", "model_version": "unknown"},
                "generation_params": {"fields": {"temperature": {"status": "sent", "value": 0.7}}, "actual_sent": {"temperature": 0.7}},
                "tool_executions": [rec] if i == 0 else [],
            })
        remaining = list_logs()
        self.assertEqual(len(remaining), LIMIT)
        ids = {e["log_id"] for e in remaining}
        self.assertNotIn("ret_0", ids)
        self.assertIn(f"ret_{LIMIT + 4}", ids)

    async def test_log_category_classification_and_list_backfill(self):
        from system_logs import (
            classify_log_category,
            enrich_debug,
            list_logs,
            log_category_context,
            logged_ai_call,
            save_log,
        )

        # Stack-based classification rules
        self.assertEqual(
            classify_log_category(
                {"source": "kitchen_chat.stream_with_kitchen"},
                stack_sources=["kitchen_chat.stream_with_kitchen", "routes.chat.chat_stream"],
            ),
            "chat",
        )
        self.assertEqual(
            classify_log_category(
                {"source": "kitchen_chat.stream_with_kitchen"},
                stack_sources=["kitchen_chat.stream_with_kitchen", "routes.chatroom._reply_aion"],
            ),
            "chat",
        )
        self.assertEqual(
            classify_log_category(
                {"source": "kitchen_chat.stream_with_kitchen"},
                stack_sources=["kitchen_chat.stream_with_kitchen", "kitchen_chat.generate_plan"],
            ),
            "other",
        )
        self.assertEqual(
            classify_log_category(
                {"source": "memory._call_sentinel_text", "provider": "codex_sentinel"},
                stack_sources=["memory._call_sentinel_text", "routes.chatroom._judge_ambient_voice"],
            ),
            "sentinel",
        )
        self.assertEqual(
            classify_log_category(
                {"source": "memory._call_sentinel_text"},
                stack_sources=["memory._call_sentinel_text", "life_diary.process_batch"],
            ),
            "memory",
        )
        self.assertEqual(
            classify_log_category(
                {"source": "memory._call_sentinel_vision"},
                stack_sources=["memory._call_sentinel_vision", "camera._observe"],
            ),
            "proactive",
        )
        self.assertEqual(
            classify_log_category(
                {"source": "memory._call_sentinel_vision"},
                stack_sources=["memory._call_sentinel_vision", "routes.chat.chat_stream"],
            ),
            "chat",
        )
        self.assertEqual(
            classify_log_category(
                {"source": "chatroom.simple_connor_cli_call"},
                stack_sources=["chatroom.simple_connor_cli_call", "english_corner._call_actor"],
            ),
            "other",
        )
        self.assertEqual(
            classify_log_category(
                {"source": "chatroom.simple_connor_cli_call"},
                stack_sources=["chatroom.simple_connor_cli_call", "persona_evolution.evolve"],
            ),
            "memory",
        )

        # Runtime ContextVar and explicit _log_category override
        @logged_ai_call("test_provider")
        async def _fake_call(prompt, meta=None):
            return "ok"

        with log_category_context("proactive"):
            await _fake_call("ctx check")
        await _fake_call("meta check", meta={"_log_category": "memory"})

        logs = list_logs()
        self.assertEqual(logs[0]["category"], "memory")
        self.assertEqual(logs[1]["category"], "proactive")

        # Legacy DB rows without category are backfilled dynamically by list_logs
        for log_id, extra in [
            ("legacy_chat", {"source": "routes.chatroom._stream_connor_model", "room_id": "g1"}),
            ("legacy_sentinel", {"source": "post_sentinel._call_model", "provider": "codex_sentinel"}),
            ("legacy_memory", {"source": "memory._do_digest"}),
            ("legacy_proactive", {"source": "location.content_stream"}),
            ("legacy_other", {"source": "routes.moments._ai_reply_to_moment"}),
            ("legacy_ambient", {"log_kind": "ambient_voice", "room_id": "g1"}),
            ("legacy_kitchen_chat", {"source": "kitchen_chat.stream_with_kitchen"}),
        ]:
            save_log({
                "log_id": log_id,
                "model": "m",
                "status": "success",
                "started_at": 1000.0,
                **extra,
            })

        by_id = {e["log_id"]: e for e in list_logs()}
        self.assertEqual(by_id["legacy_chat"]["category"], "chat")
        self.assertEqual(by_id["legacy_sentinel"]["category"], "sentinel")
        self.assertEqual(by_id["legacy_memory"]["category"], "memory")
        self.assertEqual(by_id["legacy_proactive"]["category"], "proactive")
        self.assertEqual(by_id["legacy_other"]["category"], "other")
        self.assertEqual(by_id["legacy_ambient"]["category"], "sentinel")
        self.assertEqual(by_id["legacy_kitchen_chat"]["category"], "other")

        enriched = enrich_debug({"log_id": "legacy_kitchen_chat", "type": "debug", "msg_id": "msg_1"})
        self.assertEqual(enriched["category"], "chat")


class SystemLogArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.log_db = self.folder / "system_logs.db"
        self.archive_db = self.folder / "system_logs_archive.db"
        db = patch.object(system_logs, "LOG_DB_PATH", self.log_db)
        db.start()
        self.addCleanup(db.stop)
        adb = patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", self.archive_db)
        adb.start()
        self.addCleanup(adb.stop)
        broadcast = patch.object(system_logs, "_broadcast", new=AsyncMock())
        broadcast.start()
        self.addCleanup(broadcast.stop)
        self.addCleanup(lambda: __import__("system_logs_archive").stop_archive_worker(2.0))

    async def test_new_log_async_tool_and_enrich_survive_cache_eviction_and_clear(self):
        import contextlib
        import system_logs_archive as arc

        @system_logs.logged_ai_call("openai_compat")
        async def _fake_call(messages, model, meta=None):
            tid = meta["system_log_id"]
            rec = system_logs.build_tool_execution(
                mechanism="mcp",
                tool_name="notes.search",
                arguments={"q": "coffee"},
                status="pending",
                log_id=tid,
            )
            system_logs.record_tool_execution(rec, log_id=tid)
            await system_logs.update_tool_execution(
                tid,
                rec["call_id"],
                status="success",
                result={"hits": ["dark roast"]},
                duration_ms=18,
                publish=False,
            )
            meta["reasoning_content"] = "先想一下咖啡偏好"
            return "这是最终回复"

        meta = {"_conv_id": "conv_alpha", "_msg_id": "msg_100"}
        await _fake_call([{"role": "user", "content": "查一下我喜欢的咖啡"}], "gpt-test", meta=meta)
        target_id = meta["system_log_id"]

        detail = arc.get_archive_log_detail(target_id)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["conv_id"], "conv_alpha")
        self.assertEqual(detail["output_text"], "这是最终回复")
        self.assertEqual(detail["reasoning_content"], "先想一下咖啡偏好")
        self.assertEqual(detail["tool_executions"][0]["status"], "success")
        self.assertEqual(detail["tool_executions"][0]["result"]["hits"], ["dark roast"])

        # 写满并超出两处各 100 条缓存（时间晚于原始日志），验证旧缓存淘汰后长期档案仍保留，且迟到更新仍能回写档案
        import time as _time
        base_ts = max(_time.time(), float(detail.get("started_at") or 0.0)) + 10.0
        for i in range(105):
            system_logs.save_log({"log_id": f"priv_fill_{i}", "started_at": base_ts + i, "status": "success"})
        for i in range(105):
            system_logs.save_log({"log_id": f"room_fill_{i}", "room_id": "room_g", "started_at": base_ts + 1000.0 + i, "status": "success"})

        with contextlib.closing(sqlite3.connect(str(self.log_db))) as con:
            priv_cnt = con.execute("SELECT COUNT(*) FROM logs WHERE room IS NULL").fetchone()[0]
            room_cnt = con.execute("SELECT COUNT(*) FROM logs WHERE room = 'room_g'").fetchone()[0]
            in_cache = con.execute("SELECT COUNT(*) FROM logs WHERE id = ?", (target_id,)).fetchone()[0]
        self.assertEqual(priv_cnt, 100)
        self.assertEqual(room_cnt, 100)
        self.assertEqual(in_cache, 0, "原始日志应已从 100 条缓存淘汰")

        # 缓存淘汰后再次更新工具与 enrich_debug
        await system_logs.update_tool_execution(
            target_id,
            detail["tool_executions"][0]["call_id"],
            status="success",
            result={"hits": ["dark roast", "latte"]},
            duration_ms=25,
            publish=False,
        )
        system_logs.enrich_debug({
            "usage": {"system_log_id": target_id},
            "conv_id": "conv_alpha",
            "final_output": "整理后的最终回复",
            "recalled_memories": [{"score": 0.91, "type": "preference", "content": "黑咖啡"}],
        })

        after_evict = arc.get_archive_log_detail(target_id)
        self.assertEqual(after_evict["final_output"], "整理后的最终回复")
        self.assertEqual(after_evict["tool_executions"][0]["result"]["hits"], ["dark roast", "latte"])
        self.assertEqual(len(after_evict["recalled_memories"]), 1)

        with contextlib.closing(sqlite3.connect(str(self.log_db))) as con:
            re_added = con.execute("SELECT COUNT(*) FROM logs WHERE id = ?", (target_id,)).fetchone()[0]
        self.assertEqual(re_added, 0, "迟到更新档案不应把已淘汰日志塞回 100 条缓存")

        # 重复写入同一 log_id 不得产生重复归档
        system_logs.save_log({**after_evict, "output_text": "重复写入更新"})
        arc.flush_archive_outbox()
        with contextlib.closing(sqlite3.connect(str(self.archive_db))) as con:
            dup_cnt = con.execute("SELECT COUNT(*) FROM log_archive WHERE id = ?", (target_id,)).fetchone()[0]
            total_arc = con.execute("SELECT COUNT(*) FROM log_archive").fetchone()[0]
        self.assertEqual(dup_cnt, 1)
        self.assertEqual(total_arc, 211)

        # 清空缓存路由只清缓存，不动长期档案
        app = FastAPI()
        app.include_router(system_logs.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            del_res = await client.delete("/api/system-logs")
            self.assertEqual(del_res.status_code, 200)
        self.assertEqual(len(system_logs.list_logs()), 0)
        still_there = arc.get_archive_log_detail(target_id)
        self.assertIsNotNone(still_there)

    async def test_persistent_outbox_crash_recovery_and_restart_worker(self):
        import contextlib
        import system_logs_archive as arc

        system_logs.save_log({
            "log_id": "crash_pending_1",
            "model": "gpt-crash",
            "started_at": 1700000100.0,
            "status": "success",
            "prompt_messages": [{"role": "user", "content": "未及归档前掉电"}],
            "output_text": "掉电前结果",
        })
        # 归档库尚未消费前，Outbox 必须已持久化任务
        self.assertFalse(self.archive_db.exists())
        with contextlib.closing(sqlite3.connect(str(self.log_db))) as con:
            pending = con.execute("SELECT COUNT(*) FROM log_archive_outbox WHERE log_id = 'crash_pending_1'").fetchone()[0]
        self.assertGreaterEqual(pending, 1)

        # 模拟重启初始化 + 后台消费恢复
        summary = arc.init_and_migrate_archive(start_worker=False)
        self.assertTrue(summary["verified"])
        detail = arc.get_archive_log_detail("crash_pending_1")
        self.assertEqual(detail["output_text"], "掉电前结果")
        with contextlib.closing(sqlite3.connect(str(self.log_db))) as con:
            remaining = con.execute("SELECT COUNT(*) FROM log_archive_outbox").fetchone()[0]
        self.assertEqual(remaining, 0)

        # 再测后台工作线程异步落盘（模拟重启后继续运行）
        system_logs.save_log({
            "log_id": "worker_live_2",
            "model": "gpt-live",
            "started_at": 1700000200.0,
            "status": "success",
        })
        arc.start_archive_worker()
        try:
            deadline = asyncio.get_running_loop().time() + 3.0
            while asyncio.get_running_loop().time() < deadline:
                with contextlib.closing(sqlite3.connect(str(self.log_db))) as con:
                    rem = con.execute("SELECT COUNT(*) FROM log_archive_outbox").fetchone()[0]
                if rem == 0:
                    break
                await asyncio.sleep(0.05)
        finally:
            arc.stop_archive_worker(2.0)
        self.assertIsNotNone(arc.get_archive_log_detail("worker_live_2"))

    async def test_historical_migration_idempotency_and_unknown_preservation(self):
        import system_logs_archive as arc

        # 直接往旧缓存表灌入“第一阶段之前”的历史行（缺少 runtime_info / generation_params / tool_executions）
        legacy_payload = {
            "log_id": "legacy_273_1",
            "model": "gemini-old",
            "started_at": 1794310406.5,
            "finished_at": 1794310408.5,
            "duration_seconds": 2.0,
            "status": "success",
            "prompt_messages": [{"role": "user", "content": "历史消息原文"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        phase1_payload = {
            "log_id": "phase1_273_2",
            "model": "gpt-new",
            "started_at": 1794644144.5,
            "status": "success",
            "runtime_info": {"provider": "openai", "model_version": "unknown"},
            "generation_params": {"fields": {"temperature": {"status": "sent", "value": 0.7}}},
            "tool_executions": [],
        }
        with arc.connect_cache(self.log_db) as con:
            con.execute(
                "INSERT INTO logs (id, started, payload, room) VALUES (?,?,?,?)",
                ("legacy_273_1", legacy_payload["started_at"], json.dumps(legacy_payload, ensure_ascii=False), None),
            )
            con.execute(
                "INSERT INTO logs (id, started, payload, room) VALUES (?,?,?,?)",
                ("phase1_273_2", phase1_payload["started_at"], json.dumps(phase1_payload, ensure_ascii=False), "room_h"),
            )

        res1 = arc.migrate_cache_logs_to_archive()
        self.assertTrue(res1["verified"])
        self.assertEqual(res1["newly_migrated"], 2)
        self.assertEqual(res1["already_archived"], 0)
        self.assertEqual(res1["coverage_start_ts"], 1794310406.5)

        # 重复执行幂等，不产生重复
        res2 = arc.migrate_cache_logs_to_archive()
        self.assertTrue(res2["verified"])
        self.assertEqual(res2["newly_migrated"], 0)
        self.assertEqual(res2["already_archived"], 2)
        self.assertEqual(res2["total_archived"], 2)

        # 验证历史行保持原样，不伪造 runtime_info/generation_params；查询摘要元数据显式为 unknown
        got_legacy = arc.get_archive_log_detail("legacy_273_1")
        self.assertEqual(got_legacy, legacy_payload)
        self.assertNotIn("runtime_info", got_legacy)
        self.assertNotIn("generation_params", got_legacy)

        listing = arc.query_archive_logs()
        by_id = {it["log_id"]: it for it in listing["items"]}
        self.assertEqual(by_id["legacy_273_1"]["provider"], "unknown")
        self.assertFalse(by_id["legacy_273_1"]["has_runtime_info"])
        self.assertFalse(by_id["legacy_273_1"]["has_generation_params"])

    async def test_redaction_accuracy_marks_secrets_without_harming_normal_chat(self):
        import system_logs_archive as arc

        entry = {
            "log_id": "redact_check_1",
            "model": "gpt-sec",
            "started_at": 1700001000.0,
            "status": "success",
            "runtime_info": {
                "provider": "openai",
                "endpoint": "https://api.example.com/v1/chat?api_key=my_url_secret_999&mode=chat",
            },
            "prompt_messages": [
                {"role": "user", "content": "Authorization: Bearer sk-secret-abcdef123456 还有 Bearer tok_real_9876543210"}
            ],
            "output_text": "normal chat about api_key 是怎么配置的 and the ring bearer walked past stop_token=</s> total_tokens=42",
        }
        system_logs.save_log(entry)
        saved = arc.get_archive_log_detail("redact_check_1")
        self.assertTrue(saved.get("redacted"))
        self.assertGreaterEqual(saved["redaction_info"]["count"], 2)
        self.assertNotIn("my_url_secret_999", saved["runtime_info"]["endpoint"])
        self.assertNotIn("sk-secret-abcdef123456", saved["prompt_messages"][0]["content"])
        self.assertNotIn("tok_real_9876543210", saved["prompt_messages"][0]["content"])

        # 纯正常对话不得误脱敏，也不打脱敏标记
        clean_entry = {
            "log_id": "redact_clean_2",
            "model": "gpt-sec",
            "started_at": 1700001100.0,
            "status": "success",
            "prompt_messages": [
                {
                    "role": "user",
                    "content": 'Yesterday the ring bearer held a token of friendship; "total_tokens": 500, "stop_token": "</s>", 请问 api_key 是什么？',
                }
            ],
            "output_text": "bearer tokens and page_token=abc are explained cleanly.",
        }
        system_logs.save_log(clean_entry)
        saved_clean = arc.get_archive_log_detail("redact_clean_2")
        self.assertFalse(saved_clean.get("redacted"))
        self.assertEqual(saved_clean["prompt_messages"][0]["content"], clean_entry["prompt_messages"][0]["content"])
        self.assertEqual(saved_clean["output_text"], clean_entry["output_text"])

    async def test_archive_api_search_pagination_detail_export_and_confirmed_delete(self):
        app = FastAPI()
        app.include_router(system_logs.router)

        rows = [
            {
                "log_id": "q_1",
                "started_at": 1700000100.0,
                "finished_at": 1700000102.0,
                "duration_seconds": 2.0,
                "conv_id": "c_one",
                "model": "claude-test",
                "source": "routes.chat.chat_stream",
                "status": "success",
                "runtime_info": {"provider": "anthropic", "model_id": "claude-test"},
                "generation_params": {"actual_sent": {"temperature": 0.3}},
                "tool_executions": [{"tool_name": "memory_write", "status": "success"}],
                "prompt_messages": [{"role": "user", "content": "hello one"}],
                "output_text": "nested output one",
            },
            {
                "log_id": "q_2",
                "started_at": 1700000200.0,
                "finished_at": 1700000203.0,
                "duration_seconds": 3.0,
                "room_id": "room_vip",
                "model": "gemini-test",
                "source": "routes.chatroom._stream_connor_model",
                "status": "error",
                "has_error": True,
                "error_text": "tool timeout failure",
                "runtime_info": {"provider": "antigravity_cli", "model_id": "gemini-test"},
                "tool_executions": [{"tool_name": "browser.open", "status": "error", "error": "timeout"}],
                "prompt_messages": [{"role": "user", "content": "open page"}],
            },
            {
                "log_id": "q_3",
                "started_at": 1700000300.0,
                "conv_id": "c_two",
                "model": "claude-test",
                "status": "success",
                "runtime_info": {"provider": "anthropic", "model_id": "claude-test"},
                "tool_executions": [{"tool_name": "browser.open", "status": "success"}],
                "output_text": "ok page",
            },
        ]
        for r in rows:
            system_logs.save_log(r)

        local_origin = {"Origin": "http://localhost:8080"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50000)),
            base_url="http://localhost:8080",
        ) as client:
            filters = (await client.get("/api/system-logs/archive/filters")).json()
            self.assertIn("anthropic", filters["providers"])
            self.assertIn("browser.open", filters["tools"])
            self.assertEqual(filters["meta"]["total_archived"], 3)

            # 分页：page_size=2 第 1 页 2 条，第 2 页 1 条
            p1 = (await client.get("/api/system-logs/archive", params={"page": 1, "page_size": 2})).json()
            p2 = (await client.get("/api/system-logs/archive", params={"page": 2, "page_size": 2})).json()
            self.assertEqual([x["log_id"] for x in p1["items"]], ["q_3", "q_2"])
            self.assertEqual([x["log_id"] for x in p2["items"]], ["q_1"])
            self.assertEqual(p1["total"], 3)
            self.assertEqual(p1["total_pages"], 2)

            # 搜索关键字 q：支持正文 payload 与工具名检索
            by_payload = (await client.get("/api/system-logs/archive", params={"q": "nested output one"})).json()
            self.assertEqual([x["log_id"] for x in by_payload["items"]], ["q_1"])
            by_tool_q = (await client.get("/api/system-logs/archive", params={"q": "memory_write"})).json()
            self.assertEqual([x["log_id"] for x in by_tool_q["items"]], ["q_1"])

            # 按时间、工具名称+执行状态、模型、聊天室筛选
            by_tool = (await client.get("/api/system-logs/archive", params={"tool_name": "browser.open", "tool_status": "error"})).json()
            self.assertEqual([x["log_id"] for x in by_tool["items"]], ["q_2"])

            by_time_conv = (await client.get("/api/system-logs/archive", params={"start_ts": 1700000050, "end_ts": 1700000150, "conv_id": "c_one"})).json()
            self.assertEqual([x["log_id"] for x in by_time_conv["items"]], ["q_1"])

            # 单条运行现场完整详情
            detail_resp = await client.get("/api/system-logs/archive/q_1")
            self.assertEqual(detail_resp.status_code, 200)
            self.assertEqual(detail_resp.json()["generation_params"]["actual_sent"]["temperature"], 0.3)

            # JSON 与 JSONL 导出保留完整嵌套结构
            exp_json = (await client.get("/api/system-logs/archive/export", params={"format": "json", "provider": "anthropic"})).json()
            self.assertEqual(len(exp_json), 2)
            self.assertEqual({x["log_id"] for x in exp_json}, {"q_1", "q_3"})
            q1_exported = next(x for x in exp_json if x["log_id"] == "q_1")
            self.assertEqual(q1_exported["prompt_messages"][0]["content"], "hello one")

            exp_jsonl_text = (await client.get("/api/system-logs/archive/export", params={"format": "jsonl", "room_id": "room_vip"})).text
            jsonl_objs = [json.loads(line) for line in exp_jsonl_text.strip().splitlines() if line.strip()]
            self.assertEqual(len(jsonl_objs), 1)
            self.assertEqual(jsonl_objs[0]["tool_executions"][0]["error"], "timeout")

            # 删除/清空必须先确认
            self.assertEqual((await client.delete("/api/system-logs/archive/q_1", headers=local_origin)).status_code, 400)
            self.assertEqual((await client.delete("/api/system-logs/archive/q_1", params={"confirm": "true"}, headers=local_origin)).status_code, 200)
            self.assertEqual((await client.get("/api/system-logs/archive/q_1")).status_code, 404)

            self.assertEqual((await client.delete("/api/system-logs/archive", params={"confirm": "true", "confirm_phrase": "WRONG"}, headers=local_origin)).status_code, 400)
            cleared = (await client.delete("/api/system-logs/archive", params={"confirm": "true", "confirm_phrase": "CLEAR_ARCHIVE"}, headers=local_origin)).json()
            self.assertEqual(cleared["deleted"], 2)
            after_clear = (await client.get("/api/system-logs/archive")).json()
            self.assertEqual(after_clear["total"], 0)

    async def test_large_log_does_not_block_async_event_loop(self):
        import system_logs_archive as arc

        big_text = "大型运行现场正文-" * 40000  # > 600KB

        @system_logs.logged_ai_call("openai_compat")
        async def _slow_large_call(messages, model, meta=None):
            await asyncio.sleep(0.02)
            return big_text

        ticks = 0
        stop_ticking = False

        async def _heartbeat():
            nonlocal ticks
            while not stop_ticking:
                ticks += 1
                await asyncio.sleep(0.005)

        arc.start_archive_worker()
        meta = {"_conv_id": "conv_big"}
        hb = asyncio.create_task(_heartbeat())
        try:
            await _slow_large_call([{"role": "user", "content": big_text}], "gpt-big", meta=meta)
            await asyncio.sleep(0.08)
        finally:
            stop_ticking = True
            await hb
            arc.stop_archive_worker(2.0)

        self.assertGreaterEqual(ticks, 3, "大型日志落盘与归档期间协程事件循环应保持正常调度")
        saved = arc.get_archive_log_detail(meta["system_log_id"])
        self.assertIsNotNone(saved)
        self.assertEqual(len(saved["output_text"]), len(big_text))

    async def test_archive_local_only_pii_redaction_and_outbox_clear_safety(self):
        import system_logs_archive as arc
        from fastapi import HTTPException

        # 1) PII 脱敏不误伤时间戳与普通 URL
        raw_text = (
            "用户手机 13812345678，身份证 11010119900101123X，"
            "本地路径 C:\\Users\\alice\\Desktop\\note.txt 和 /home/alice/.env，"
            "时间戳 1700000100 和 1700000100123，网页 https://example.com/home/doc。"
        )
        cleaned, rules = arc.sanitize_text_with_meta(raw_text)
        self.assertNotIn("13812345678", cleaned)
        self.assertIn("138****5678", cleaned)
        self.assertNotIn("19900101123X", cleaned)
        self.assertIn("110101**********X", cleaned)
        self.assertNotIn("alice", cleaned)
        self.assertIn("1700000100", cleaned)
        self.assertIn("1700000100123", cleaned)
        self.assertIn("https://example.com/home/doc", cleaned)
        self.assertIn("cn_mobile", rules)
        self.assertIn("cn_id_card", rules)
        self.assertIn("local_user_path", rules)

        # 2) 归档路由拒绝非本机 / 缺 Origin 的写请求
        app = FastAPI()
        app.include_router(system_logs.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.3.39", 50000)),
            base_url="http://192.168.3.39:8080",
        ) as remote_client:
            self.assertEqual((await remote_client.get("/api/system-logs/archive/filters")).status_code, 403)
            self.assertEqual((await remote_client.get("/api/system-logs/archive")).status_code, 403)
            self.assertEqual((await remote_client.post("/api/system-logs/archive/migrate")).status_code, 403)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50000)),
            base_url="http://localhost:8080",
        ) as no_origin_local:
            self.assertEqual(
                (await no_origin_local.delete("/api/system-logs/archive", params={"confirm": "true", "confirm_phrase": "CLEAR_ARCHIVE"})).status_code,
                403,
            )

        # 3) clear_archive_logs 遇到未消费快照任务应中止；且不得抹掉快照后并发新入队的 Outbox 任务
        system_logs.save_log({"log_id": "arc_keep_1", "started_at": 1700000500.0, "model": "m", "source": "s", "status": "success"})
        l_path = arc.resolve_log_db_path()
        a_path = arc.resolve_archive_db_path(log_db_path=l_path)
        with arc.connect_cache(l_path) as ldb:
            arc.enqueue_outbox_task(
                ldb,
                "concurrent_new",
                json.dumps({"log_id": "concurrent_new", "started_at": 1700000600.0}),
                op="upsert",
            )

        with patch.object(arc, "drain_outbox", return_value=0):
            with self.assertRaises(HTTPException):
                arc.clear_archive_logs(confirm=True, confirm_phrase=arc.ARCHIVE_CLEAR_CONFIRM_PHRASE)
        with arc.connect_cache(l_path) as ldb:
            rem = ldb.execute("SELECT log_id FROM log_archive_outbox").fetchall()
            self.assertIn("concurrent_new", [r[0] for r in rem])
            ldb.execute("DELETE FROM log_archive_outbox WHERE log_id = 'concurrent_new'")

        # 正常排空快照任务期间若有新任务写入（task_id > snapshot_max_id），新任务应保留
        real_drain = arc.drain_outbox
        def drain_then_enqueue(**kwargs):
            res = real_drain(**kwargs)
            with arc.connect_cache(l_path) as ldb:
                arc.enqueue_outbox_task(
                    ldb,
                    "after_snapshot",
                    json.dumps({"log_id": "after_snapshot", "started_at": 1700000700.0}),
                    op="upsert",
                )
            return res

        with patch.object(arc, "drain_outbox", side_effect=drain_then_enqueue):
            arc.clear_archive_logs(confirm=True, confirm_phrase=arc.ARCHIVE_CLEAR_CONFIRM_PHRASE)
        with arc.connect_cache(l_path) as ldb:
            rem_after = ldb.execute("SELECT log_id FROM log_archive_outbox").fetchall()
            self.assertEqual([r[0] for r in rem_after], ["after_snapshot"])
        arc.drain_outbox(log_db_path=l_path, archive_db_path=a_path)

    async def test_cache_stats_endpoint_summarizes_reuse_misses_dedup_and_token_hit_rates(self):
        # 私聊样本：1 次首次建连 + 1 次 TTL 过期 + 2 次 Codex 增量复用（含慢变去重）
        system_logs.save_log({
            "log_id": "cs_priv_1",
            "started_at": 100.0,
            "model": "gpt-5.6-sol",
            "source": "routes.chat.stream",
            "status": "success",
            "usage": {"prompt_tokens": 9000, "completion_tokens": 120, "total_tokens": 9120, "raw": {"input_tokens": 9000, "cached_input_tokens": 0}},
            "runtime_info": {"provider": "codex_cli", "environment": {"session_reuse": False, "thread_turn": 1, "cache_miss_reason": "no_active_session", "prompt_saved_chars": 0}},
        })
        system_logs.save_log({
            "log_id": "cs_priv_2",
            "started_at": 200.0,
            "model": "gpt-5.6-sol",
            "source": "routes.chat.stream",
            "status": "success",
            "usage": {"prompt_tokens": 20000, "completion_tokens": 180, "total_tokens": 20180, "raw": {"input_tokens": 20000, "cached_input_tokens": 18000}},
            "runtime_info": {"provider": "codex_cli", "environment": {"session_reuse": True, "thread_turn": 2, "deduped_slots": ["schedule", "location"], "deduped_saved_chars": 1200, "prompt_saved_chars": 11500}},
        })
        system_logs.save_log({
            "log_id": "cs_priv_3",
            "started_at": 300.0,
            "model": "gpt-5.6-sol",
            "source": "routes.chat.stream",
            "status": "success",
            "usage": {"prompt_tokens": 10000, "completion_tokens": 90, "total_tokens": 10090, "raw": {"input_tokens": 10000, "cached_input_tokens": 0}},
            "runtime_info": {"provider": "codex_cli", "environment": {"session_reuse": False, "thread_turn": 1, "cache_miss_reason": "ttl_expired", "prompt_saved_chars": 0}},
        })
        # 非会话跟踪的哨兵日志应被忽略，不计入 tracked_calls
        system_logs.save_log({
            "log_id": "cs_priv_sentinel",
            "started_at": 350.0,
            "model": "gpt-5.6-luna",
            "source": "post_sentinel._call_model",
            "status": "success",
            "usage": {"prompt_tokens": 5000, "completion_tokens": 50, "total_tokens": 5050},
        })
        # 聊天室样本（AGY 仅含 prompt_tokens_details 的历史结构与新结构）
        system_logs.save_log({
            "log_id": "cs_room_1",
            "room_id": "room_stats_1",
            "started_at": 400.0,
            "model": "gemini-4-argon",
            "source": "routes.chatroom._stream_connor_model",
            "status": "success",
            "usage": {"prompt_tokens": 10000, "completion_tokens": 100, "total_tokens": 10100, "raw": {"prompt_tokens_details": {"cached_tokens": 8000}}},
            "runtime_info": {"provider": "antigravity_cli", "environment": {"session_reuse": True, "thread_turn": 3, "deduped_slots": ["background_memory", "location"], "deduped_saved_chars": 2400, "prompt_saved_chars": 9800}},
        })

        app = FastAPI()
        app.include_router(system_logs.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            priv_stats = (await client.get("/api/system-logs/cache-stats", params={"scope": "private"})).json()
            room_stats = (await client.get("/api/system-logs/cache-stats", params={"room_id": "room_stats_1"})).json()
            empty_stats = (await client.get("/api/system-logs/cache-stats", params={"room_id": "room_none"})).json()

        self.assertEqual(priv_stats["tracked_calls"], 3)
        self.assertEqual(priv_stats["reused_calls"], 1)
        self.assertEqual(priv_stats["missed_calls"], 2)
        self.assertEqual(priv_stats["reuse_rate"], 33.3)
        self.assertEqual(priv_stats["miss_reasons"], {"no_active_session": 1, "ttl_expired": 1})
        self.assertEqual(priv_stats["deduped_slot_counts"], {"schedule": 1, "location": 1})
        self.assertEqual(priv_stats["total_deduped_saved_chars"], 1200)
        self.assertEqual(priv_stats["total_prompt_saved_chars"], 11500)
        self.assertEqual(priv_stats["total_input_tokens"], 39000)
        self.assertEqual(priv_stats["total_cached_tokens"], 18000)
        self.assertEqual(priv_stats["token_cache_hit_rate"], 46.2)
        self.assertEqual(priv_stats["by_provider"]["codex_cli"]["tracked_calls"], 3)

        self.assertEqual(room_stats["tracked_calls"], 1)
        self.assertEqual(room_stats["reused_calls"], 1)
        self.assertEqual(room_stats["reuse_rate"], 100.0)
        self.assertEqual(room_stats["token_cache_hit_rate"], 80.0)
        self.assertEqual(room_stats["by_provider"]["antigravity_cli"]["token_cache_hit_rate"], 80.0)

        self.assertEqual(empty_stats["tracked_calls"], 0)
        self.assertIsNone(empty_stats["reuse_rate"])
        self.assertIsNone(empty_stats["token_cache_hit_rate"])

    async def test_room_prune_targets_only_written_room_handles_ties_legacy_empty_and_outbox(self):
        # 1. 构造含 20 个不同房间的旧数据 + 同一时间戳并发日志 + 遗留空字符串 room=''
        with system_logs._connect() as db:
            for r_idx in range(20):
                room_name = f"other_room_{r_idx}"
                for i in range(system_logs.LIMIT):
                    lid = f"{room_name}_{i}"
                    payload = json.dumps({"log_id": lid, "room_id": room_name, "started_at": 100.0 + i})
                    db.execute("INSERT INTO logs (id, started, payload, room) VALUES (?, ?, ?, ?)", (lid, 100.0 + i, payload, room_name))
            # 私聊放入 LIMIT 条 + 1 条旧库 legacy room=''，且含同 started=500.0 多条
            for i in range(system_logs.LIMIT):
                lid = f"priv_{i}"
                started = 500.0 if i < 3 else 1000.0 + i
                payload = json.dumps({"log_id": lid, "started_at": started})
                room_val = "" if i == 0 else None
                db.execute("INSERT INTO logs (id, started, payload, room) VALUES (?, ?, ?, ?)", (lid, started, payload, room_val))

        # 插入一条新私聊日志，触发只针对私聊组的裁剪
        system_logs.save_log({"log_id": "priv_new", "started_at": 5000.0, "status": "success"})

        with system_logs._connect() as db:
            priv_rows = db.execute("SELECT id, room FROM logs WHERE room IS NULL OR room = '' ORDER BY started DESC").fetchall()
            other_total = db.execute("SELECT COUNT(*) FROM logs WHERE room IS NOT NULL AND room != ''").fetchone()[0]
            outbox_count = db.execute("SELECT COUNT(*) FROM log_archive_outbox WHERE log_id = 'priv_new'").fetchone()[0]
            plan_priv = " ".join(
                str(row) for row in db.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM logs WHERE room IS NULL AND rowid NOT IN ("
                    "SELECT rowid FROM logs WHERE room IS NULL ORDER BY started DESC, rowid DESC LIMIT ?)"
                , (system_logs.LIMIT,)).fetchall()
            )
            plan_room = " ".join(
                str(row) for row in db.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM logs WHERE room = ? AND rowid NOT IN ("
                    "SELECT rowid FROM logs WHERE room = ? ORDER BY started DESC, rowid DESC LIMIT ?)"
                , ("other_room_0", "other_room_0", system_logs.LIMIT)).fetchall()
            )

        self.assertEqual(len(priv_rows), system_logs.LIMIT)
        self.assertFalse(any(r[1] == "" for r in priv_rows))
        self.assertFalse(any(r[0] == "priv_0" for r in priv_rows))
        self.assertEqual(other_total, 20 * system_logs.LIMIT)
        self.assertEqual(outbox_count, 1)
        self.assertIn("idx_logs_room_started", plan_priv)
        self.assertIn("idx_logs_room_started", plan_room)

    async def test_archive_summary_extracts_valid_kiro_credits(self):
        import system_logs_archive as arc

        base_row = (
            "id_1", 100.0, 101.0, 1.0, "private", None, "c1",
            "kiro_acp", "claude-opus-5.5", "Kiro ACP · Claude Opus 5.5", "chat", "chat", "success", 0,
            None, None, 0, 0, 101.0, 101.0,
        )
        valid_payload = json.dumps({"runtime_info": {"environment": {"kiro_credits": 0.1966}}})
        valid_summary = arc._summarize_paged_row(base_row + (valid_payload, len(valid_payload)), {}, {})
        self.assertAlmostEqual(valid_summary["kiro_credits"], 0.1966)

        for bad_val in (True, -0.5, "0.2", None):
            bad_payload = json.dumps({"runtime_info": {"environment": {"kiro_credits": bad_val}}})
            bad_summary = arc._summarize_paged_row(base_row + (bad_payload, len(bad_payload)), {}, {})
            self.assertIsNone(bad_summary["kiro_credits"])


if __name__ == "__main__":
    unittest.main()
