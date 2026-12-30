import time
import unittest
import scene_migration
from unittest.mock import AsyncMock, patch

import capabilities
import expressive_voice
from ai_providers import _build_cli_prompt
from context_blocks import CTX_ABILITY, CTX_TRANSCRIPT
from database import get_db, init_db
from routes import chat as chat_routes
from routes import chatroom as chatroom_routes


class PromptOptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await init_db()

    def test_cli_file_storage_defaults_disabled(self):
        item = next(d for d in capabilities.CAPABILITY_DEFS if d.key == "cli_file_storage")
        self.assertFalse(item.default_enabled)

    def test_format_ability_block_only_cites_enabled_examples(self):
        block = capabilities.format_ability_block(
            [
                "[WEATHER:城市名] — 查询国内天气",
                "[内心戏] — [心里嘀咕：xxx]",
            ]
        )
        self.assertIn("[WEATHER:城市名]", block)
        self.assertNotIn("[CAM_CHECK]", block)
        self.assertNotIn("[查看动态:n]", block)
        self.assertIn("联网查询等动作", block)
        self.assertNotIn("点歌", block)
        self.assertNotIn("生图", block)
        self.assertIn("不要模仿或输出任何 <meta> 标签", block)

    def test_expressive_voice_prompt_allows_chinese_and_english(self):
        self.assertIn("中文优先，英文可选", expressive_voice.PROMPT_ELEVENLABS)
        self.assertIn("不重复正文已有内容", expressive_voice.PROMPT_ELEVENLABS)
        self.assertIn("[轻叹]", expressive_voice.PROMPT_ELEVENLABS)
        self.assertIn("在 [] 内使用简短的中文表演指导", expressive_voice.PROMPT_ELEVENLABS)
        self.assertIn("避免抽象心理描写", expressive_voice.PROMPT_ELEVENLABS)
        self.assertNotIn("优先用英语", expressive_voice.PROMPT_ELEVENLABS)
        self.assertNotIn("soft moan", expressive_voice.PROMPT_ELEVENLABS)

    def test_each_expressive_voice_line_gets_its_own_prompt(self):
        with patch.dict(expressive_voice.SETTINGS, {"expressive_voice_provider": "elevenlabs"}):
            self.assertEqual(expressive_voice.prompt(), expressive_voice.PROMPT_ELEVENLABS)
        with patch.dict(expressive_voice.SETTINGS, {"expressive_voice_provider": "minimax"}):
            self.assertEqual(expressive_voice.prompt(), expressive_voice.PROMPT_MINIMAX)
        # MiniMax 那条必须教圆括号语气词，否则模型写的指导会被丢掉
        self.assertIn("(sighs)", expressive_voice.PROMPT_MINIMAX)
        self.assertNotIn("[breathy]", expressive_voice.PROMPT_MINIMAX)

    async def test_capability_items_trimmed_and_neutralized(self):
        with (
            patch.object(capabilities, "is_capability_enabled", return_value=True),
            patch.object(capabilities, "_is_web_search_available", return_value=True),
            patch("chatroom.get_chatroom_names", return_value=("小主人", "汐", "墨")),
        ):
            items_aion = await capabilities.build_capability_prompt_items("小主人", who="aion")
            items_connor = await capabilities.build_capability_prompt_items("小主人", who="connor")

        joined_aion = "\n".join(items_aion)
        joined_connor = "\n".join(items_connor)
        self.assertIn("[WEB_SEARCH:最新金价|fresh]", joined_aion)
        self.assertIn("[WEB_EXTRACT:完整URL]", joined_aion)
        self.assertIn("一轮最多 3 条", joined_aion)
        self.assertNotIn("今天北京天气", joined_aion)
        self.assertIn("「汐的房间」", joined_aion)
        self.assertIn("「墨的房间」", joined_connor)
        self.assertNotIn("岚的房间", joined_aion)
        self.assertNotIn("Lumi", joined_connor)
        self.assertIn("根据上下文", joined_aion)
        self.assertIn("不要固定", joined_aion)
        self.assertNotIn("过敏药", joined_aion)
        self.assertNotIn("开思亭", joined_aion)

    async def test_private_weather_followup_injects_full_context_and_labeled_history(self):
        now = time.time()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
                ("conv_weather_test", "私聊", "test-model", now, now),
            )
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                ("msg_u1", "conv_weather_test", "user", "帮我看看东京天气", now - 2, "[]"),
            )
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                ("msg_a1", "conv_weather_test", "assistant", "[WEATHER:东京]", now - 1, "[]"),
            )
            await db.commit()

        captured = []

        async def fake_stream(messages, model_key, _meta=None, **_kwargs):
            captured.extend(messages)
            yield "东京那边还没查到。"

        with (
            patch.object(chat_routes, "query_amap_weather_for_cities", new=AsyncMock(return_value="未查到")),
            patch.object(chat_routes, "load_worldbook", return_value={"ai_name": "Aion", "user_name": "测试用户"}),
            patch.object(chat_routes, "load_codex_custom_instructions", return_value=""),
            patch.object(capabilities, "is_capability_enabled", return_value=True),
            patch.object(capabilities, "_is_web_search_available", return_value=True),
            patch.object(capabilities, "_is_weather_search_available", return_value=True),
            patch.object(chat_routes.manager, "any_tts_enabled", return_value=False),
            patch.object(chat_routes.manager, "broadcast", new=AsyncMock()),
            patch.object(chat_routes, "export_conversation", new=AsyncMock()),
            patch("schedule._process_background_reply_commands", new=AsyncMock(side_effect=lambda t, **_kw: t)),
            patch.object(chat_routes, "stream_ai", new=fake_stream),
        ):
            await chat_routes.perform_weather_check("conv_weather_test", "test-model", ["东京"])

        ability_msgs = [m for m in captured if m.get("_ctx") == CTX_ABILITY]
        transcript_msgs = [m for m in captured if m.get("_ctx") == CTX_TRANSCRIPT]
        history_msgs = [m for m in captured if m.get("_timeline_sender")]
        self.assertTrue(any("[系统能力]" in m["content"] and "[WEB_SEARCH:" in m["content"] for m in ability_msgs))
        self.assertFalse(any("[WEATHER:城市名]" in m["content"] for m in ability_msgs))
        self.assertEqual(len(transcript_msgs), 1)
        self.assertIn("[历史记录说明]", transcript_msgs[0]["content"])
        self.assertTrue(any(
            m.get("_timeline_sender") == "user"
            and "历史消息 - 测试用户：帮我看看东京天气" in m["content"]
            and "[私聊]" in m["content"]
            and not m.get("_ctx")
            for m in history_msgs
        ))
        self.assertTrue(any(
            m.get("_timeline_sender") == "aion"
            and "历史消息 - Aion：[WEATHER:东京]" in m["content"]
            and not m.get("_ctx")
            for m in history_msgs
        ))
        cli_prompt = _build_cli_prompt(captured)
        self.assertIn("[历史记录说明]", cli_prompt)
        self.assertIn("历史消息 - 测试用户：帮我看看东京天气", cli_prompt)
        self.assertIn("历史消息 - Aion：[WEATHER:东京]", cli_prompt)

    async def test_private_memory_search_uses_transcript_note_and_labeled_timeline(self):
        async with get_db() as db:
            await db.execute("INSERT OR IGNORE INTO conversations (id, title) VALUES (?, ?)", ("conv_mem_test", "测试记忆对话"))
            now = time.time()
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("m_mem_1", "conv_mem_test", "user", "上次我们去吃那家拉面叫啥来着", now - 20),
            )
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("m_mem_2", "conv_id_placeholder" if False else "conv_mem_test", "assistant", "[MEMORY_SEARCH:拉面店名]", now - 10),
            )
            await db.commit()

        captured = []

        async def fake_stream(messages, model_key, meta=None, temperature=None):
            captured.extend(messages)
            yield "叫做一风堂。"

        continue_calls = []

        async def fake_continue(_who, messages, generate_fn, _question, *, study_audience=None, destination=None):
            continue_calls.append(study_audience)
            return await generate_fn(messages)

        from active_memory_search import MemorySearchRequest
        with (
            patch("routes.chat.stream_ai", new=fake_stream),
            patch("routes.chat.continue_memory_search", new=fake_continue),
            patch.object(chat_routes.manager, "broadcast", new=AsyncMock()),
            patch.object(chat_routes, "export_conversation", new=AsyncMock()),
            patch("schedule._process_background_reply_commands", new=AsyncMock(side_effect=lambda t, **_kw: t)),
            patch("routes.chat._complete_private_memory_search_status", new=AsyncMock()),
            patch("routes.chat.build_context_segments", new=AsyncMock(return_value=[])) as seg_mock,
        ):
            await chat_routes.perform_private_memory_search(
                "conv_mem_test",
                "test-model",
                [MemorySearchRequest("拉面店名")],
                original_question="上次我们去吃那家拉面叫啥来着",
                whisper_mode=True,
                profile_query="额外画像查询词",
            )
        seg_kwargs = seg_mock.await_args.kwargs
        self.assertTrue(seg_kwargs["whisper_mode"])
        self.assertTrue(seg_kwargs["include_kitchen"])
        self.assertEqual("额外画像查询词", seg_kwargs["profile_query"])

        captured.clear()
        with (
            patch("routes.chat.stream_ai", new=fake_stream),
            patch("routes.chat.continue_memory_search", new=fake_continue),
            patch.object(chat_routes.manager, "broadcast", new=AsyncMock()),
            patch.object(chat_routes, "export_conversation", new=AsyncMock()),
            patch("schedule._process_background_reply_commands", new=AsyncMock(side_effect=lambda t, **_kw: t)),
            patch("routes.chat._complete_private_memory_search_status", new=AsyncMock()),
        ):
            await chat_routes.perform_private_memory_search(
                "conv_mem_test",
                "test-model",
                [MemorySearchRequest("拉面店名")],
                original_question="上次我们去吃那家拉面叫啥来着",
            )

        # 私聊记忆续搜只让 Aion 的学习资料可见；两次检索各续搜一次。
        self.assertEqual(continue_calls, [("aion",), ("aion",)])
        transcript_notes = [m for m in captured if m.get("_ctx") == CTX_TRANSCRIPT]
        history_msgs = [m for m in captured if m.get("_timeline_sender")]
        self.assertEqual(len(transcript_notes), 1)
        self.assertIn("[历史记录说明]", transcript_notes[0]["content"])
        self.assertTrue(any("历史消息 - " in m["content"] and "上次我们去吃那家拉面叫啥来着" in m["content"] for m in history_msgs))
        cli_prompt = _build_cli_prompt(captured)
        self.assertIn("[历史记录说明]", cli_prompt)
        self.assertRegex(cli_prompt, r"历史消息 - .*上次我们去吃那家拉面叫啥来着")

    async def test_chatroom_connor_activity_followup_keeps_persona_abilities_and_transcript_note(self):
        captured = []

        async def fake_connor_stream(messages, model_key, _meta=None):
            captured.extend(messages)
            yield "刚看你忙完。"

        sample_msgs = [
            {"id": "cm1", "sender": "user", "content": "我在写东西", "created_at": time.time() - 5},
        ]
        with (
            patch("activity.get_activity_summary_for_prompt", return_value="正在编辑文档"),
            patch("chatroom._read_connor_persona", return_value="CONNOR_TEST_PERSONA"),
            patch("config.load_worldbook", return_value={"ai_name": "Aion", "user_name": "测试用户"}),
            patch.object(capabilities, "is_capability_enabled", return_value=True),
            patch.object(capabilities, "_is_web_search_available", return_value=True),
            patch.object(chatroom_routes, "_load_room_and_messages", new=AsyncMock(return_value=({"id": "r1", "type": "connor_1v1"}, sample_msgs))),
            patch.object(chatroom_routes, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "connor_1v1"))),
            patch.object(chatroom_routes, "_stream_connor_model", new=fake_connor_stream),
            patch.object(chatroom_routes, "_save_msg", new=AsyncMock()),
            patch("schedule._process_background_reply_commands", new=AsyncMock(side_effect=lambda t, **_kw: t)),
        ):
            await chatroom_routes._chatroom_activity_check("r1", "connor", "test-model", 3)

        self.assertTrue(any("CONNOR_TEST_PERSONA" in str(m.get("content") or "") for m in captured))
        ability_msgs = [m for m in captured if m.get("_ctx") == CTX_ABILITY]
        self.assertTrue(any("[系统能力]" in m["content"] for m in ability_msgs))
        self.assertFalse(any("[查看动态:n]" in m["content"] for m in ability_msgs))
        self.assertTrue(any(m.get("_ctx") == CTX_TRANSCRIPT and "[历史记录说明]" in m["content"] for m in captured))


if __name__ == "__main__":
    unittest.main()
