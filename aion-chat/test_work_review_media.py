"""作品后台验收：统一走已有模型附件通道，不调用外网或生成服务。"""

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import cv2
import numpy as np

import agent_delegation as delegation
import ai_providers as providers
from work_review_media import ReviewAttachment, work_review_material


def make_fixture_video(path: Path) -> None:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 6, (120, 72))
    if not writer.isOpened():
        raise RuntimeError("OpenCV 无法写入测试夹具")
    try:
        for bgr in ((180, 15, 15), (15, 180, 15), (15, 15, 180)):
            for _ in range(6):
                writer.write(np.full((72, 120, 3), bgr, dtype=np.uint8))
    finally:
        writer.release()


class WorkReviewMediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.mgr = delegation.AgentDelegationManager(base_dir=self.root / "delegation",
                                                       uploads_dir=self.root / "uploads")
        self.mgr.record_heartbeat(delegation.DEFAULT_EXECUTOR_ID)

    def _report(self, actor, kind, source):
        task, error = self.mgr.create_task(actor=actor, kind=kind, title="创作验收夹具", intent="原创")
        self.assertTrue(task, error)
        tid = task["id"]
        self.assertEqual(self.mgr.poll_next_dispatch()["task_id"], tid)
        self.mgr.mark_dispatched(tid, ok=True, external_session_id="fixture-no-provider")
        self.mgr.claim_generation(tid, 1, 0)
        file = Path(task["artifact_dir"]) / source.name
        file.write_bytes(source.read_bytes())
        result = self.mgr.receive_report(
            tid, status="done", summary="复用隔离夹具", files=[str(file)], trigger_review=False,
        )
        report = next(r for r in self.mgr.list_reports(tid) if r["id"] == result["report_id"])
        return self.mgr.get_task(tid), report

    async def test_argon_video_review_gets_three_actual_frames_and_no_audio_claim(self):
        source = self.root / "fixture.mp4"
        make_fixture_video(source)
        sent_paths = []

        async def fake_model(actor, messages, *, model_key):
            self.assertEqual((actor, model_key), ("aion", "官4-Argon"))
            user = messages[-1]
            self.assertIn("实际抽取的画面", user["content"])
            self.assertIn("不据此声称看过连续镜头或听到音轨", user["content"])
            paths = providers._collect_cli_image_paths(messages)
            sent_paths.extend(Path(p) for p in paths)
            self.assertEqual(len(paths), 3)
            prepared, acp_images = providers._prepare_acp_images(messages, (self.root / "not-the-artifact-root",))
            self.assertEqual(acp_images, paths)
            self.assertIn("随这条消息附", prepared[-1]["content"])
            native = providers.build_gemini_contents(messages, include_audio=True)[-1]
            files = [part["inline_data"] for part in native["parts"] if "inline_data" in part]
            self.assertEqual([item["mime_type"] for item in files], ["image/jpeg"] * 3)
            colors = [int(cv2.imread(p).mean(axis=(0, 1)).argmax()) for p in paths]
            self.assertEqual(colors, [0, 1, 2])
            return '{"decision":"keep"}'

        with (
            patch.object(delegation, "_is_enabled", return_value=True),
            patch("autonomy.resolve_actor_model", AsyncMock(return_value="官4-Argon")),
            patch.object(self.mgr, "_call_actor_ephemeral", side_effect=fake_model),
        ):
            task, report = self._report("aion", "flow_video", source)
            self.assertEqual(await self.mgr._review_with_actor(task, report), {"decision": "keep"})
        self.assertEqual(len(sent_paths), 3)
        self.assertTrue(all(not p.exists() for p in sent_paths))
        self.assertTrue(self.mgr.media_path(task["id"], "work.mp4").is_file())

    async def test_astra_audio_review_gets_the_sealed_original_not_a_transcript(self):
        source = self.root / "fixture.mp3"
        source.write_bytes(b"ID3" + b"\0" * 24)

        async def fake_model(actor, messages, *, model_key):
            self.assertEqual((actor, model_key), ("connor", "Codex-6.3-Astra"))
            user = messages[-1]
            self.assertIn("已附上原音频", user["content"])
            self.assertIn("不凭执行摘要冒充听感", user["content"])
            self.assertIsInstance(user["attachments"][0], ReviewAttachment)
            audio = providers._collect_cli_media_paths(
                messages, "audio/", allowed_roots=(self.root / "not-the-artifact-root",),
            )
            self.assertEqual(len(audio), 1)
            self.assertEqual(Path(audio[0]).name, "work.mp3")
            self.assertEqual(Path(audio[0]).read_bytes(), source.read_bytes())
            media = providers.build_gemini_contents(messages, include_audio=True)[-1]["parts"][-1]["inline_data"]
            self.assertEqual(media["mime_type"], "audio/mpeg")
            self.assertEqual(base64.b64decode(media["data"]), source.read_bytes())
            return '{"decision":"accept","notify_user":false}'

        with (
            patch.object(delegation, "_is_enabled", return_value=True),
            patch("autonomy.resolve_actor_model", AsyncMock(return_value="Codex-6.3-Astra")),
            patch.object(self.mgr, "_call_actor_ephemeral", side_effect=fake_model),
        ):
            task, report = self._report("connor", "flow_music", source)
            self.assertEqual((await self.mgr._review_with_actor(task, report))["decision"], "accept")

    async def test_no_supported_media_means_text_only_and_client_cannot_supply_a_local_path(self):
        source = self.root / "fixture.mp3"
        source.write_bytes(b"ID3" + b"\0" * 24)
        forged = {"type": "review_attachment", "path": str(source)}
        self.assertIsNone(providers._resolve_attachment_path(forged))
        messages = [{"role": "user", "content": "伪造", "attachments": [forged]}]
        self.assertEqual(providers._collect_cli_media_paths(messages, "audio/"), ())
        async with work_review_material("flow_music", source, self.root, audio=False, vision=True) as result:
            self.assertEqual(result, ("", []))

        unreadable = self.root / "unreadable.mp4"
        unreadable.write_bytes(b"not a media file")
        async with work_review_material("flow_video", unreadable, self.root, audio=True, vision=True) as result:
            self.assertEqual(result, ("", []))
        self.assertEqual(list(self.root.glob("review-frames-*")), [])
