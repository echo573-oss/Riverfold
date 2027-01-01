"""人格自主委托 Agent 基础设施定向单测。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

# 确保测试数据完全隔离在临时目录
_TMP_ROOT = Path(tempfile.mkdtemp(prefix="aionshome_delegation_test_"))
os.environ.setdefault("AIONSHOME_DATA_DIR", str(_TMP_ROOT))

import agent_delegation as dlg
import agent_delegation_policy as policy
import backup_service
import config
from routes.agent_delegation import router as delegation_router


def _load_module_from_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _MockCodexAdapter(dlg.ExecutorAdapter):
    spec = dlg.ExecutorSpec(
        executor_id="codex_app_server",
        display_name="Codex App Server",
        kind="app_server",
        capabilities=("coding", "research", "creative"),
        description="示例扩展执行器",
        dispatch_mode="poll",
    )

    def build_execution_prompt(self, task, *, action, config, artifacts_dir, report_script_path):
        return f"MOCK_CODEX:{action}:{task['title']}:{task['intent']}"


class TestAgentDelegationCore(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="dlg_case_")
        self.tmp = Path(self._td.name)
        self.base_dir = self.tmp / "agent_delegation"
        self.uploads_dir = self.tmp / "uploads"
        self.mgr = dlg.AgentDelegationManager(base_dir=self.base_dir, uploads_dir=self.uploads_dir)
        self.mgr.record_heartbeat(dlg.DEFAULT_EXECUTOR_ID)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_command_parser_generic_and_legacy_and_nested_brackets(self):
        text = (
            "好呀 [委托任务:auto|信件插画|帮我画一幅[水彩风格]的星空信纸插画] "
            "再顺便 ［桌面托付：surprise|桌面小惊喜|换一张温柔壁纸］"
        )
        spans = dlg.iter_delegation_commands(text)
        self.assertEqual(len(spans), 2)
        exec1, kind1, title1, intent1 = self.mgr.parse_command_body(spans[0][3], tag=spans[0][2])
        self.assertEqual(exec1, "auto")
        self.assertEqual(title1, "信件插画")
        self.assertIn("[水彩风格]", intent1)

        exec2, kind2, title2, intent2 = self.mgr.parse_command_body(spans[1][3], tag=spans[1][2])
        self.assertEqual(exec2, dlg.DEFAULT_EXECUTOR_ID)
        self.assertEqual(kind2, "surprise")
        self.assertEqual(title2, "桌面小惊喜")
        self.assertIn("壁纸", intent2)

        stripped = dlg.strip_delegation_commands(text)
        self.assertNotIn("委托任务", stripped)
        self.assertNotIn("桌面托付", stripped)

    def test_multi_persona_and_custom_executor_registration(self):
        # 队列可适配其他宿主的已注册主体；现役入口不能用裸字符串冒充。
        self.mgr = dlg.AgentDelegationManager(
            base_dir=self.base_dir, uploads_dir=self.uploads_dir,
            require_actor={"nova": "nova"}.__getitem__,
        )
        self.mgr.record_heartbeat(dlg.DEFAULT_EXECUTOR_ID)
        self.mgr.update_config({"actor_policies": {"nova": {"enabled": True}}})
        self.mgr.registry.register(_MockCodexAdapter())
        self.mgr.record_heartbeat("codex_app_server")

        executors = self.mgr.describe_executors(actor="nova")
        ids = {e["executor_id"] for e in executors}
        self.assertIn(dlg.DEFAULT_EXECUTOR_ID, ids)
        self.assertIn("codex_app_server", ids)

        # 不硬编码人格，任意第三人格 nova 也可发起委托
        task, err = self.mgr.create_task(
            actor="nova",
            title="资料整理",
            intent="帮我搜集星际旅行科普资料",
            executor_id="codex_app_server",
            kind="research",
        )
        self.assertEqual(err, "")
        self.assertIsNotNone(task)
        self.assertEqual(task["actor"], "nova")
        self.assertEqual(task["executor_id"], "codex_app_server")

        # 能力提示简洁且列出在线执行器
        prompt = self.mgr.build_ability_prompt(actor="nova", user_name="测试用户")
        self.assertIn("antigravity_desktop", prompt)
        self.assertIn("codex_app_server", prompt)

    async def test_revoked_queue_permission_blocks_review_and_delivery(self):
        import residents
        task = {"actor": residents.PRIMARY, "source_type": "private"}
        with (patch.object(self.mgr, "require_actor", side_effect=residents.IdentityError()),
              patch.object(self.mgr, "_call_actor_ephemeral", AsyncMock()) as model,
              patch("autonomy._save_private_message", AsyncMock()) as delivery):
            with self.assertRaises(residents.IdentityError):
                await self.mgr._review_with_actor(task, {})
            with self.assertRaises(residents.IdentityError):
                await self.mgr._deliver_actor_message(task, "回执")
        model.assert_not_awaited()
        delivery.assert_not_awaited()

    def test_executor_offline_and_dedup_and_rate_limit(self):
        self.mgr.reset_heartbeats()
        task, err = self.mgr.create_task(actor="aion", title="画画", intent="画只小猫")
        self.assertIsNone(task)
        self.assertIn("离线", err)

        self.mgr.record_heartbeat(dlg.DEFAULT_EXECUTOR_ID)
        t1, err1 = self.mgr.create_task(actor="aion", title="画画", intent="画只小猫")
        self.assertIsNotNone(t1)
        self.assertEqual(err1, "")

        # 防重复执行
        t2, err2 = self.mgr.create_task(actor="aion", title="画画", intent="画只小猫")
        self.assertIsNone(t2)
        self.assertIn("重复", err2)

        # 频率限制
        self.mgr.update_config({"limits": {"daily_limit_per_actor": 1}})
        t3, err3 = self.mgr.create_task(actor="aion", title="另一个任务", intent="做个网页")
        self.assertIsNone(t3)
        self.assertIn("上限", err3)

    async def test_surprise_no_spoiler_and_full_review_rework_loop(self):
        sys_msgs: list[str] = []

        async def _save_sys(msg: str):
            sys_msgs.append(msg)

        # 这套测试只模拟宿主房间查询，不替换真实队列、取消、回传或验收状态。
        from types import SimpleNamespace
        with patch("resident_scenes.roster", AsyncMock(
            return_value=SimpleNamespace(version=3, require=lambda actor: actor),
        )):
            cleaned = await self.mgr.process_commands(
                "晚点给你看个好东西 [委托任务:surprise|晚安纪念册|做一页星空晚安小动画]",
                sender="connor",
                source_type="chatroom",
                source_id="room_1",
                save_system_message=_save_sys,
            )
        self.assertEqual(cleaned, "晚点给你看个好东西")
        # 惊喜不提前剧透
        self.assertEqual(sys_msgs, [])

        # Bridge 轮询派发
        job1 = self.mgr.poll_next_dispatch(executor_id=dlg.DEFAULT_EXECUTOR_ID)
        self.assertIsNotNone(job1)
        self.assertEqual(job1["action"], "create")
        # 隐私边界：执行 prompt 只含任务意图，不含系统秘钥/完整记忆字样
        self.assertIn("做一页星空晚安小动画", job1["prompt"])
        task_id = job1["task_id"]

        self.mgr.mark_dispatched(task_id, ok=True, external_session_id="conv-uuid-001")
        self.assertEqual(self.mgr.get_task(task_id)["status"], "running")

        # 准备预览图和 HTML 产物
        task_dir = Path(self.mgr.get_task(task_id)["artifact_dir"])
        preview_png = task_dir / "preview.png"
        preview_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        (task_dir / "index.html").write_text("<html>hi</html>", encoding="utf-8")

        # 第一轮回传 -> 人格要求返工
        rep1 = self.mgr.receive_report(
            task_id,
            status="done",
            summary="初版星空动画完成",
            image_path=str(preview_png),
            artifact_dir=str(task_dir),
            trigger_review=False,
        )
        with patch.object(
            self.mgr,
            "_review_with_actor",
            AsyncMock(return_value={"decision": "revise", "revision_notes": "星星再亮一点"}),
        ):
            res1 = await self.mgr._review_and_finalize(task_id, rep1["report_id"])
        self.assertEqual(res1["decision"], "revise")
        self.assertEqual(self.mgr.get_task(task_id)["status"], "pending_revise")

        # Bridge 轮询拿到返工任务并沿用 external_session_id
        job2 = self.mgr.poll_next_dispatch(executor_id=dlg.DEFAULT_EXECUTOR_ID)
        self.assertEqual(job2["action"], "revise")
        self.assertEqual(job2["external_session_id"], "conv-uuid-001")
        self.assertIn("星星再亮一点", job2["prompt"])
        self.mgr.mark_dispatched(task_id, ok=True, external_session_id="conv-uuid-001")

        # 第二轮回传 -> 人格验收通过并决定交付与打开
        rep2 = self.mgr.receive_report(
            task_id,
            status="done",
            summary="已调亮星空并优化过渡",
            round_num=2,
            image_path=str(preview_png),
            artifact_dir=str(task_dir),
            trigger_review=False,
        )
        delivered = []

        async def _fake_deliver(task, text, *, attachments=None):
            delivered.append((task["actor"], text, attachments))

        with (
            patch.object(
                self.mgr,
                "_review_with_actor",
                AsyncMock(
                    return_value={
                        "decision": "accept",
                        "notify_user": True,
                        "user_message": "给你做了个星空小动画，快看看。",
                        "attach_image": True,
                        "open_on_desktop": True,
                    }
                ),
            ),
            patch.object(self.mgr, "_deliver_actor_message", side_effect=_fake_deliver),
        ):
            res2 = await self.mgr._review_and_finalize(task_id, rep2["report_id"])

        self.assertEqual(res2["status"], "done")
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], "connor")
        self.assertEqual(len(delivered[0][2]), 1)

        # 下一次 poll 收到安全 open_display 任务
        open_job = self.mgr.poll_next_dispatch(executor_id=dlg.DEFAULT_EXECUTOR_ID)
        self.assertIsNotNone(open_job)
        self.assertEqual(open_job["action"], "open_display")
        self.assertTrue(open_job["target"].startswith("file://"))

    async def test_flow_replays_and_work_isolation(self):
        task, err = self.mgr.create_task(
            actor="aion", kind="flow_video", title="冬夜窗灯", intent="冬夜的窗灯和蒸汽",
            source_id="original",
        )
        self.assertEqual(err, "")
        task_id = task["id"]
        with patch.object(dlg, "_is_enabled", return_value=True):
            job = self.mgr.poll_next_dispatch()
            self.assertIn("--claim-generation <页面报价>", job["prompt"])
            with self.assertRaises(ValueError):
                self.mgr.claim_generation(task_id, 1, None)
            self.mgr.claim_generation(task_id, 1, 24)
            with self.assertRaises(ValueError):
                self.mgr.claim_generation(task_id, 1, 24)
            self.mgr.mark_dispatched(task_id, ok=True, external_session_id="smoke-session")
            path = Path(task["artifact_dir"]) / "clip.mp4"
            path.write_bytes(b"\0\0\0\x18ftypmp42" + b"\0" * 16)
            with self.assertRaises(ValueError):
                self.mgr.receive_report(
                    task_id, status="done", summary="异轮次", files=[str(path)],
                    round_num=2, trigger_review=False,
                )
            foreign = self.tmp / "outside.mp4"
            foreign.write_bytes(path.read_bytes())
            with self.assertRaises(ValueError):
                self.mgr.receive_report(
                    task_id, status="done", summary="目录外", files=[str(foreign)],
                    trigger_review=False,
                )
            report = self.mgr.receive_report(
                task_id, status="done", summary="已生成", files=[str(path)], trigger_review=False,
            )
            late = self.mgr.mark_dispatched(task_id, ok=True, external_session_id="late")
            self.assertEqual(late["status"], "reviewing")
            with self.assertRaises(ValueError):
                self.mgr.receive_report(
                    task_id, status="done", summary="重复", files=[str(path)], trigger_review=False,
                )
            with patch.object(self.mgr, "_review_with_actor", AsyncMock(return_value={})):
                with self.assertRaises(ValueError):
                    await self.mgr._review_and_finalize(task_id, report["report_id"])
            self.assertEqual(self.mgr.get_task(task_id)["status"], "reviewing")
            with (
                patch.object(self.mgr, "_review_with_actor", AsyncMock(return_value={"decision": "keep"})),
                patch.object(self.mgr, "_deliver_actor_message", AsyncMock()) as send,
                patch("recent_thoughts.create_long_term_thought_card", AsyncMock()) as card,
                patch("recent_thoughts.save_recent_thought", AsyncMock()) as recent,
            ):
                await self.mgr._review_and_finalize(task_id, report["report_id"])
                send.assert_not_awaited()
                card.assert_not_awaited()
                recent.assert_not_awaited()
            self.assertIn("冬夜窗灯", self.mgr.work_context("aion", "又聊到冬夜"))
            self.assertNotIn("冬夜窗灯", self.mgr.work_context("connor", "又聊到冬夜"))
            self.assertNotIn("冬夜窗灯", " ".join(self.mgr.recent_history_for_variety("connor")))
            req = f"给你看。[分享作品:{task_id}]"
            self.assertEqual(self.mgr.work_attachments(req, actor="connor", message_id="m", private=True)[1], [])
            self.assertEqual(self.mgr.work_attachments(req, actor="aion", message_id="m", private=False)[1], [])
            self.assertEqual(
                self.mgr.work_attachments(req, actor="aion", message_id="m", private=True),
                ("给你看。", [f"/api/delegation-media/m/{task_id}/work.mp4"]),
            )
            self.assertFalse(path.exists())
            self.assertTrue(self.mgr.media_path(task_id, "work.mp4").is_file())

    async def test_only_chosen_thoughts_link_the_finished_work_without_sending(self):
        task, err = self.mgr.create_task(
            actor="aion", kind="flow_music", title="木吉他练习", intent="原创纯音乐", source_id="original",
        )
        self.assertTrue(task, err)
        task_id = task["id"]
        card_id = "mem_lan_thought_linked"
        with (
            patch.object(dlg, "_is_enabled", return_value=True),
            patch("recent_thoughts.create_long_term_thought_card", AsyncMock(return_value={"id": card_id})) as card,
            patch("recent_thoughts.save_recent_thought", AsyncMock(return_value={"id": "thought_linked"})) as recent,
            patch.object(self.mgr, "_deliver_actor_message", AsyncMock()) as send,
        ):
            self.mgr.poll_next_dispatch()
            self.mgr.mark_dispatched(task_id, ok=True, external_session_id="music")
            self.mgr.claim_generation(task_id, 1, None)
            path = Path(task["artifact_dir"]) / "clip.mp3"
            path.write_bytes(b"ID3" + b"\0" * 24)
            report = self.mgr.receive_report(
                task_id, status="done", summary="完成", files=[str(path)], trigger_review=False,
            )
            with patch.object(self.mgr, "_review_with_actor", AsyncMock(return_value={
                "decision": "keep",
                "thought_card": {"content": "我喜欢简洁的节奏", "keywords": "节奏,木吉他"},
                "recent_thought": f"下次聊到旅行时，可以考虑分享。[分享作品:{task_id}]",
            })):
                await self.mgr._review_and_finalize(task_id, report["report_id"])
            card.assert_awaited_once_with(
                "aion", "我喜欢简洁的节奏", keywords="节奏,木吉他", source_ref=task_id, idempotency_key=task_id,
            )
            recent.assert_awaited_once_with(
                "aion", "下次聊到旅行时，可以考虑分享。", source_action="delegation_work", source_ref=task_id,
            )
        send.assert_not_awaited()
        self.assertEqual("", self.mgr.work_context("aion", "午餐"))
        self.assertIn(task_id, self.mgr.work_context("aion", "午餐", recalled_card_ids={card_id}))
        self.assertIn(task_id, self.mgr.work_context("aion", work_refs={task_id}))
        self.assertEqual("", self.mgr.work_context("connor", recalled_card_ids={card_id}, work_refs={task_id}))
        self.mgr.media_path(task_id, "work.mp3").unlink()
        self.assertEqual("", self.mgr.work_context("aion", recalled_card_ids={card_id}))

    async def test_music_resumes_same_window_without_inventing_a_quote_or_permitting_retry(self):
        with patch.object(dlg, "_is_enabled", return_value=True):
            task, err = self.mgr.create_task(
                actor="aion", kind="flow_music", title="雾里的琴声", intent="原创纯音乐", source_id="session",
            )
            self.assertTrue(task, err)
            task_id = task["id"]
            job = self.mgr.poll_next_dispatch()
            self.assertIn("--status needs_window", job["prompt"])
            self.assertIn("--resume-in-window", job["prompt"])
            self.assertIn("--claim-generation\n", job["prompt"])
            report = self.mgr.receive_report(
                task_id, status="needs_window", summary="浏览器需要打开原来的 Hub 窗口",
                trigger_review=False,
            )
            late_ack = self.mgr.mark_dispatched(task_id, ok=True, external_session_id="music-window")
            self.assertEqual(late_ack["status"], "reviewing")
            self.assertEqual(late_ack["external_session_id"], "music-window")
            with patch.object(self.mgr, "_deliver_actor_message", AsyncMock()) as notify:
                await self.mgr._review_and_finalize(task_id, report["report_id"])
            self.assertIn("回复‘继续’", notify.await_args.args[1])
            self.assertEqual(self.mgr.get_task(task_id)["status"], "awaiting_window")
            self.assertIsNone(self.mgr.poll_next_dispatch())
            self.assertEqual(self.mgr.resume_in_window(task_id, 1), 2)
            self.assertEqual(self.mgr.get_task(task_id)["external_session_id"], "music-window")
            with self.assertRaises(ValueError):
                self.mgr.claim_generation(task_id, 1, None)
            self.mgr.claim_generation(task_id, 2, None)
            claimed = self.mgr.get_task(task_id)
            self.assertIsNone(claimed["generation_quote"])
            self.assertEqual(claimed["generation_claimed"], 1)
            with self.assertRaises(ValueError):
                self.mgr.claim_generation(task_id, 2, None)
            result = self.mgr.receive_report(
                task_id, status="needs_window", summary="提交后浏览器断开", round_num=2,
                trigger_review=False,
            )
            self.assertEqual(result["status"], "consumption_unknown")
            with self.assertRaises(ValueError):
                self.mgr.resume_in_window(task_id, 2)

    def test_flow_does_not_repeat_an_uncertain_submission(self):
        with patch.object(dlg, "_is_enabled", return_value=True):
            task, _ = self.mgr.create_task(actor="aion", kind="flow_music", title="雨声", intent="原创雨声音乐")
            start = time.time()
            self.mgr.poll_next_dispatch(now=start)
            self.mgr.mark_dispatched(task["id"], ok=True, now=start)
            self.mgr.claim_generation(task["id"], 1, 5)
            result = self.mgr.receive_report(
                task["id"], status="failed", summary="点击后断线", trigger_review=False,
            )
            self.assertEqual(result["status"], "consumption_unknown")
            waiting, _ = self.mgr.create_task(actor="connor", kind="flow_music", title="午后", intent="原创木吉他")
            recreated = dlg.AgentDelegationManager(
                base_dir=self.base_dir, uploads_dir=self.uploads_dir,
            )
            self.assertIsNone(recreated.poll_next_dispatch())
            self.assertEqual(recreated.get_task(waiting["id"])["status"], "queued")
            with self.assertRaises(ValueError):
                recreated.claim_generation(task["id"], 1, 5)

    async def test_media_requires_authenticated_resident_message_not_just_task_id(self):
        from httpx import ASGITransport, AsyncClient
        from database import get_db, init_db, DB_PATH
        from home_authorization import AccessPolicy, HomeAuthorizationMiddleware
        from routes.agent_delegation import media_router

        for path in (config.DATA_DIR, config.DB_PATH, DB_PATH):
            self.assertTrue(Path(path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        await init_db()
        task, _ = self.mgr.create_task(actor="aion", title="播放验证", intent="原创视频", kind="flow_video")
        task_id = task["id"]
        path = Path(task["artifact_dir"]) / "test.mp4"
        payload = b"\0\0\0\x18ftypmp42" + b"\0" * 16
        path.write_bytes(payload)
        with patch.object(dlg, "_is_enabled", return_value=True):
            self.mgr.poll_next_dispatch()
            self.mgr.claim_generation(task_id, 1, 0)
            self.mgr.receive_report(
                task_id, status="done", summary="已生成", files=[str(path)], trigger_review=False,
            )
        app = FastAPI()
        app.include_router(media_router)
        app.add_middleware(HomeAuthorizationMiddleware, policy=AccessPolicy())
        url = f"/api/delegation-media/authorized-message/{task_id}/work.mp4"
        with patch("routes.agent_delegation.agent_delegation_mgr", self.mgr):
            async with AsyncClient(
                transport=ASGITransport(app=app, client=("127.0.0.1", 50200)),
                base_url="http://127.0.0.1:8080",
            ) as client:
                self.assertEqual((await client.get(url)).status_code, 404)
                async with get_db() as db:
                    now = time.time()
                    await db.execute(
                        "INSERT INTO conversations (id,title,model,created_at,updated_at) VALUES (?,?,?,?,?)",
                        ("media-fixture", "播放测试", "", now, now),
                    )
                    await db.execute(
                        "INSERT INTO messages (id,conv_id,role,content,created_at,attachments) VALUES (?,?,?,?,?,?)",
                        ("authorized-message", "media-fixture", "user", "伪造附件", now, json.dumps([url])),
                    )
                    await db.commit()
                self.assertEqual((await client.get(url)).status_code, 404)
                async with get_db() as db:
                    await db.execute("UPDATE messages SET role='assistant' WHERE id='authorized-message'")
                    await db.commit()
                partial = await client.get(url, headers={"Range": "bytes=0-7"})
                self.assertEqual(partial.status_code, 206)
                self.assertEqual(partial.content, payload[:8])
            async with AsyncClient(
                transport=ASGITransport(app=app, client=("192.0.2.1", 50200)),
                base_url="http://127.0.0.1:8080",
            ) as client:
                self.assertEqual((await client.get(url)).status_code, 403)

    def test_flow_creation_cannot_be_explicitly_requested_through_generic_task(self):
        task, reason = self.mgr.create_task(
            actor="aion", kind="creative", title="出一首歌", intent="请进 Flow Music 生成",
        )
        self.assertIsNone(task)
        self.assertIn("专门", reason)
        research, err = self.mgr.create_task(
            actor="aion", kind="research", title="Flow 调研", intent="只读核实 Google Flow 的公开规格",
        )
        self.assertTrue(research, err)

    def test_flow_quota_is_shared_until_confirmed_reset(self):
        with patch.object(dlg, "_is_enabled", return_value=True):
            first, _ = self.mgr.create_task(actor="aion", kind="flow_video", title="暮色", intent="原创短片")
            self.mgr.poll_next_dispatch()
            self.mgr.receive_report(
                first["id"], status="quota_exhausted", summary="当期已用完",
                quota_reset_at=time.time() + 86400, trigger_review=False,
            )
            task, reason = self.mgr.create_task(
                actor="connor", kind="flow_video", title="试验", intent="原创影像",
            )
            self.assertIsNone(task)
            self.assertIn("保存创意", reason)
            self.assertIn("保存创意", self.mgr.build_ability_prompt(actor="connor"))
            music, err = self.mgr.create_task(
                actor="connor", kind="flow_music", title="另一个服务", intent="原创音乐",
            )
            self.assertTrue(music, err)

    async def test_delivery_uses_exact_window_and_stable_id(self):
        task, _ = self.mgr.create_task(
            actor="aion", title="原窗口", intent="画贺卡", source_id="original",
        )
        with (
            patch("autonomy._save_aion_private_message", AsyncMock()) as deliver,
            patch("autonomy._save_private_message", AsyncMock()) as follow_active,
        ):
            await self.mgr._deliver_actor_message(task, "结果")
            deliver.assert_awaited_once_with(
                "结果", None, target_conversation="original", delivery_id=f"msg_{task['id']}",
            )
            follow_active.assert_not_awaited()

    async def test_delivery_retry_after_commit_does_not_write_a_second_message(self):
        from autonomy import manager
        from database import DB_PATH, get_db, init_db

        for path in (config.DATA_DIR, config.DB_PATH, DB_PATH):
            self.assertTrue(Path(path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        await init_db()
        now = time.time()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id,title,model,created_at,updated_at) VALUES (?,?,?,?,?)",
                ("delivery-retry", "原窗口", "", now, now),
            )
            await db.commit()
        task, _ = self.mgr.create_task(
            actor="aion", title="待交付", intent="测试断线", source_id="delivery-retry",
        )
        with patch.object(dlg, "_is_enabled", return_value=True):
            self.mgr.poll_next_dispatch()
            report = self.mgr.receive_report(task["id"], status="done", summary="好了", trigger_review=False)
            with (
                patch.object(self.mgr, "_review_with_actor", AsyncMock(return_value={
                    "decision": "accept", "notify_user": True, "user_message": "已完成。",
                })),
                patch.object(manager, "broadcast", AsyncMock(side_effect=OSError("提交后断线"))),
            ):
                with self.assertRaises(OSError):
                    await self.mgr._review_and_finalize(task["id"], report["report_id"])
            reopened = dlg.AgentDelegationManager(base_dir=self.base_dir, uploads_dir=self.uploads_dir)
            pending = reopened.get_task(task["id"])
            self.assertEqual(pending["status"], "delivery_pending")
            with patch.object(manager, "broadcast", AsyncMock()) as broadcast:
                await reopened._finish_delivery(pending, report["report_id"])
                broadcast.assert_not_awaited()
            self.assertEqual(reopened.get_task(task["id"])["status"], "done")
        async with get_db() as db:
            rows = await (await db.execute(
                "SELECT id, conv_id FROM messages WHERE conv_id=?", ("delivery-retry",),
            )).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(f"msg_{task['id']}", "delivery-retry")])

    def test_two_mode_cancellation_queued_vs_running(self):
        # 1) 取消排队任务：立即生效，不会被派发
        t_queued, _ = self.mgr.create_task(actor="aion", title="排队任务", intent="写首诗配图")
        res_q = self.mgr.cancel_task(t_queued["id"], reason="不需要了")
        self.assertEqual(res_q["mode"], "immediate_queue_cancel")
        self.assertEqual(self.mgr.get_task(t_queued["id"])["status"], "cancelled")
        self.assertIsNone(self.mgr.poll_next_dispatch(executor_id=dlg.DEFAULT_EXECUTOR_ID))

        # 2) 中止运行中任务：进入 cancelling，下发高优先级 cancel 控制指令给执行器
        t_run, _ = self.mgr.create_task(actor="aion", title="运行中任务", intent="制作长视频")
        job = self.mgr.poll_next_dispatch(executor_id=dlg.DEFAULT_EXECUTOR_ID)
        self.mgr.mark_dispatched(job["task_id"], ok=True, external_session_id="conv-running-99")

        res_r = self.mgr.cancel_task(t_run["id"], reason="立即停止")
        self.assertEqual(res_r["mode"], "active_abort_requested")
        self.assertEqual(self.mgr.get_task(t_run["id"])["status"], "cancelling")

        # Bridge 轮询优先收到 cancel 控制任务
        cancel_job = self.mgr.poll_next_dispatch(executor_id=dlg.DEFAULT_EXECUTOR_ID)
        self.assertIsNotNone(cancel_job)
        self.assertEqual(cancel_job["action"], "cancel")
        self.assertEqual(cancel_job["external_session_id"], "conv-running-99")

        # 已中止中的任务拒绝迟到回传
        with self.assertRaises(ValueError):
            self.mgr.receive_report(t_run["id"], status="done", summary="迟到结果", trigger_review=False)

        # Bridge 确认中止完成
        self.mgr.mark_cancelled(t_run["id"], ok=True, detail="stopped")
        self.assertEqual(self.mgr.get_task(t_run["id"])["status"], "cancelled")

    def test_task_timeout_transitions_to_failed(self):
        self.mgr.update_config({"limits": {"task_timeout_seconds": 60}})
        base_ts = 1_750_000_000.0
        self.mgr.record_heartbeat(dlg.DEFAULT_EXECUTOR_ID, now=base_ts)
        t, err = self.mgr.create_task(actor="aion", title="超时任务", intent="长时间渲染", now=base_ts)
        self.assertEqual(err, "")
        self.assertIsNotNone(t)
        self.mgr.poll_next_dispatch(executor_id=dlg.DEFAULT_EXECUTOR_ID, now=base_ts + 1.0)
        self.mgr.mark_dispatched(t["id"], ok=True, external_session_id="conv-t", now=base_ts + 2.0)

        # 超过 60 秒后下一次 poll 自动标记超时失败
        self.mgr.poll_next_dispatch(executor_id=dlg.DEFAULT_EXECUTOR_ID, now=base_ts + 100.0)
        updated = self.mgr.get_task(t["id"])
        self.assertEqual(updated["status"], "failed")
        self.assertIn("超时", updated["last_error"])

    def test_permission_tiers_preauth_revocation_and_destructive_guard(self):
        # 默认安全创作档：不包含 desktop_surprise
        caps_default = policy.effective_capabilities(
            self.mgr.get_config(),
            actor="aion",
            executor_id=dlg.DEFAULT_EXECUTOR_ID,
            executor_supported=dlg.AntigravityDesktopAdapter.spec.capabilities,
        )
        self.assertNotIn("desktop_surprise", caps_default)

        # 独立预授权壁纸/通知后立即生效，无需切换大档位，且随时可撤销
        self.mgr.update_config({"preauthorized_desktop_actions": {"wallpaper": True}})
        caps_preauth = policy.effective_capabilities(
            self.mgr.get_config(),
            actor="aion",
            executor_id=dlg.DEFAULT_EXECUTOR_ID,
            executor_supported=dlg.AntigravityDesktopAdapter.spec.capabilities,
        )
        self.assertIn("desktop_surprise", caps_preauth)

        self.mgr.update_config({"preauthorized_desktop_actions": {"wallpaper": False}})
        caps_revoked = policy.effective_capabilities(
            self.mgr.get_config(),
            actor="aion",
            executor_id=dlg.DEFAULT_EXECUTOR_ID,
            executor_supported=dlg.AntigravityDesktopAdapter.spec.capabilities,
        )
        self.assertNotIn("desktop_surprise", caps_revoked)

        # 开放档位支持日常工作，但依然硬拦截小家核心目录/数据目录/系统目录的破坏操作
        self.mgr.update_config({"permission_tier": policy.TIER_OPEN_WORKSPACE})
        cfg = self.mgr.get_config()

        # 作品目录内定向清理允许
        sub_task = self.mgr.artifacts_dir / "dlg_1"
        sub_task.mkdir(parents=True, exist_ok=True)
        d_ok = policy.evaluate_action_safety(
            action_type="delete",
            target_paths=[str(sub_task / "tmp.txt")],
            config=cfg,
            artifacts_root=self.mgr.artifacts_dir,
        )
        self.assertTrue(d_ok.allowed)

        # 禁止清空整个作品根目录
        d_wipe_root = policy.evaluate_action_safety(
            action_type="delete",
            target_paths=[str(self.mgr.artifacts_dir)],
            recursive=True,
            force=True,
            config=cfg,
            artifacts_root=self.mgr.artifacts_dir,
        )
        self.assertFalse(d_wipe_root.allowed)

        # 禁止删除小家代码目录、真实 data/ 备份目录
        d_code = policy.evaluate_action_safety(
            action_type="delete",
            target_paths=[str(policy.REPO_ROOT / "aion-chat")],
            recursive=True,
            force=True,
            command_text="Remove-Item -Recurse -Force aion-chat",
            config=cfg,
            artifacts_root=self.mgr.artifacts_dir,
        )
        self.assertFalse(d_code.allowed)
        self.assertIn("aionshome_backend", d_code.matched_zones)

        d_backup = policy.evaluate_action_safety(
            action_type="overwrite",
            target_paths=[str(config.DATA_DIR / "backups" / "latest.zip")],
            config=cfg,
            artifacts_root=self.mgr.artifacts_dir,
        )
        self.assertFalse(d_backup.allowed)

        # 对外发送/支付需单独授权
        d_pay = policy.evaluate_action_safety(action_type="payment", config=cfg)
        self.assertFalse(d_pay.allowed)
        self.assertTrue(d_pay.requires_explicit_approval)

        # 按人格限制执行器权限
        self.mgr.update_config({"actor_policies": {"guest_ai": {"enabled": False}}})
        t_denied, err_denied = self.mgr.create_task(actor="guest_ai", title="测试", intent="测试任务")
        self.assertIsNone(t_denied)
        self.assertIn("权限已关闭", err_denied)

    async def test_autonomy_background_delegation(self):
        import autonomy

        with (
            patch.object(dlg, "agent_delegation_mgr", self.mgr),
            patch("capabilities.is_capability_enabled", return_value=True),
            patch.object(autonomy, "_actor_context", AsyncMock(return_value=[{"role": "system", "content": "sys"}])),
            patch.object(
                autonomy,
                "_call_actor",
                AsyncMock(
                    return_value=json.dumps(
                        {
                            "action": "delegate",
                            "executor": "auto",
                            "kind": "creative",
                            "title": "插画贺卡",
                            "intent": "画一张手绘风格的小猫贺卡",
                        },
                        ensure_ascii=False,
                    )
                ),
            ),
        ):
            res = await autonomy._run_agent_delegation("aion")

        self.assertTrue(res.get("delegated"))
        task = self.mgr.get_task(res["task_id"])
        self.assertEqual(task["trigger_origin"], "autonomy")
        self.assertEqual(task["title"], "插画贺卡")

    def test_routes_local_guard_and_bridge_sidecar_and_backup_registration(self):
        app = FastAPI()
        app.include_router(delegation_router)
        client = TestClient(app, base_url="http://127.0.0.1:8080", client=("127.0.0.1", 50000))

        with patch("routes.agent_delegation.agent_delegation_mgr", self.mgr):
            # 跨站 Origin 必须被 require_local_request 拒绝
            bad = client.post(
                "/api/agent-delegation/bridge/poll",
                json={"executor_id": dlg.DEFAULT_EXECUTOR_ID},
                headers={"Origin": "https://evil.example"},
            )
            self.assertEqual(bad.status_code, 403)

            # 合法回环 + 同源 Origin 通过
            good = client.post(
                "/api/agent-delegation/bridge/poll",
                json={"executor_id": dlg.DEFAULT_EXECUTOR_ID},
                headers={"Origin": "http://127.0.0.1:8080"},
            )
            self.assertEqual(good.status_code, 200)
            self.assertTrue(good.json()["ok"])

            # 策略配置与状态读取
            st = client.get("/api/agent-delegation/status")
            self.assertEqual(st.status_code, 200)
            self.assertTrue(st.json()["any_executor_online"])

        # Sidecar 模块配置与取消中止逻辑
        bridge_mod = _load_module_from_path(
            "test_bridge_daemon",
            Path(__file__).resolve().parent / "sidecars" / "aionshome-agent-bridge" / "bridge_daemon.py",
        )
        install_mod = _load_module_from_path(
            "test_install_sidecar",
            Path(__file__).resolve().parent / "sidecars" / "aionshome-agent-bridge" / "install_sidecar.py",
        )

        sidecar_cfg = install_mod.build_sidecar_config(
            python_exe=Path("python.exe"),
            daemon_path=Path("bridge_daemon.py"),
            artifacts_dir=self.mgr.artifacts_dir,
            report_script=dlg.REPORT_SCRIPT_PATH,
            endpoint="http://127.0.0.1:8080",
            tier="desktop_surprise",
        )
        self.assertIn("agent_permissions", sidecar_cfg)
        self.assertIn("command(powershell)", sidecar_cfg["agent_permissions"]["access_grants"])

        with (
            patch.object(bridge_mod, "BRIDGE_LOG", self.tmp / "bridge.log"),
            patch.object(bridge_mod, "_run_agentapi") as mock_run,
            patch.object(bridge_mod, "post_json", return_value={"ok": True}) as mock_post,
        ):
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = ""
            mock_run.return_value.stderr = ""
            ok, _ = bridge_mod.abort_running_task(
                "dlg_x",
                session_id="conv-123",
                reason="用户中止",
                endpoint="http://127.0.0.1:8080",
            )
            self.assertTrue(ok)
            self.assertTrue(mock_run.called)
            self.assertTrue(mock_post.called)

        # 确认备份服务已纳入独立模块数据库、配置与作品目录
        self.assertIn("agent_delegation/delegation.sqlite3", backup_service.EXTRA_DBS)
        self.assertIn("agent_delegation/config.json", backup_service.EXTRA_FILES)
        self.assertIn("agent_delegation/artifacts", backup_service.EXTRA_DIRS)

    def test_install_sidecar_blocks_prod_overwrite_and_supports_isolated_name(self):
        install_mod = _load_module_from_path(
            "test_install_sidecar_isolation",
            Path(__file__).resolve().parent / "sidecars" / "aionshome-agent-bridge" / "install_sidecar.py",
        )
        fake_home = self.tmp / "fake_home"
        prod_dir = fake_home / ".gemini" / "config" / "sidecars" / install_mod.SIDECAR_NAME
        prod_dir.mkdir(parents=True, exist_ok=True)
        sentinel = '{"sentinel": "prod"}'
        (prod_dir / "sidecar.json").write_text(sentinel, encoding="utf-8")

        fake_main_repo = self.tmp / "main_repo"
        (fake_main_repo / ".git").mkdir(parents=True, exist_ok=True)
        fake_worktree = self.tmp / "wt"
        fake_worktree.mkdir(parents=True, exist_ok=True)
        (fake_worktree / ".git").write_text(
            f"gitdir: {(fake_main_repo / '.git' / 'worktrees' / 'wt').as_posix()}\n",
            encoding="utf-8",
        )

        smoke_artifacts = self.tmp / "smoke_artifacts"

        with patch.object(Path, "home", return_value=fake_home), patch.object(install_mod, "REPO_ROOT", fake_main_repo):
            # 非正式端口不得覆盖正式名
            rc = install_mod.main(["--endpoint", "http://127.0.0.1:18083"])
            self.assertEqual(rc, 2)
            self.assertEqual((prod_dir / "sidecar.json").read_text(encoding="utf-8"), sentinel)

            # 自定义 artifacts-dir 不得覆盖正式名
            rc = install_mod.main(["--artifacts-dir", str(smoke_artifacts)])
            self.assertEqual(rc, 2)
            self.assertEqual((prod_dir / "sidecar.json").read_text(encoding="utf-8"), sentinel)

            # 隔离名称可以独立安装与撤销，不碰正式配置
            rc = install_mod.main([
                "--name", "aionshome-agent-bridge-dev",
                "--endpoint", "http://127.0.0.1:18083",
                "--artifacts-dir", str(smoke_artifacts),
            ])
            self.assertEqual(rc, 0)
            dev_dir = fake_home / ".gemini" / "config" / "sidecars" / "aionshome-agent-bridge-dev"
            dev_cfg = json.loads((dev_dir / "sidecar.json").read_text(encoding="utf-8"))
            self.assertIn("aionshome-agent-bridge-dev", dev_cfg["display_name"])
            self.assertIn("http://127.0.0.1:18083", dev_cfg["args"])
            self.assertEqual((prod_dir / "sidecar.json").read_text(encoding="utf-8"), sentinel)

            rc = install_mod.main(["--name", "aionshome-agent-bridge-dev", "--revoke"])
            self.assertEqual(rc, 0)
            self.assertFalse(dev_dir.exists())
            self.assertEqual((prod_dir / "sidecar.json").read_text(encoding="utf-8"), sentinel)

        # 独立 worktree 下默认禁止覆盖或撤销正式名
        with patch.object(Path, "home", return_value=fake_home), patch.object(install_mod, "REPO_ROOT", fake_worktree):
            self.assertEqual(install_mod.main([]), 2)
            self.assertEqual(install_mod.main(["--revoke"]), 2)
            self.assertTrue(prod_dir.exists())
            self.assertEqual((prod_dir / "sidecar.json").read_text(encoding="utf-8"), sentinel)


if __name__ == "__main__":
    unittest.main()
