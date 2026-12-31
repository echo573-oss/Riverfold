import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import config
import database

_TEST_ROOT = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
assert not _TEST_ROOT.is_relative_to(config.BASE_DIR.resolve()), "测试数据目录必须在源码树外"
assert all(Path(path).resolve().is_relative_to(_TEST_ROOT)
           for path in (config.DATA_DIR, config.DB_PATH, database.DB_PATH)), "数据库或数据目录没有隔离"

import autonomy
from autonomy_state import WakeDeliverySkipped
from autonomy_trace import append_wake_trace, build_delivery_explanation, get_wake_trace, list_wake_traces, new_trace_id
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routes.autonomy import router


class IsolatedTraceData:
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TEST_ROOT)))
        self.enterContext(patch.object(config, "DATA_DIR", root))
        self.enterContext(patch.object(config, "DB_PATH", root / "chat.db"))
        self.enterContext(patch.object(database, "DB_PATH", root / "chat.db"))
        for path in (config.DATA_DIR, config.DB_PATH, database.DB_PATH):
            self.assertTrue(path.resolve().is_relative_to(root))
        self.directory = root / "autonomy_traces"


class WakeTraceStorageTests(IsolatedTraceData, unittest.TestCase):
    def _record(self, actor, ts, outcome):
        return {"trace_id": new_trace_id(actor), "actor": actor, "created_at": ts,
                "execution": {"outcome": outcome}}

    def test_read_write_filter_sort_and_rotation(self):
        old = self._record("aion", 10, "finished")
        new = self._record("aion", 30, "failed")
        other = self._record("connor", 20, "finished")
        legacy = {"trace_id": "old_trace", "actor": "connor", "created_at": 5, "outcome": "finished"}
        self.assertIs(append_wake_trace(old), old)
        active = self.directory / "aion.jsonl"
        backup = self.directory / "aion.jsonl.1"
        backup.write_bytes(b'{"trace_id":"replaced"}\n')
        with active.open("ab") as stream:
            stream.write(b'\n{bad json}\n\xff\n[]\n{"created_at":"not a timestamp"}\n')
            stream.write(b" " * (2 * 1024 * 1024 - stream.tell() - 1) + b"\n")
        self.assertEqual(2 * 1024 * 1024, active.stat().st_size)
        for item in (new, other, legacy):
            append_wake_trace(item)
        self.assertEqual(new, json.loads(active.read_bytes()))
        self.assertTrue(backup.exists())
        self.assertEqual([new, other, old, legacy], list_wake_traces())
        self.assertEqual([new, old], list_wake_traces("aion"))
        self.assertEqual([other, old, legacy], list_wake_traces(outcome="finished"))
        self.assertEqual([other], list_wake_traces(outcome="finished", since_ts=20))
        self.assertEqual([new], list_wake_traces(limit=-3))
        self.assertEqual(old, get_wake_trace(old["trace_id"]))
        self.assertIsNone(get_wake_trace("replaced"))

    def test_filename_is_safe_and_write_error_does_not_interrupt(self):
        item = self._record("../aion", 10, "finished")
        append_wake_trace(item)
        self.assertTrue((self.directory / "aion.jsonl").is_file())
        self.assertEqual([item], list_wake_traces("../aion"))
        with (self.directory / "aion.jsonl").open("ab") as stream:
            stream.write(b'{"trace_id":')
        recovered = self._record("../aion", 20, "finished")
        append_wake_trace(recovered)
        self.assertEqual([recovered, item], list_wake_traces("../aion"))
        with patch.object(Path, "open", side_effect=OSError("敏感的系统路径")), \
             self.assertLogs("autonomy_trace", level="WARNING") as logs:
            self.assertIs(append_wake_trace(item), item)
        self.assertNotIn("敏感的系统路径", "".join(logs.output))

    def test_delivery_explanation_uses_receipts_before_skipped(self):
        details = build_delivery_explanation(
            action="home_dynamics", outcome="partial", deliveries=["private", "moment", "group", "active_chat", "external"],
            skipped="user_active", followup_chat="private_chat",
        )
        for label in ("已发私聊", "已发群聊", "已发到聊天窗口", "已发朋友圈或评论", "已对外留言", "顺便"):
            self.assertIn(label, details)
        self.assertNotIn("取消", details)
        for skip, expected in (("disabled", "自主唤醒已关闭"), ("action_disabled", "聊天动作开关未开启")):
            with self.subTest(skip=skip):
                self.assertIn(expected, build_delivery_explanation(
                    action="private_chat", outcome="cancelled", deliveries=[], skipped=skip,
                ))
        self.assertNotIn("敏感异常", build_delivery_explanation(
            action="private_chat", outcome="failed", deliveries=[], error="敏感异常",
        ))

    def test_trace_routes(self):
        app = FastAPI()
        app.include_router(router)
        aion = self._record("aion", 10, "finished")
        connor = self._record("connor", 20, "failed")
        for item in (aion, connor):
            append_wake_trace(item)
        base = "/api/idle-autonomy/traces"
        with TestClient(app) as client:
            response = client.get(base)
            self.assertEqual(200, response.status_code)
            self.assertEqual({"items": [connor, aion]}, response.json())
            self.assertEqual({"items": [aion]}, client.get(
                base, params={"actor": " AION ", "outcome": " finished ", "limit": 1},
            ).json())
            self.assertEqual(404, client.get(base, params={"actor": "invalid"}).status_code)
            response = client.get(f"{base}/{aion['trace_id']}")
            self.assertEqual(200, response.status_code)
            self.assertEqual({"trace": aion}, response.json())
            response = client.get(f"{base}/missing")
            self.assertEqual(404, response.status_code)
            self.assertEqual({"detail": "trace not found"}, response.json())


