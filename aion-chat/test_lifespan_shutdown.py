"""LifespanShutdownManager 异常隔离、逆序关闭与任务取消回归测试。"""

import asyncio
import logging
import threading
import time
import unittest

from main import LifespanShutdownManager


class LifespanShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_stop_hook_does_not_skip_tasks_remaining_producers_or_dependencies(self):
        events: list[str] = []
        logger = logging.getLogger("test_lifespan_shutdown")
        mgr = LifespanShutdownManager(logger=logger)

        task_cancelled = False

        async def bg_worker():
            nonlocal task_cancelled
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                task_cancelled = True
                events.append("task_cancelled")
                raise

        mgr.register_task("bg_worker", asyncio.create_task(bg_worker()))
        await asyncio.sleep(0)

        async def stop_post():
            events.append("stop_post")

        async def stop_kitchen_broken():
            events.append("stop_kitchen_broken")
            raise RuntimeError("kitchen stop failed")

        async def stop_life_diary():
            events.append("stop_life_diary")

        def stop_sync_worker_broken():
            events.append("stop_sync_worker_broken")
            raise OSError("sync stop failed")

        async def stop_hung():
            events.append("stop_hung")
            await asyncio.Future()

        # 按启动顺序登记（停机按逆序执行，先停后启的生产者，再释放共享依赖）
        mgr.register_producer("post", stop_post)
        mgr.register_producer("kitchen", stop_kitchen_broken)
        mgr.register_producer("life_diary", stop_life_diary)
        mgr.register_producer("sync_broken", stop_sync_worker_broken)
        mgr.register_producer("hung", stop_hung, timeout=0.05)

        async def close_embedding_broken():
            events.append("dep_embedding_broken")
            raise RuntimeError("embedding client failed")

        async def close_http():
            events.append("dep_http")

        mgr.register_dependency("embedding", close_embedding_broken)
        mgr.register_dependency("http", close_http)

        failed = await mgr.run(task_timeout=1.0)
        self.assertTrue(task_cancelled)
        self.assertEqual(
            events,
            [
                "task_cancelled",
                "stop_hung",
                "stop_sync_worker_broken",
                "stop_life_diary",
                "stop_kitchen_broken",
                "stop_post",
                "dep_embedding_broken",
                "dep_http",
            ],
        )
        self.assertEqual(failed, ["hung", "sync_broken", "kitchen", "embedding"])

    async def test_hard_deadlines_isolate_sync_block_slow_cancel_hook_and_cancel_resistant_task(self):
        import http_pool

        http_pool.reopen_http_pool()
        mgr = LifespanShutdownManager(logger=logging.getLogger("test_lifespan_hard_deadline"))

        sync_gate = threading.Event()
        task_gate = asyncio.Event()
        dep_called = asyncio.Event()
        lingering_acquire_error: list[str] = []

        async def cancel_resistant_bg():
            while True:
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    if task_gate.is_set():
                        raise

        async def slow_cancel_stop():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(0.20)

        def sync_blocking_stop():
            sync_gate.wait(timeout=2.0)

        async def close_http_dep():
            await http_pool.close_all_http_clients(for_shutdown=True)
            dep_called.set()

        bg_task = asyncio.create_task(cancel_resistant_bg())
        await asyncio.sleep(0)
        mgr.register_task("stubborn_bg", bg_task)
        mgr.register_producer("slow_cancel_stop", slow_cancel_stop, timeout=0.025)
        mgr.register_producer("sync_blocking_stop", sync_blocking_stop, timeout=0.025)
        mgr.register_dependency("http_clients", close_http_dep, timeout=0.5)

        started = time.monotonic()
        try:
            failed = await mgr.run(task_timeout=0.025)
            elapsed = time.monotonic() - started

            self.assertLess(elapsed, 0.25)
            self.assertTrue(dep_called.is_set())
            self.assertIn("task:stubborn_bg", failed)
            self.assertIn("slow_cancel_stop", failed)
            self.assertIn("sync_blocking_stop", failed)
            self.assertIn("task:stubborn_bg", mgr.timed_out_steps)
            self.assertIn("slow_cancel_stop", mgr.timed_out_steps)
            self.assertIn("sync_blocking_stop", mgr.timed_out_steps)
            self.assertIn("task:stubborn_bg", mgr.lingering_tasks)
            self.assertIn("sync_blocking_stop", mgr.lingering_threads)

            # 依赖关闭后、重开前：当前与残余任务都必须快速失败
            try:
                async with http_pool.acquire_http_client():
                    pass
            except RuntimeError as exc:
                lingering_acquire_error.append(str(exc))
            self.assertEqual(len(lingering_acquire_error), 1)

            # 同事件循环开启新一轮 lifespan（调用 reopen_http_pool）：
            # 新一代任务可正常借用连接池，但上一轮未退出的残余任务放行后仍必须被拒绝
            http_pool.reopen_http_pool()
            async with http_pool.acquire_http_client():
                pass

            old_task_outcomes: list[str] = []

            async def _lingering_probe():
                try:
                    async with http_pool.acquire_http_client():
                        old_task_outcomes.append("admitted")
                except RuntimeError:
                    old_task_outcomes.append("rejected")

            # 用独立任务模拟同轮遗留任务在放行后尝试访问池（cancel_resistant_bg 本身也在被拉黑的任务内尝试）
            probe_gate = asyncio.Event()

            async def _lingering_with_pool_access():
                while not probe_gate.is_set():
                    try:
                        await probe_gate.wait()
                    except asyncio.CancelledError:
                        pass
                await _lingering_probe()

            mgr2 = LifespanShutdownManager(logger=logging.getLogger("test_lifespan_revoked_task"))
            revoked_task = asyncio.create_task(_lingering_with_pool_access())
            await asyncio.sleep(0)
            mgr2.register_task("revoked_worker", revoked_task)
            mgr2.register_dependency(
                "http_clients",
                lambda: http_pool.close_all_http_clients(for_shutdown=True),
                timeout=0.5,
            )
            await mgr2.run(task_timeout=0.025)
            http_pool.reopen_http_pool()

            # 新生命周期正常调用可以取得新池
            new_ok = False
            async with http_pool.acquire_http_client():
                new_ok = True
            self.assertTrue(new_ok)

            # 放行上一轮遗留任务：即使同一 event loop 已重新打开连接池，残余任务仍被拒绝
            probe_gate.set()
            await asyncio.wait_for(revoked_task, timeout=1.0)
            self.assertEqual(old_task_outcomes, ["rejected"])
        finally:
            sync_gate.set()
            task_gate.set()
            bg_task.cancel()
            await asyncio.gather(bg_task, *mgr.lingering_tasks.values(), return_exceptions=True)
            http_pool.reopen_http_pool()


class AutoBackupStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_instance_starts_backup_loop_but_isolated_instance_does_not(self):
        from unittest.mock import patch

        import config
        import main

        started = asyncio.Event()

        async def fake_loop():
            started.set()
            await asyncio.Future()

        for isolated, expected in ((False, True), (True, False)):
            started.clear()
            mgr = LifespanShutdownManager(logger=logging.getLogger("test_auto_backup"))
            with self.subTest(isolated=isolated), \
                 patch.object(config, "_IS_ISOLATED_DATA_DIR", isolated), \
                 patch.object(main.backup_service, "backup_loop", side_effect=fake_loop) as loop:
                self.assertEqual(main._start_auto_backup(mgr), expected)
                tasks = [task for name, task in mgr._tasks if name == "backup_task"]
                self.assertEqual(len(tasks), 1 if expected else 0)
                if expected:
                    await asyncio.wait_for(started.wait(), timeout=2)
                self.assertEqual(loop.call_count, 1 if expected else 0)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
