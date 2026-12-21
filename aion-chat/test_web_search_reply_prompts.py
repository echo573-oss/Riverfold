import time
import unittest
import scene_migration
from pathlib import Path
from unittest.mock import AsyncMock, patch

from database import get_db, init_db
from routes import chat as chat_routes
from routes import chatroom as chatroom_routes


def _extract_segment(source, start_marker, end_marker):
    start = source.find(start_marker)
    if start == -1:
        raise AssertionError(f"start marker not found: {start_marker!r}")

    end = source.find(end_marker, start + len(start_marker))
    if end == -1:
        raise AssertionError(f"end marker not found after {start_marker!r}: {end_marker!r}")

    return source[start:end]


class WebSearchReplyPromptTests(unittest.TestCase):
    def test_extract_segment_reports_missing_markers(self):
        with self.assertRaisesRegex(AssertionError, "start marker not found"):
            _extract_segment("content", "start", "end")
        with self.assertRaisesRegex(AssertionError, "end marker not found"):
            _extract_segment("start content", "start", "end")

    def test_all_post_search_prompts_require_concise_synthesis(self):
        root = Path(__file__).parent
        required_phrases = (
            "请先自行归纳总结搜索结果",
            "只提供与当前问题或分享主题直接相关的关键信息",
            "请像平时聊天一样自然表达",
            "不要写成搜索报告，不要逐条复述搜索结果，也不要长篇大论",
        )

        prompt_markers = {
            "routes/chat.py": ("web_prompt = (", "messages ="),
            "routes/chatroom.py": ("web_prompt = (", "messages ="),
            "autonomy.py": ("[上网冲浪搜索完成]", "reply = clean_web_command_text"),
        }

        for relative_path, markers in prompt_markers.items():
            source = (root / relative_path).read_text(encoding="utf-8")
            with self.subTest(path=relative_path):
                prompt_segment = _extract_segment(source, *markers)
                for phrase in required_phrases:
                    self.assertIn(phrase, prompt_segment)


class ChatroomWebSearchPersonaTests(unittest.IsolatedAsyncioTestCase):
    async def test_connor_search_followup_receives_connor_persona_for_named_codex_model(self):
        captured_messages = []

        async def fake_connor_stream(messages, model_key, _meta=None):
            captured_messages.extend(messages)
            yield "简短回答"

        async def passthrough_reply_commands(text, **_kwargs):
            return text

        with (
            patch("chatroom._read_connor_persona", return_value="CONNOR_PERSONA_SENTINEL"),
            patch("config.load_worldbook", return_value={"user_name": "测试用户", "user_persona": ""}),
            patch.object(
                chatroom_routes,
                "run_web_commands",
                new=AsyncMock(return_value=["【联网搜索结果】\n测试资料"]),
            ),
            patch.object(
                chatroom_routes,
                "_load_room_and_messages",
                new=AsyncMock(return_value=({"id": "room-1", "type": "connor_1v1"}, [])),
            ),
            patch.object(chatroom_routes, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "connor_1v1"))),
            patch.object(chatroom_routes, "_stream_connor_model", new=fake_connor_stream),
            patch.object(chatroom_routes, "_save_msg", new=AsyncMock()),
            patch("schedule._process_background_reply_commands", new=passthrough_reply_commands),
        ):
            await chatroom_routes._chatroom_web_search(
                "room-1",
                "connor",
                "Codex-Sol",
                {"searches": ["测试查询"], "extracts": []},
            )

        persona_messages = [
            message
            for message in captured_messages
            if "CONNOR_PERSONA_SENTINEL" in str(message.get("content") or "")
        ]
        self.assertEqual(1, len(persona_messages))


class WebSearchFollowupExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_chatroom_web_search_executes_one_followup_and_prevents_loop(self):
        run_calls = []
        saved_msgs = []
        sys_msgs = []
        stream_prompts = []

        async def fake_run_web(searches, extracts):
            run_calls.append((list(searches), list(extracts)))
            return [f"【网页读取结果】\nURL：{extracts[0]}\n内容：page-{len(run_calls)}"]

        async def fake_connor_stream(messages, model_key, _meta=None):
            stream_prompts.append(messages[-1]["content"])
            if len(stream_prompts) == 1:
                # 仅输出补抓指令（重复 URL + 新 URL），不应落库空消息，也不应二次抓重复 URL
                yield "[WEB_EXTRACT:https://example.com/1][WEB_EXTRACT:https://example.com/2]"
            else:
                # 已到追查上限轮次，即使模型再吐出指令也只剥离、不再递归执行
                yield "整理好了，两篇都看了。[WEB_EXTRACT:https://example.com/3]"

        async def fake_save_msg(room_id, sender, content, **_kwargs):
            saved_msgs.append((room_id, sender, content))

        async def fake_sys_msg(room_id, text, _q=None, after_msg_id=None):
            sys_msgs.append((room_id, text, after_msg_id))
            return {"id": "cm_sys_followup"}

        async def passthrough_reply_commands(text, **_kwargs):
            return text

        with (
            patch("chatroom._read_connor_persona", return_value="CONNOR_PERSONA"),
            patch("config.load_worldbook", return_value={"user_name": "知", "user_persona": ""}),
            patch.object(chatroom_routes, "run_web_commands", new=fake_run_web),
            patch.object(
                chatroom_routes,
                "_load_room_and_messages",
                new=AsyncMock(return_value=({"id": "room-1", "type": "connor_1v1"}, [])),
            ),
            patch.object(chatroom_routes, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "connor_1v1"))),
            patch.object(chatroom_routes, "_stream_connor_model", new=fake_connor_stream),
            patch.object(chatroom_routes, "_save_msg", new=fake_save_msg),
            patch.object(chatroom_routes, "_chatroom_sys_msg", new=fake_sys_msg),
            patch("schedule._process_background_reply_commands", new=passthrough_reply_commands),
        ):
            await chatroom_routes._chatroom_web_search(
                "room-1",
                "connor",
                "gemini-4-hydrogen",
                {"searches": [], "extracts": ["https://example.com/1"]},
            )

        self.assertEqual(
            run_calls,
            [
                ([], ["https://example.com/1"]),
                ([], ["https://example.com/2"]),
            ],
        )
        self.assertEqual(len(sys_msgs), 1)
        self.assertIn("https://example.com/2", sys_msgs[0][1])
        self.assertEqual(saved_msgs, [("room-1", "connor", "整理好了，两篇都看了。")])
        self.assertIn("本轮请直接根据以上结果回答", stream_prompts[1])

    async def test_private_web_search_executes_one_followup_and_skips_empty_intermediate_save(self):
        await init_db()
        conv_id = f"conv_web_test_{time.time_ns()}"
        now = time.time()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
                (conv_id, "web test", "gpt-5.6-sol", now, now),
            )
            await db.commit()

        run_calls = []
        sys_msgs = []
        stream_prompts = []

        async def fake_run_web(searches, extracts):
            run_calls.append((list(searches), list(extracts)))
            return [f"【网页读取结果】\nURL：{extracts[0]}\n内容：private-{len(run_calls)}"]

        async def fake_stream_ai(messages, model_key, usage_meta=None, **_kwargs):
            stream_prompts.append(messages[-1]["content"])
            if len(stream_prompts) == 1:
                yield "[WEB_EXTRACT:https://example.com/1][WEB_EXTRACT:https://example.com/2]"
            else:
                yield "主私聊也看全了。[WEB_EXTRACT:https://example.com/3]"

        async def fake_sys_msg(target_conv_id, searches, extracts, *, after_msg_id=None):
            sys_msgs.append((target_conv_id, list(searches), list(extracts), after_msg_id))

        async def passthrough_reply_commands(text, **_kwargs):
            return text

        with (
            patch.object(chat_routes, "run_web_commands", new=fake_run_web),
            patch.object(chat_routes, "stream_ai", new=fake_stream_ai),
            patch.object(chat_routes, "_web_search_sys_msg", new=fake_sys_msg),
            patch.object(chat_routes, "export_conversation", new=AsyncMock()),
            patch.object(chat_routes, "with_band_vibration_attachment", new=AsyncMock(return_value=[])),
            patch.object(chat_routes.manager, "any_tts_enabled", return_value=False),
            patch.object(chat_routes.manager, "broadcast", new=AsyncMock()),
            patch("schedule._process_background_reply_commands", new=passthrough_reply_commands),
        ):
            await chat_routes.perform_web_search_check(
                conv_id,
                "gpt-5.6-sol",
                [],
                ["https://example.com/1"],
            )

        self.assertEqual(
            run_calls,
            [
                ([], ["https://example.com/1"]),
                ([], ["https://example.com/2"]),
            ],
        )
        self.assertEqual(len(sys_msgs), 1)
        self.assertEqual(sys_msgs[0][2], ["https://example.com/2"])
        self.assertIsNone(sys_msgs[0][3])
        self.assertIn("本轮请直接根据以上结果回答", stream_prompts[1])

        async with get_db() as db:
            cur = await db.execute(
                "SELECT role, content FROM messages WHERE conv_id=? ORDER BY created_at ASC",
                (conv_id,),
            )
            rows = await cur.fetchall()
        self.assertEqual([(row[0], row[1]) for row in rows], [("assistant", "主私聊也看全了。")])


if __name__ == "__main__":
    unittest.main()
