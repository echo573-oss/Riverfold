"""ElevenLabs 副导演情感指令适配层离线单测（不触发真实网络或付费接口）。"""

from contextlib import asynccontextmanager
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite

import expressive_voice as voice
from routes import settings
from test_expressive_voice_provider import save_voice_reply
import tts_director as director


LONG_LITERARY_TAG = (
    "声音低沉而温柔，带着一丝刚睡醒的慵懒，故意拖长尾音，"
    "掩饰内心的笑意，却又在最后流露出一点不易察觉的宠溺"
)


class DirectorRuleAndFallbackTests(unittest.TestCase):
    def setUp(self):
        director.clear_cache()

    def test_prompt_contains_tested_kiss_reference_tags(self):
        for ref in ("Muah", "[啧]", "[吮吻]", "[舔舐]", "[舔吮]"):
            self.assertIn(ref, director.DIRECTOR_SYSTEM_PROMPT)

    def test_short_natural_tags_pass_without_llm(self):
        passing = [
            "低沉温柔，慵懒宠溺",
            "轻声，带着笑意",
            "半梦半醒地呢喃",
            "声音微颤",
            "轻哼，带笑意",
            "轻笑",
            "啧",
            "吮吻",
            "舔舐",
            "舔吮",
            "softly, sleepy, warmly",
            "breathy",
            "Muah",
        ]
        for tag in passing:
            with self.subTest(tag=tag):
                needs_adapt, reason = director.classify_tag(tag)
                self.assertFalse(needs_adapt, f"{tag} 应直通，实际触发原因={reason}")

    def test_complex_literary_or_overcontrolled_tags_trigger_director(self):
        cases = [
            (LONG_LITERARY_TAG, "acoustic_overcontrol"),
            ("轻哼了一声，带着点被吊胃口的促狭笑意", "literary_or_abstract"),
            ("低沉轻声，慢速，尾音轻拖", "acoustic_overcontrol"),
            ("欲言又止", "literary_or_abstract"),
            ("他轻轻笑了一下。", "sentence_punctuation"),
            ("温柔，慵懒，宠溺，低沉", "too_many_clauses"),
            ("轻轻贴着耳畔柔柔地哄着说话", "too_long"),
            ("very low steady voice whispering slowly while hiding a smile", "too_long_en"),
        ]
        for tag, expected_reason in cases:
            with self.subTest(tag=tag):
                needs_adapt, reason = director.classify_tag(tag)
                self.assertTrue(needs_adapt)
                self.assertEqual(reason, expected_reason)

    def test_deterministic_fallback_never_returns_risky_long_tag(self):
        fb1 = director.deterministic_fallback_tag(LONG_LITERARY_TAG)
        self.assertEqual(fb1, "[低沉而温柔]")
        self.assertNotIn("掩饰", fb1)
        self.assertNotIn("拖长尾音", fb1)

        fb2 = director.deterministic_fallback_tag("低沉轻声，慢速，尾音轻拖")
        self.assertEqual(fb2, "[低沉轻声]")

        fb3 = director.deterministic_fallback_tag("装作若无其事地把话题岔开，心里其实有点紧张")
        self.assertEqual(fb3, "")

        fb4 = director.deterministic_fallback_tag("whispering very slowly and softly with hidden warmth")
        self.assertEqual(fb4, "")

    def test_validate_adapted_tag_handles_zh_muah_empty_and_rejects_bad(self):
        self.assertEqual(director.validate_adapted_tag("低沉温柔，慵懒宠溺"), (True, "[低沉温柔，慵懒宠溺]"))
        self.assertEqual(director.validate_adapted_tag("[吮吻]"), (True, "[吮吻]"))
        self.assertEqual(director.validate_adapted_tag("Muah"), (True, "Muah"))
        self.assertEqual(director.validate_adapted_tag(""), (True, ""))
        self.assertEqual(director.validate_adapted_tag("[]"), (True, ""))
        self.assertFalse(director.validate_adapted_tag("低沉轻声，慢速")[0])
        self.assertFalse(director.validate_adapted_tag("嵌套[括号]")[0])
        self.assertFalse(director.validate_adapted_tag("这是一段很长很长完全超出长度限制的旁白描述")[0])
        self.assertFalse(director.validate_adapted_tag("带句号。")[0])

    def test_resolve_director_llm_prefers_http_over_codex_cli(self):
        cfg_openai = director.resolve_director_llm_config({
            "sentinel_route": "codex_luna",
            "sentinel_base_url": "https://example.test",
            "sentinel_api_key": "sk-test",
            "sentinel_model": "Qwen/Qwen3.6-35B-A3B",
        })
        self.assertEqual(cfg_openai["provider"], "openai_compatible")
        self.assertEqual(cfg_openai["model"], "Qwen/Qwen3.6-35B-A3B")

        cfg_gemini = director.resolve_director_llm_config({
            "sentinel_route": "codex_luna",
            "gemini_free_key": "gem-test",
        })
        self.assertEqual(cfg_gemini["provider"], "gemini")
        self.assertEqual(cfg_gemini["timeout"], 8.0)

        cfg_codex = director.resolve_director_llm_config({
            "sentinel_route": "codex_luna_6",
        })
        self.assertEqual(cfg_codex["provider"], "codex")
        self.assertEqual(cfg_codex["model"], "gpt-6-luna")
        self.assertEqual(cfg_codex["timeout"], 20.0)

        self.assertIsNone(director.resolve_director_llm_config({}))

    def test_resolve_director_llm_supports_vertex_priority_and_explicit_routes(self):
        cfg_auto_vertex = director.resolve_director_llm_config({
            "vertex_key": "vk-test",
            "gemini_free_key": "gem-test",
            "sentinel_route": "codex_luna_6",
        })
        self.assertEqual(cfg_auto_vertex["provider"], "vertex")
        self.assertEqual(cfg_auto_vertex["model"], "gemini-3.1-flash-lite")
        self.assertEqual(cfg_auto_vertex["api_key"], "vk-test")

        cfg_explicit_gemini = director.resolve_director_llm_config({
            "elevenlabs_director_route": "gemini",
            "vertex_key": "vk-test",
            "gemini_free_key": "gem-test",
        })
        self.assertEqual(cfg_explicit_gemini["provider"], "gemini")

        cfg_explicit_sentinel = director.resolve_director_llm_config({
            "elevenlabs_director_route": "sentinel",
            "vertex_key": "vk-test",
            "gemini_free_key": "gem-test",
            "sentinel_route": "codex_luna_6",
        })
        self.assertEqual(cfg_explicit_sentinel["provider"], "codex")
        self.assertEqual(cfg_explicit_sentinel["model"], "gpt-6-luna")
        self.assertEqual(cfg_explicit_sentinel["timeout"], 20.0)

        self.assertIsNone(director.resolve_director_llm_config({
            "elevenlabs_director_route": "vertex",
            "gemini_free_key": "gem-test",
        }))


class DirectorAsyncAdaptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        director.clear_cache()

    async def test_batch_adapt_preserves_dialogue_verbatim_and_uses_cache(self):
        script = (
            f"[{LONG_LITERARY_TAG}] 知，再陪我睡一会儿。"
            "[轻笑] [轻哼了一声，带着点被吊胃口的促狭笑意] 别躲呀，"
            f"[{LONG_LITERARY_TAG}] 乖。"
        )
        llm_reply = json.dumps({
            "items": [
                {"id": 0, "tag": "低沉温柔，慵懒宠溺"},
                {"id": 1, "tag": "轻哼，带笑意"},
            ]
        }, ensure_ascii=False)

        with patch.object(director, "resolve_director_llm_config", return_value={"provider": "gemini", "api_key": "k", "model": "m"}), \
             patch.object(director, "_call_director_llm", new_callable=AsyncMock, return_value=llm_reply) as call_llm:
            result = await director.adapt_elevenlabs_script(script, mode="smart")

        call_llm.assert_awaited_once()
        sent_items = call_llm.await_args.args[1]
        # 短标签 [轻笑] 直通，重复的复杂标签只发一次，且绝不传台词正文
        self.assertEqual(len(sent_items), 2)
        sent_json = json.dumps(sent_items, ensure_ascii=False)
        self.assertNotIn("再陪我睡一会儿", sent_json)
        self.assertNotIn("别躲呀", sent_json)

        expected = (
            "[低沉温柔，慵懒宠溺] 知，再陪我睡一会儿。"
            "[轻笑] [轻哼，带笑意] 别躲呀，"
            "[低沉温柔，慵懒宠溺] 乖。"
        )
        self.assertEqual(result.adapted_text, expected)
        self.assertTrue(result.used_llm)
        self.assertFalse(result.fallback_used)

        # 二次调用命中内存缓存，不再请求模型
        with patch.object(director, "resolve_director_llm_config", return_value={"provider": "gemini", "api_key": "k", "model": "m"}), \
             patch.object(director, "_call_director_llm", new_callable=AsyncMock, return_value=llm_reply) as call_llm_again:
            result2 = await director.adapt_elevenlabs_script(script, mode="smart")
        call_llm_again.assert_not_awaited()
        self.assertEqual(result2.adapted_text, expected)
        self.assertEqual(result2.cache_hits, 3)

    async def test_muah_bare_kiss_vocalization_keeps_dialogue_intact(self):
        script = "[俯身轻轻亲了她一下，带着笑意] 早安。"
        llm_reply = json.dumps({"items": [{"id": 0, "tag": "Muah"}]}, ensure_ascii=False)
        with patch.object(director, "resolve_director_llm_config", return_value={"provider": "gemini", "api_key": "k", "model": "m"}), \
             patch.object(director, "_call_director_llm", new_callable=AsyncMock, return_value=llm_reply):
            result = await director.adapt_elevenlabs_script(script, mode="smart")
        self.assertEqual(result.adapted_text, "Muah 早安。")

    async def test_timeout_or_invalid_llm_falls_back_deterministically_without_caching(self):
        script = f"[{LONG_LITERARY_TAG}] 知，再陪我睡一会儿。"
        with patch.object(director, "resolve_director_llm_config", return_value={"provider": "gemini", "api_key": "k", "model": "m"}), \
             patch.object(director, "_call_director_llm", new_callable=AsyncMock, side_effect=TimeoutError("timeout")):
            result = await director.adapt_elevenlabs_script(script, mode="smart")

        self.assertTrue(result.fallback_used)
        self.assertEqual(result.adapted_text, "[低沉而温柔] 知，再陪我睡一会儿。")
        self.assertNotIn("掩饰内心的笑意", result.adapted_text)

        # 降级结果不进缓存，恢复后可重新走副导演
        llm_reply = json.dumps({"items": [{"id": 0, "tag": "低沉温柔，慵懒宠溺"}]}, ensure_ascii=False)
        with patch.object(director, "resolve_director_llm_config", return_value={"provider": "gemini", "api_key": "k", "model": "m"}), \
             patch.object(director, "_call_director_llm", new_callable=AsyncMock, return_value=llm_reply) as call_llm:
            recovered = await director.adapt_elevenlabs_script(script, mode="smart")
        call_llm.assert_awaited_once()
        self.assertEqual(recovered.adapted_text, "[低沉温柔，慵懒宠溺] 知，再陪我睡一会儿。")

    async def test_original_and_clean_modes_skip_llm(self):
        script = f"[{LONG_LITERARY_TAG}] 知，再陪我睡一会儿。"
        with patch.object(director, "_call_director_llm", new_callable=AsyncMock) as call_llm:
            orig = await director.adapt_elevenlabs_script(script, mode="original")
            clean = await director.adapt_elevenlabs_script(script, mode="clean")
        call_llm.assert_not_awaited()
        self.assertEqual(orig.adapted_text, script)
        self.assertFalse(orig.changed)
        self.assertEqual(clean.adapted_text, "知，再陪我睡一会儿。")
        self.assertTrue(clean.changed)

    async def test_codex_fallback_never_occupies_main_chat_slot(self):
        import ai_providers
        with patch.object(ai_providers, "call_codex_sentinel", new_callable=AsyncMock,
                          return_value='{"items":[{"id":0,"tag":"轻哼，带笑意"}]}') as codex_call:
            raw = await director._call_director_llm(
                {"provider": "codex", "model": "gpt-5.6-luna", "timeout": 8.0},
                [(0, "轻哼了一声，带着点被吊胃口的促狭笑意")],
            )
        self.assertIn("轻哼，带笑意", raw)
        self.assertFalse(codex_call.await_args.kwargs["use_chat_slot"])

    async def test_gemini_uses_header_auth_and_logs_model_and_prompt(self):
        import system_logs

        captured_post = {}
        captured_entries = []

        class _FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "modelVersion": "gemini-3.1-flash-lite",
                    "responseId": "resp-123",
                    "candidates": [
                        {"content": {"parts": [{"text": '{"items":[{"id":0,"tag":"低沉温柔，慵懒宠溺"}]}'}]}}
                    ],
                }

        class _FakeClient:
            async def post(self, url, *, json=None, headers=None):
                captured_post["url"] = url
                captured_post["json"] = json
                captured_post["headers"] = headers
                return _FakeResp()

        @asynccontextmanager
        async def _fake_acquire(*args, **kwargs):
            captured_post["timeout"] = kwargs.get("timeout")
            yield _FakeClient()

        async def _fake_publish(entry):
            captured_entries.append(entry)

        cfg = {
            "provider": "gemini",
            "api_key": "secret-gemini-key",
            "model": "gemini-3.1-flash-lite",
            "timeout": director.HTTP_TIMEOUT_SECONDS,
        }
        items = [(0, LONG_LITERARY_TAG)]
        with patch.object(director, "acquire_http_client", _fake_acquire), \
             patch.object(system_logs, "_publish", side_effect=_fake_publish):
            raw = await director._call_director_llm(
                cfg,
                items,
                messages=director._build_director_messages(items),
            )

        self.assertIn("低沉温柔，慵懒宠溺", raw)
        self.assertEqual(captured_post["timeout"], 8.0)
        self.assertEqual(
            captured_post["url"],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
        )
        self.assertNotIn("secret-gemini-key", captured_post["url"])
        self.assertEqual(captured_post["headers"]["x-goog-api-key"], "secret-gemini-key")

        self.assertGreaterEqual(len(captured_entries), 1)
        entry = captured_entries[-1]
        self.assertEqual(entry["status"], "success")
        self.assertEqual(entry["model"], "gemini-3.1-flash-lite")
        self.assertEqual(entry["prompt_count"], 2)
        self.assertIn("刚睡醒的慵懒", entry["prompt_messages"][1]["content"])
        self.assertNotIn("secret-gemini-key", entry["runtime_info"]["endpoint"])
        sanitized = dict(entry)
        system_logs.sanitize_entry_for_storage(sanitized)
        self.assertFalse(sanitized.get("redacted"))

    async def test_vertex_uses_vertex_endpoint_header_auth_and_logs_runtime(self):
        import system_logs

        captured_post = {}
        captured_entries = []

        class _FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "modelVersion": "gemini-3.1-flash-lite",
                    "responseId": "resp-vertex-456",
                    "candidates": [
                        {"content": {"parts": [{"text": '{"items":[{"id":0,"tag":"低沉温柔，慵懒宠溺"}]}'}]}}
                    ],
                }

        class _FakeClient:
            async def post(self, url, *, json=None, headers=None):
                captured_post["url"] = url
                captured_post["json"] = json
                captured_post["headers"] = headers
                return _FakeResp()

        @asynccontextmanager
        async def _fake_acquire(*args, **kwargs):
            captured_post["timeout"] = kwargs.get("timeout")
            yield _FakeClient()

        async def _fake_publish(entry):
            captured_entries.append(entry)

        cfg = {
            "provider": "vertex",
            "api_key": "secret-vertex-key",
            "model": "gemini-3.1-flash-lite",
            "timeout": director.HTTP_TIMEOUT_SECONDS,
        }
        items = [(0, LONG_LITERARY_TAG)]
        with patch.object(director, "acquire_http_client", _fake_acquire), \
             patch.object(system_logs, "_publish", side_effect=_fake_publish):
            raw = await director._call_director_llm(
                cfg,
                items,
                messages=director._build_director_messages(items),
            )

        self.assertIn("低沉温柔，慵懒宠溺", raw)
        self.assertEqual(captured_post["timeout"], 8.0)
        self.assertEqual(
            captured_post["url"],
            "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-3.1-flash-lite:generateContent",
        )
        self.assertNotIn("secret-vertex-key", captured_post["url"])
        self.assertEqual(captured_post["headers"]["x-goog-api-key"], "secret-vertex-key")

        self.assertGreaterEqual(len(captured_entries), 1)
        entry = captured_entries[-1]
        self.assertEqual(entry["status"], "success")
        self.assertEqual(entry["model"], "gemini-3.1-flash-lite")
        self.assertEqual(entry["runtime_info"]["provider"], "tts_director_vertex")
        self.assertEqual(entry["runtime_info"]["api_interface"], "vertex_generateContent")
        self.assertNotIn("secret-vertex-key", entry["runtime_info"]["endpoint"])
        sanitized = dict(entry)
        system_logs.sanitize_entry_for_storage(sanitized)
        self.assertFalse(sanitized.get("redacted"))


class DirectorIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        director.clear_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "messages.db"

        @asynccontextmanager
        async def connect():
            async with aiosqlite.connect(self.path) as db:
                yield db

        self.connect = connect
        async with connect() as db:
            from database import ensure_sync_events
            await ensure_sync_events(db)
            await db.execute(
                "CREATE TABLE messages (id TEXT PRIMARY KEY, content TEXT, attachments TEXT, conv_id TEXT, role TEXT, created_at REAL)"
            )
            await db.commit()
        self.db_patch = patch.object(voice, "get_db", connect)
        self.db_patch.start()
        self.keepsakes = Path(self.tmp.name) / "voice_keepsakes"
        self.keepsakes.mkdir()
        self.keepsakes_patch = patch.object(voice, "EXPRESSIVE_VOICE_DIR", self.keepsakes, create=True)
        self.keepsakes_patch.start()

    async def asyncTearDown(self):
        self.keepsakes_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()

    async def test_expressive_voice_preserves_original_script_and_sends_adapted(self):
        raw_script = f"[{LONG_LITERARY_TAG}] 知，再陪我睡一会儿。"
        event = {
            "type": "msg_created",
            "data": {
                "id": "fixture_dir",
                "role": "assistant",
                "content": f"晚安。【语音】{raw_script}【/语音】",
                "attachments": [],
            },
        }
        llm_reply = json.dumps({"items": [{"id": 0, "tag": "低沉温柔，慵懒宠溺"}]}, ensure_ascii=False)
        with patch.object(voice, "enabled", return_value=True), \
             patch.object(voice, "get_key", return_value="fixture"), \
             patch.dict(voice.SETTINGS, {"expressive_voice_provider": "elevenlabs",
                                         "elevenlabs_directive_mode": "smart"}), \
             patch.object(director, "SETTINGS", {"elevenlabs_directive_mode": "smart"}), \
             patch.object(director, "resolve_director_llm_config", return_value={"provider": "gemini", "api_key": "k", "model": "m"}), \
             patch.object(director, "_call_director_llm", new_callable=AsyncMock, return_value=llm_reply), \
             patch.object(voice.elevenlabs_tts, "voice_for", return_value="el-voice"), \
             patch.object(voice.elevenlabs_tts, "model_for", return_value="eleven_v4"), \
             patch.object(voice.elevenlabs_tts, "request_audio", new_callable=AsyncMock, return_value=b"mp3") as synth:
            await save_voice_reply(self.connect, event)
            await voice._produce(("messages", "aion"), event["data"], AsyncMock(), False)

        synth.assert_awaited_once_with("[低沉温柔，慵懒宠溺] 知，再陪我睡一会儿。", "el-voice", model="eleven_v4")
        clip = event["data"]["attachments"][0]
        self.assertEqual(clip["text"], "知，再陪我睡一会儿。")
        self.assertEqual(clip["synthesis_text"], raw_script)
        self.assertEqual(clip["adapted_synthesis_text"], "[低沉温柔，慵懒宠溺] 知，再陪我睡一会儿。")
        self.assertEqual(clip["director_mode"], "smart")

    async def test_settings_round_trip_for_directive_mode(self):
        configured = {}
        with patch.object(settings, "SETTINGS", configured), patch.object(settings, "save_settings"):
            res = await settings.update_settings(settings.SettingsUpdate(
                elevenlabs_directive_mode="clean",
                elevenlabs_director_route="vertex",
            ))
            self.assertEqual(res, {"ok": True})
            self.assertEqual(configured["elevenlabs_directive_mode"], "clean")
            self.assertEqual(configured["elevenlabs_director_route"], "vertex")
            with self.assertRaises(settings.HTTPException):
                await settings.update_settings(settings.SettingsUpdate(elevenlabs_directive_mode="invalid"))
            with self.assertRaises(settings.HTTPException):
                await settings.update_settings(settings.SettingsUpdate(elevenlabs_director_route="invalid"))

    async def test_future_letter_voice_note_uses_director_without_mutating_script(self):
        from future_letters.aionshome_adapter import AionsHomeFutureLettersHost

        host = AionsHomeFutureLettersHost()
        out_path = Path(self.tmp.name) / "letter_voice_note.mp3"
        raw_note = f"[{LONG_LITERARY_TAG}] 写给明天的早安。"
        llm_reply = json.dumps({"items": [{"id": 0, "tag": "低沉温柔，慵懒宠溺"}]}, ensure_ascii=False)

        with patch("chatroom.load_chatroom_config", return_value={"connor_name": "Lumi"}), \
             patch.object(voice, "provider", return_value="elevenlabs"), \
             patch("config.get_key", return_value="fixture"), \
             patch("elevenlabs_tts.voice_for", return_value="el-voice"), \
             patch("elevenlabs_tts.model_for", return_value="eleven_v4"), \
             patch("elevenlabs_tts.request_audio", new_callable=AsyncMock, return_value=b"ID3-MP3") as synth, \
             patch.object(director, "SETTINGS", {"elevenlabs_directive_mode": "smart"}), \
             patch.object(director, "resolve_director_llm_config", return_value={"provider": "gemini", "api_key": "k", "model": "m"}), \
             patch.object(director, "_call_director_llm", new_callable=AsyncMock, return_value=llm_reply):
            meta = await host.synthesize_letter_audio(
                actor_id="aion",
                kind="voice_note",
                text=raw_note,
                output_path=out_path,
            )

        synth.assert_awaited_once_with("[低沉温柔，慵懒宠溺] 写给明天的早安。", "el-voice", model="eleven_v4")
        self.assertEqual(meta["director_mode"], "smart")
        self.assertEqual(meta["adapted_text"], "[低沉温柔，慵懒宠溺] 写给明天的早安。")
        self.assertEqual(out_path.read_bytes(), b"ID3-MP3")


if __name__ == "__main__":
    unittest.main()
