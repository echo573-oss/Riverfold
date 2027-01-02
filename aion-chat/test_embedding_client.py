import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
import memory
import memory_recall_budget


class EmbeddingClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.clients = []
        self.response_delay = 0
        self.next_status = None
        self.error_body = "server error"
        self.config = dict(api_key="first-key", base_url="https://first.test",
                           model="first-model", use_openai=True)
        real_client = httpx.AsyncClient

        async def respond(request):
            self.requests.append(request)
            await asyncio.sleep(self.response_delay)
            if self.next_status is not None:
                status = self.next_status
                self.next_status = None
                return httpx.Response(status, text=self.error_body)
            if request.url.host == "generativelanguage.googleapis.com":
                return httpx.Response(200, json={"embedding": {"values": [0.5]}})
            return httpx.Response(200, json={"data": [{"embedding": [0.5]}]})

        def create_client(**kwargs):
            client = real_client(transport=httpx.MockTransport(respond), **kwargs)
            self.clients.append(client)
            return client

        self.factory = patch.object(memory.httpx, "AsyncClient", side_effect=create_client)
        self.cfg = patch.object(memory, "get_embedding_config", side_effect=lambda: self.config)
        self.factory.start()
        self.cfg.start()

    async def asyncTearDown(self):
        close = getattr(memory, "close_embedding_client", None)
        if close:
            await close()
        self.factory.stop()
        self.cfg.stop()

    async def test_concurrent_requests_reuse_client_and_close_releases_it(self):
        results = await asyncio.gather(memory.get_embedding("one"), memory.get_embedding("two"))
        self.assertEqual(results, [[0.5], [0.5]])
        self.assertEqual(len(self.clients), 1)
        self.assertFalse(self.clients[0].is_closed)
        await memory.close_embedding_client()
        self.assertTrue(self.clients[0].is_closed)
        await memory.close_embedding_client()
        self.assertEqual(await memory.get_embedding("again"), [0.5])
        self.assertEqual(len(self.clients), 2)

    async def test_private_queries_bypass_shared_cache_and_dont_echo_error_bodies(self):
        from io import StringIO
        from contextlib import redirect_stdout
        from system_logs import private_model_call

        await memory.get_embedding("已有公开缓存")
        with private_model_call():
            await memory.get_embedding("已有公开缓存")
            await asyncio.gather(memory.get_embedding("私密查询"), memory.get_embedding("私密查询"))
            self.next_status = 400
            self.error_body = "服务商回显私密查询"
            stdout = StringIO()
            with redirect_stdout(stdout):
                self.assertIsNone(await memory.get_embedding("本次失败的私密查询"))
            self.assertIn("400", stdout.getvalue())
            self.assertNotIn(self.error_body, stdout.getvalue())
        await memory.get_embedding("已有公开缓存")
        await memory.get_embedding("私密查询")
        await memory.get_embedding("私密查询")
        self.assertEqual([json.loads(req.content)["input"] for req in self.requests], [
            "已有公开缓存", "已有公开缓存", "私密查询", "私密查询", "本次失败的私密查询", "私密查询",
        ])

    async def test_config_changes_apply_without_stale_authorization(self):
        await memory.get_embedding("one")
        self.config.update(base_url="https://second.test", api_key="second-key", model="second-model")
        await memory.get_embedding("two")
        self.assertEqual(str(self.requests[-1].url), "https://second.test/v1/embeddings")
        self.assertEqual(self.requests[-1].headers["authorization"], "Bearer second-key")
        self.assertEqual(json.loads(self.requests[-1].content), {"model": "second-model", "input": "two"})
        self.config.update(use_openai=False, api_key="gemini-key", model="gemini-model")
        self.assertEqual(await memory.get_embedding("three"), [0.5])
        self.assertEqual(self.requests[-1].url.params["key"], "gemini-key")
        self.assertEqual(self.requests[-1].url.path, "/v1beta/models/gemini-model:embedContent")
        self.assertNotIn("authorization", self.requests[-1].headers)
        self.assertEqual(len(self.clients), 1)

    async def test_missing_key_does_not_create_client(self):
        self.config["api_key"] = ""
        self.assertIsNone(await memory.get_embedding("one"))
        self.assertEqual(self.clients, [])

    async def test_private_and_chatroom_recall_stop_waiting_after_four_seconds(self):
        import chatroom

        self.response_delay = 10
        get_db = memory.get_db

        @asynccontextmanager
        async def slow_local_read():
            # 旧实现给 embedding 用满 4 秒，降级读库再加这段时间就会超预算。
            await asyncio.sleep(0.6)
            async with get_db() as db:
                yield db

        started = asyncio.get_running_loop().time()
        with (
            patch.object(memory, "get_db", slow_local_read),
            patch.object(chatroom, "get_db", slow_local_read),
        ):
            results = await asyncio.wait_for(asyncio.gather(
                memory.recall_memories("one"),
                chatroom.recall_chatroom_memories("two"),
            ), timeout=4.5)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(results, [([], []), []])
        self.assertLess(asyncio.get_running_loop().time() - started, 4.5)

    async def test_recall_deadline_cancels_stalled_database_reads(self):
        import chatroom

        self.response_delay = 10
        started = []
        cancelled = []

        def stalled_db(store):
            @asynccontextmanager
            async def connect():
                started.append(store)
                try:
                    await asyncio.Event().wait()
                    self.fail("未被取消的降级读库")
                    yield
                finally:
                    cancelled.append(store)

            return connect

        with (
            patch.object(memory_recall_budget, "RECALL_BUDGET_SECONDS", 0.45),
            patch.object(memory_recall_budget, "LOCAL_RECALL_RESERVE_SECONDS", 0.25),
            patch.object(memory, "get_db", stalled_db("private")),
            patch.object(chatroom, "get_db", stalled_db("chatroom")),
        ):
            results = await asyncio.wait_for(asyncio.gather(
                memory.recall_memories("one"),
                chatroom.recall_chatroom_memories("two", scope="connor"),
            ), timeout=1.5)
        self.assertEqual(results, [([], []), []])
        self.assertCountEqual(started, ["private", "chatroom"])
        self.assertCountEqual(cancelled, started)

    async def test_caller_cancellation_is_not_an_empty_recall(self):
        started = asyncio.Event()

        @asynccontextmanager
        async def stalled_db():
            started.set()
            await asyncio.Event().wait()
            yield

        with (
            patch.object(memory, "get_embedding", return_value=None),
            patch.object(memory, "get_db", stalled_db),
        ):
            task = asyncio.create_task(memory.recall_memories("one"))
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_recall_deadline_interrupts_a_running_sqlite_query(self):
        import chatroom

        query_started = False

        async def slow_query(db, _table):
            nonlocal query_started
            query_started = True
            await db.execute(
                "WITH RECURSIVE seq(n) AS (SELECT 0 UNION ALL "
                "SELECT n+1 FROM seq WHERE n<10000000) SELECT sum(n) FROM seq"
            )
            self.fail("已超时的 SQLite 查询不应该跑完")

        with (
            patch.object(memory_recall_budget, "RECALL_BUDGET_SECONDS", 0.3),
            patch.object(memory_recall_budget, "LOCAL_RECALL_RESERVE_SECONDS", 0.1),
            patch.object(chatroom, "get_embedding", return_value=None),
            patch.object(chatroom, "_table_columns", side_effect=slow_query),
        ):
            clock = asyncio.get_running_loop().time
            started = clock()
            result = await chatroom.recall_chatroom_memories("slow query")
            self.assertLess(clock() - started, 1.0)
        self.assertTrue(query_started)
        self.assertEqual(result, [])

    async def test_background_embedding_can_finish_after_chat_recall_deadline(self):
        self.response_delay = 4.2
        self.assertEqual(await memory.get_embedding("background"), [0.5])

    async def test_same_text_hits_ttl_cache_and_returns_isolated_copy(self):
        first = await memory.get_embedding("same-query")
        self.assertEqual(first, [0.5])
        first[0] = 999.0

        second = await memory.get_embedding("same-query")
        self.assertEqual(second, [0.5])
        self.assertEqual(len(self.requests), 1)

        self.config["model"] = "another-model"
        third = await memory.get_embedding("same-query")
        self.assertEqual(third, [0.5])
        self.assertEqual(len(self.requests), 2)

        self.config["api_key"] = "another-key"
        fourth = await memory.get_embedding("same-query")
        self.assertEqual(fourth, [0.5])
        self.assertEqual(len(self.requests), 3)

    async def test_failed_embedding_is_never_cached(self):
        self.next_status = 500
        self.assertIsNone(await memory.get_embedding("flaky-text"))
        self.assertEqual(await memory.get_embedding("flaky-text"), [0.5])
        self.assertEqual(len(self.requests), 2)

    async def test_concurrent_identical_requests_coalesce_and_respect_independent_timeouts(self):
        self.response_delay = 0.15
        fast_res, slow_res = await asyncio.gather(
            memory.get_embedding("shared-text", timeout=0.05),
            memory.get_embedding("shared-text", timeout=None),
        )
        self.assertIsNone(fast_res)
        self.assertEqual(slow_res, [0.5])
        self.assertEqual(len(self.requests), 1)


if __name__ == "__main__":
    unittest.main()