class WakeTraceRunTests(IsolatedTraceData, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await database.init_db()
        self.enterContext(patch.object(autonomy.manager, "broadcast"))
        self.enterContext(patch.object(autonomy, "_maybe_fallback_review_thoughts"))
        self.enterContext(patch.object(autonomy, "_maybe_save_autonomous_thought", return_value=None))

    async def _assert_record(self, payload, outcome, action="", *, select=True):
        trace_id = payload["trace_id"]
        self.assertRegex(trace_id, r"^wake_[a-z]+_\d+_[0-9a-f]{6}$")
        record = get_wake_trace(trace_id)
        self.assertIsNotNone(record)
        self.assertEqual(outcome, record["execution"]["outcome"])
        self.assertEqual(action, record["decision"]["action"])
        self.assertGreaterEqual(record["duration_ms"], 0)
        async with database.get_db() as db:
            rows = await (await db.execute("SELECT action, metadata FROM idle_events ORDER BY rowid")).fetchall()
        events = [(kind, meta) for kind, raw in rows if (meta := json.loads(raw)).get("trace_id") == trace_id]
        self.assertEqual((["select"] if select else []) + ["wake_summary"], [kind for kind, _ in events])
        for _, meta in events:
            self.assertEqual(record["session_id"], meta["session_id"])
        if "event" in payload:
            self.assertEqual(trace_id, payload["event"]["metadata"]["trace_id"])
        return record

    async def test_select_keeps_candidates_and_explains_filters(self):
        settings = {"actions": {"rest": True, "album_browse": True, "river_browse": False}}
        with patch.object(autonomy, "get_actor_config", return_value=settings), \
             patch.object(autonomy, "get_album_store", return_value=SimpleNamespace(has_unseen_photos=lambda _: False)), \
             patch.object(autonomy, "_has_readable_book") as river, \
             patch.object(autonomy, "_ask_actor_json", return_value={"action": "rest", "reason": "想休息"}) as ask:
            selected = await autonomy._select_action("connor")
            self.assertEqual(("rest", "想休息", ""), tuple(selected[key] for key in ("action", "reason", "message")))
            self.assertEqual("", selected["outcome"])
            self.assertEqual(["rest"], selected["available_actions"])
            excluded = {entry["action"]: entry for entry in selected["filtered_out"]}
            self.assertEqual("相册暂无未看照片", excluded["album_browse"]["reason"])
            self.assertEqual("只能翻看自己的书，或书里暂无可读篇章", excluded["river_browse"]["reason"])
            self.assertEqual({"action": "private_chat", "label": autonomy.ACTION_DEFS["private_chat"],
                              "reason": "自主行动开关未开启"}, excluded["private_chat"])
            river.assert_not_awaited()
            ask.side_effect = RuntimeError("模型离线")
            failed = await autonomy._select_action("connor")
            self.assertEqual("decision_failed", failed["outcome"])
            self.assertEqual(["rest"], failed["available_actions"])
            settings["actions"]["rest"] = False
            empty = await autonomy._select_action("connor")
            self.assertEqual("no_action", empty["outcome"])
            self.assertEqual([], empty["available_actions"])
            self.assertEqual(set(autonomy.ACTION_DEFS), {item["action"] for item in empty["filtered_out"]})
            self.assertEqual(2, ask.await_count)

    async def test_private_chat_records_confirmed_channel_not_message_body(self):
        selected = {"action": "private_chat", "reason": "想问候", "message": "私聊正文",
                    "available_actions": ["private_chat", "rest"],
                    "filtered_out": [{"action": "album_browse", "label": "翻相册", "reason": "相册暂无未看照片"}]}
        with patch.object(autonomy, "_select_action", return_value=selected), \
             patch.object(autonomy, "_send_wake_private_chat", return_value={"id": "msg", "content": "私聊正文"}):
            result = await autonomy._run_actor_once("aion", manual=True, idle_minutes=15)
        record = await self._assert_record(result, "finished", "private_chat")
        self.assertEqual({"mode": "manual", "idle_minutes": 15}, record["trigger"])
        self.assertEqual(["private_chat", "rest"], [item["action"] for item in record["candidates"]["available"]])
        self.assertEqual(selected["filtered_out"], record["candidates"]["filtered_out"])
        self.assertEqual("想问候", record["decision"]["reason"])
        self.assertEqual({"sent": True, "channels": ["private"], "skipped": "", "reason": "已发私聊"}, record["delivery"])
        self.assertNotIn("私聊正文", str(record))

    async def test_followup_private_chat_records_mode_and_confirmed_channel(self):
        with patch.object(autonomy, "_select_action", return_value={"action": "room_visit"}), \
             patch.object(autonomy, "_run_room_visit", return_value={}), \
             patch.object(autonomy, "_ask_actor_json", return_value={"followup_action": "private_chat", "message": "后续私聊正文"}), \
             patch.object(autonomy, "_send_wake_private_chat", return_value={"id": "msg", "content": "后续私聊正文"}):
            result = await autonomy._run_actor_once("aion")
        record = await self._assert_record(result, "finished", "room_visit")
        self.assertEqual("private_chat", record["execution"]["followup_chat"])
        self.assertEqual(["private"], record["delivery"]["channels"])
        self.assertIn("顺便", record["delivery"]["reason"])
        self.assertNotIn("后续私聊正文", str(record))

    async def test_rest_records_no_message(self):
        with patch.object(autonomy, "_select_action", return_value={"action": "rest", "reason": "休息"}):
            result = await autonomy._run_actor_once("aion")
        record = await self._assert_record(result, "rested", "rest")
        self.assertEqual("scheduled", record["trigger"]["mode"])
        self.assertFalse(record["delivery"]["sent"])
        self.assertEqual("本次角色自主选择了休息，没有发消息", record["delivery"]["reason"])

    async def test_user_active_cancels_action_or_only_followup(self):
        with patch.object(autonomy, "_select_action", return_value={"action": "private_chat"}), \
             patch.object(autonomy, "_run_private_chat", side_effect=WakeDeliverySkipped(reason="user_active")):
            result = await autonomy._run_actor_once("aion")
        cancelled = await self._assert_record(result, "cancelled", "private_chat")
        with patch.object(autonomy, "_select_action", return_value={"action": "home_dynamics"}), \
             patch.object(autonomy, "_run_home_dynamics", return_value={}), \
             patch.object(autonomy, "_maybe_post_action_chat", side_effect=WakeDeliverySkipped(reason="user_active")):
            result = await autonomy._run_actor_once("aion")
        self.assertNotIn("skipped", result)
        finished = await self._assert_record(result, "finished", "home_dynamics")
        for record in (cancelled, finished):
            self.assertEqual({"sent": False, "channels": [], "skipped": "user_active",
                              "reason": "刚刚有新消息，用户正在活跃对话中，为免打扰取消主动发消息"}, record["delivery"])

    async def test_manager_failure_gets_trace_even_before_selection(self):
        manager = autonomy.IdleAutonomyManager()
        with patch.object(autonomy, "get_actor_config", return_value={"enabled": True, "monitor_enabled": False}), \
             patch.object(autonomy, "_latest_user_message_ts", return_value=0), \
             patch.object(autonomy, "refresh_actor_wake_for_user"), patch.object(autonomy, "schedule_actor_wake"), \
             patch.object(autonomy, "_capture_autonomy_monitor_context", side_effect=RuntimeError("原始异常正文")):
            result = await manager.run_actor_once("aion", manual=True)
        record = await self._assert_record(result, "failed", select=False)
        self.assertEqual("RuntimeError", record["execution"]["error"])
        self.assertNotIn("原始异常正文", str(record))
        self.assertEqual("本次执行异常失败，未发送消息", record["delivery"]["reason"])

    async def test_manager_failure_after_selection_retains_trace_and_confirmed_delivery(self):
        manager = autonomy.IdleAutonomyManager()
        append_event = autonomy.append_idle_event

        async def fail_first_summary(actor, action, *args, **kwargs):
            if action == "wake_summary" and kwargs["metadata"]["outcome"] != "failed":
                raise OSError("收尾临时失败")
            return await append_event(actor, action, *args, **kwargs)

        with patch.object(autonomy, "get_actor_config", return_value={"enabled": True, "monitor_enabled": False}), \
             patch.object(autonomy, "_latest_user_message_ts", return_value=0), \
             patch.object(autonomy, "refresh_actor_wake_for_user"), patch.object(autonomy, "schedule_actor_wake"), \
             patch.object(autonomy, "_capture_autonomy_monitor_context", return_value=None), \
             patch.object(autonomy, "_save_autonomy_monitor_card"), \
             patch.object(autonomy, "_select_action", return_value={"action": "private_chat"}), \
             patch.object(autonomy, "_run_private_chat", return_value={"message": {"id": "msg"}}), \
             patch.object(autonomy, "append_idle_event", side_effect=fail_first_summary):
            result = await manager.run_actor_once("aion", manual=True)
        record = await self._assert_record(result, "failed", "private_chat")
        self.assertEqual([record], list_wake_traces())
        self.assertEqual("OSError", record["execution"]["error"])
        self.assertEqual(["private"], record["delivery"]["channels"])
        self.assertIn("已发私聊", record["delivery"]["reason"])

    async def test_private_actions_do_not_copy_reason_action_trace_or_result_content(self):
        for action in ("role_chat", "seeky_interaction"):
            with self.subTest(action=action), \
                 patch.object(autonomy, "_select_action", return_value={"action": action, "reason": "私密理由"}), \
                 patch.object(autonomy, f"_run_{action}", return_value=SimpleNamespace(
                     action_trace=["私密轨迹"], message={"content": "私密对话"},
                 )):
                result = await autonomy._run_actor_once("connor")
                record = await self._assert_record(result, "finished", action)
                self.assertEqual("", record["decision"]["reason"])
                self.assertEqual([], record["execution"]["action_trace"])
                for text in ("私密理由", "私密轨迹", "私密对话"):
                    self.assertNotIn(text, str(record))
                self.assertEqual("", result["event"]["detail"])
