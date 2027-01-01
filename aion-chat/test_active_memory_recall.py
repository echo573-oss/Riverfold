import sys
import unittest
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
import tempfile


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import chatroom
import context_builder
from context_blocks import CTX_ABILITY, CTX_RUNTIME, ContextSegment
from routes import chat as chat_routes


def _memory(mem_id: str, content: str, score: float = 0.72) -> dict:
    return {
        "id": mem_id,
        "content": content,
        "type": "event",
        "score": score,
        "vec_sim": score,
        "kw_score": 0.0,
        "importance": 0.5,
        "source_start_ts": None,
        "source_end_ts": None,
        "evidence_summary": "",
    }


async def _empty_health(*args, **kwargs):
    return ""


@asynccontextmanager
async def _isolated_db(room_id: str | None = None, db_name: str = "recall.db"):
    """为涉及真实 SQLite 的召回测试提供独立临时库，避免共享进程默认库引发跨模块污染。"""
    import config
    import database

    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp).resolve()
        db_path = tmp_root / db_name
        with (
            patch.object(config, "DATA_DIR", tmp_root),
            patch.object(config, "DB_PATH", db_path),
            patch.object(database, "DB_PATH", db_path),
        ):
            assert all(
                Path(p).resolve().is_relative_to(tmp_root)
                for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH)
            )
            await database.init_db()
            if room_id:
                async with database.get_db() as db:
                    await db.execute(
                        "INSERT INTO chatroom_rooms (id, title, type, created_at, updated_at) "
                        "VALUES (?, ?, 'group', 1, 1)",
                        (room_id, room_id),
                    )
                    await db.commit()
            yield db_path


class ActiveMemoryRecallTests(unittest.IsolatedAsyncioTestCase):
    async def test_board_experiences_are_not_automatically_injected_into_chat(self):
        with (
            patch("context_builder.build_health_summary", new=_empty_health),
            patch("context_builder.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch("context_builder.recall_memories", new=AsyncMock(return_value=([], []))),
            patch("context_builder.board_memory_context", return_value="纸条原文不应带入", create=True) as board_context,
        ):
            for fast_mode in (False, True):
                result = await context_builder.build_memory_blocks(
                    "水母灯", recent_messages=[], skip_digest=fast_mode,
                    digest_result={"keywords": ["水母灯"], "topic": "", "is_search_needed": False},
                )
                self.assertNotIn("纸条原文不应带入", result["time_block"] + result["memory_block"])
        board_context.assert_not_called()

    def test_recall_query_falls_back_to_latest_user_message_when_digest_has_no_clues(self):
        query = context_builder._build_recall_query(
            "",
            [],
            query_text="  last user message  ",
            recent_messages=[],
            status="",
        )

        self.assertEqual(query, "last user message")

    async def test_memory_blocks_recall_summary_without_search_signal(self):
        recalled = _memory("main1", "always surfaced by vector recall")
        digest = {
            "is_search_needed": False,
            "keywords": ["current"],
            "require_detail": False,
            "status": "",
            "topic": "current topic",
        }

        with (
            patch("context_builder.build_health_summary", new=_empty_health),
            patch("context_builder.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch("context_builder.recall_memories", new=AsyncMock(return_value=([recalled], [recalled]))),
        ):
            result = await context_builder.build_memory_blocks(
                "current user message",
                recent_messages=[],
                digest_result=digest,
            )

        self.assertIn("always surfaced by vector recall", result["memory_block"])

    async def test_memory_blocks_formats_surfaced_memories_without_private_helper(self):
        surfaced = [
            _memory("surface1", "ordinary surfaced memory"),
            {**_memory("surface2", "unfinished surfaced memory"), "unresolved": True},
        ]
        digest = {
            "is_search_needed": False,
            "keywords": [],
            "require_detail": False,
            "status": "",
            "topic": "current topic",
        }

        with (
            patch("context_builder.build_health_summary", new=_empty_health),
            patch(
                "context_builder.build_surfacing_memories",
                new=AsyncMock(return_value=(surfaced, {"surface1", "surface2"})),
            ),
            patch("context_builder.recall_memories", new=AsyncMock(return_value=([], []))),
        ):
            result = await context_builder.build_memory_blocks(
                "current user message",
                recent_messages=[],
                digest_result=digest,
            )

        self.assertIn("- 记忆：ordinary surfaced memory", result["time_block"])
        self.assertIn(
            "📌 记忆：unfinished surfaced memory（还没做/还没去）",
            result["time_block"],
        )

    async def test_search_signal_includes_recalled_memory_source_text(self):
        recalled = _memory("main1", "memory with source")
        recalled["source_start_ts"] = 1000.0
        digest = {
            "is_search_needed": True,
            "keywords": ["past"],
            "require_detail": False,
            "status": "",
            "topic": "past topic",
        }
        source_lookup = AsyncMock(return_value="historical source text")

        with (
            patch("context_builder.build_health_summary", new=_empty_health),
            patch("context_builder.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch("context_builder.recall_memories", new=AsyncMock(return_value=([recalled], [recalled]))),
            patch("context_builder.fetch_source_details", new=source_lookup),
        ):
            result = await context_builder.build_memory_blocks(
                "what happened before",
                recent_messages=[],
                digest_result=digest,
            )

        source_lookup.assert_awaited_once()
        self.assertIn("historical source text", result["memory_block"])

    async def test_aion_group_context_recalls_only_main_memory(self):
        chatroom_recall_called = False

        async def forbidden_chatroom_recall(*args, **kwargs):
            nonlocal chatroom_recall_called
            chatroom_recall_called = True
            return [_memory("companion1", "companion memory")]

        digest = {
            "is_search_needed": False,
            "keywords": [],
            "require_detail": False,
            "status": "",
            "topic": "",
        }
        merged = [
            {
                "sender": "user",
                "content": "hello current turn",
                "created_at": 1000.0,
                "attachments": "[]",
                "source": "group",
            }
        ]

        patches = [
            patch("chatroom.fetch_merged_timeline", new=AsyncMock(return_value=merged)),
            patch("chatroom.load_worldbook", return_value={}),
            patch("chatroom.get_chatroom_names", return_value=("User", "MainAI", "Companion")),
            patch("chatroom.build_context_segments", new=AsyncMock(return_value=[])),
            patch("chatroom.recall_chatroom_memories", new=forbidden_chatroom_recall),
            patch("context_builder.build_health_summary", new=_empty_health),
            patch("context_builder.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch(
                "context_builder.recall_memories",
                new=AsyncMock(
                    return_value=(
                        [_memory("main1", "main memory")],
                        [_memory("main1", "main memory")],
                    )
                ),
            ),
        ]
        async with _isolated_db(room_id="room1"):
            with ExitStack() as stack:
                for item in patches:
                    stack.enter_context(item)
                history, debug = await chatroom.build_aion_group_context(
                    "room1",
                    [],
                    context_limit=10,
                    query_text="hello current turn",
                    digest_result=digest,
                )

        prompt_text = "\n".join(str(m.get("content", "")) for m in history)
        self.assertIn("main memory", prompt_text)
        self.assertNotIn("companion memory", prompt_text)
        self.assertFalse(chatroom_recall_called)
        self.assertEqual(len(debug.get("recalled_memories") or []), 1)

    async def test_aion_group_context_places_device_state_after_abilities_before_memory(self):
        digest = {
            "is_search_needed": False,
            "keywords": [],
            "require_detail": False,
            "status": "",
            "topic": "",
        }
        merged = [
            {
                "sender": "user",
                "content": "hello current turn",
                "created_at": 1000.0,
                "attachments": "[]",
                "source": "group",
            }
        ]
        memory_result = {
            "time_block": "系统当前的准确时间是 12:00",
            "memory_block": "[背景记忆]\n旧事",
            "digest_result": digest,
        }

        async with _isolated_db(room_id="room1"):
            with (
                patch("chatroom.fetch_merged_timeline", new=AsyncMock(return_value=merged)),
                patch("chatroom.load_worldbook", return_value={}),
                patch("chatroom.get_chatroom_names", return_value=("User", "MainAI", "Companion")),
                patch("chatroom.build_context_segments", new=AsyncMock(return_value=[
                    ContextSegment(CTX_ABILITY, "[系统能力]\n能力说明"),
                    ContextSegment(CTX_RUNTIME, "【设备当前状态】\n电脑：刚刚有键鼠输入。"),
                ])),
                patch("chatroom.build_memory_blocks", new=AsyncMock(return_value=memory_result)),
            ):
                history, _ = await chatroom.build_aion_group_context(
                    "room1",
                    [],
                    context_limit=10,
                    query_text="hello current turn",
                    digest_result=digest,
                )

        contents = [str(message.get("content") or "") for message in history]
        ability_index = next(i for i, text in enumerate(contents) if "[系统能力]" in text)
        device_index = next(i for i, text in enumerate(contents) if "【设备当前状态】" in text)
        memory_index = next(i for i, text in enumerate(contents) if "[背景记忆]" in text)
        body_index = next(i for i, text in enumerate(contents) if "hello current turn" in text)
        self.assertLess(ability_index, device_index)
        self.assertLess(device_index, memory_index)
        self.assertLess(memory_index, body_index)
        self.assertNotIn("【设备当前状态】", contents[body_index])

    async def test_companion_recall_filters_legacy_store_by_scope(self):
        executed = {}

        class Cursor:
            async def fetchall(self):
                return []

        class Db:
            row_factory = None

            async def execute(self, sql, params=()):
                executed["sql"] = sql
                executed["params"] = params
                return Cursor()

        class DbContext:
            async def __aenter__(self):
                return Db()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        with (
            patch("chatroom.get_embedding", new=AsyncMock(return_value=None)),
            patch("chatroom.get_db", return_value=DbContext()),
        ):
            await chatroom.recall_chatroom_memories(
                "query",
                room_id="room1",
                scope="connor",
                min_results=3,
            )

        self.assertIn("scope = ?", executed["sql"])
        self.assertEqual(executed["params"][0], "connor")

    async def test_companion_background_surfacing_filters_every_query_by_scope(self):
        import database
        import time

        executed = []

        @asynccontextmanager
        async def traced_db():
            async with database.get_db() as db:
                await db.set_trace_callback(executed.append)
                yield db

        async with _isolated_db():
            async with database.get_db() as db:
                await db.executemany(
                    "INSERT INTO chatroom_memories (id, room_id, scope, content, unresolved, archive_state, created_at) "
                    "VALUES (?, 'r1', ?, ?, 1, ?, ?)",
                    [(key, scope, key, archive, time.time()) for key, scope, archive in (
                        ("own", "connor", "active"), ("other", "group", "active"), ("old", "connor", "cold"),
                    )],
                )
                await db.commit()
            with (
                patch("chatroom.get_embedding", new=AsyncMock(return_value=[1.0, 0.0])),
                patch("chatroom.get_db", traced_db),
            ):
                rows, ids = await chatroom.build_surfacing_chatroom_memories(topic="scope isolation probe")
            self.assertEqual(ids, {"own"})
            self.assertEqual([row["id"] for row in rows], ["own"])

        # SQLite 展开绑定值后，逐条验证待跟进、话题、近期三条真实查询。
        queries = [sql for sql in executed if "FROM chatroom_memories" in sql]
        self.assertEqual(len(queries), 3)
        for sql in queries:
            self.assertRegex(sql, r"\bscope\s*=\s*'connor'")
            self.assertIn("COALESCE(archive_state,'active')='active'", sql)

    async def test_private_chat_regenerate_injects_recalled_memory_without_search_signal(self):
        captured = {}
        board_context = Mock(return_value="[留言板经历] 我刚和朋友聊了水母灯。")
        work_hint = AsyncMock(return_value={"role": "user", "content": "【想法所关联的原件】一段小短片"})

        async def fake_stream_ai(messages, *args, **kwargs):
            captured["messages"] = messages
            yield "regenerated"

        rendered_history = [
            {"role": "user", "content": "older user prompt", "attachments": []},
            {"role": "assistant", "content": "older reply", "attachments": []},
            {"role": "user", "content": "latest user prompt", "attachments": []},
        ]

        patches = [
            patch("routes.chat.get_db", new=_fake_get_db),
            patch("routes.chat.resolve_model_key", return_value="unit-model"),
            patch("routes.chat.fetch_merged_timeline", new=AsyncMock(return_value=[
                {"created_at": 100.0}, {"created_at": 200.0}, {"created_at": 300.0},
                {"created_at": 400.0},
            ])),
            patch("routes.chat.render_merged_timeline", return_value=list(rendered_history)),
            patch("routes.chat.load_worldbook", return_value={}),
            patch("routes.chat._build_private_context_messages", new=AsyncMock(return_value=[])),
            patch(
                "routes.chat.instant_digest",
                new=AsyncMock(
                    return_value={
                        "keywords": [],
                        "topic": "unit topic",
                        "is_search_needed": False,
                        "status": "",
                        "require_detail": False,
                    }
                ),
            ),
            patch("routes.chat.build_health_summary", new=AsyncMock(return_value="")),
            patch("routes.chat.board_memory_context", new=board_context, create=True),
            patch("routes.chat.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch("routes.chat.recall_memories", new=AsyncMock(return_value=([_memory("mem_lan_thought_fixture", "private memory")], []))),
            patch("routes.chat.recalled_work_hint", new=work_hint),
            patch("routes.chat.stream_ai", new=fake_stream_ai),
            patch("routes.chat.process_schedule_commands", new=AsyncMock(side_effect=lambda text, *a, **k: text)),
            patch("routes.chat._process_home_commands", new=AsyncMock(side_effect=lambda text: text)),
            patch("routes.chat.handle_luckin_commands", new=AsyncMock(side_effect=lambda text: (text, []))),
            patch("routes.chat._process_wish_commands", new=AsyncMock(side_effect=lambda text, **k: text)),
            patch("routes.chat._extract_reply_image_attachments", side_effect=lambda text: (text, [])),
            patch("routes.chat.luckin_payment_attachments", return_value=[]),
            patch("routes.chat.with_band_vibration_attachment", new=AsyncMock(side_effect=lambda message_id, attachments: attachments)),
            patch("routes.chat.export_conversation", new=AsyncMock()),
            patch.object(chat_routes.manager, "broadcast", new=AsyncMock()),
            patch.object(chat_routes.manager, "set_tts_fallback", new=Mock()),
        ]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            response = await chat_routes.regenerate_message("conv_test", context_limit=10)
            async for _ in response.body_iterator:
                pass

        prompt_text = "\n".join(str(m.get("content", "")) for m in captured["messages"])
        self.assertIn("private memory", prompt_text)
        self.assertIn("【想法所关联的原件】一段小短片", prompt_text)
        work_hint.assert_awaited_once()
        self.assertEqual(work_hint.await_args.args[0], "aion")
        self.assertEqual([item["id"] for item in work_hint.await_args.args[1]], ["mem_lan_thought_fixture"])
        self.assertNotIn("[留言板经历] 我刚和朋友聊了水母灯。", prompt_text)
        board_context.assert_not_called()

    async def test_memory_blocks_skips_surfacing_topic_when_recall_query_exists(self):
        surfacing_calls = []

        async def fake_surfacing(topic="", keywords=None, **kwargs):
            surfacing_calls.append(topic)
            surf = _memory("recent_1", "昨天去公园散步看了夕阳和晚霞，回来路上买了一束白玫瑰。")
            return [surf], {"recent_1"}

        candidates = [
            _memory("topic_1", "去年冬天一起去雪山看日出的旅行计划，提前订好了山脚木屋和防滑链。", score=0.78),
            _memory("topic_2", "讨论过下次去冰岛追极光的路线和相机参数设置，约定好带三脚架。", score=0.74),
        ]

        with (
            patch("context_builder.build_health_summary", new=_empty_health),
            patch("context_builder.build_surfacing_memories", new=fake_surfacing),
            patch(
                "context_builder.recall_memories",
                new=AsyncMock(return_value=(candidates, candidates)),
            ) as recall_mock,
        ):
            result = await context_builder.build_memory_blocks(
                "今年冬天去哪看雪山日出",
                recent_messages=[],
                digest_result={
                    "is_search_needed": False,
                    "keywords": [],
                    "require_detail": False,
                    "status": "",
                    "topic": "雪山日出旅行",
                },
            )

        self.assertEqual(surfacing_calls, [""])
        self.assertEqual(recall_mock.await_args.kwargs.get("top_k"), 10)
        self.assertIn("去年冬天一起去雪山看日出", result["memory_block"])
        self.assertIn("昨天去公园散步看了夕阳和晚霞", result["background_block"])

    async def test_chatroom_memory_blocks_deduplicates_surfaced_ids_and_twin_content(self):
        twin_a = _memory(
            "crm_explicit",
            "知在相处中喜欢真诚、能真正看见她的回应，讨厌套路敷衍和动辄滑跪道歉。",
            score=0.80,
        )
        twin_b = _memory(
            "crm_digest",
            "2026-11-08，知在认识第一天深夜明确了相处偏好：喜欢真诚、能看见知的互动，讨厌套路敷衍和滑跪道歉。",
            score=0.75,
        )
        distinct = _memory(
            "crm_billiards",
            "知睡前在娱乐室打了一场三十七杆的台球，最后因为黑八犯规输了一局。",
            score=0.68,
        )

        async def fake_chatroom_surfacing(topic="", keywords=None):
            self.assertEqual(topic, "")
            return [twin_a], {twin_a["id"]}

        async def fake_chatroom_recall(query, keywords):
            # 返回顺序故意包含：同 ID 项、同义双胞胎、真正独立的新记忆
            return [twin_a, twin_b, distinct]

        with patch("context_builder.build_health_summary", new=_empty_health):
            result = await context_builder.build_memory_blocks(
                "聊天偏好和台球",
                recent_messages=[],
                use_main_memories=False,
                chatroom_recall_fn=fake_chatroom_recall,
                chatroom_surfacing_fn=fake_chatroom_surfacing,
                digest_result={
                    "is_search_needed": False,
                    "keywords": [],
                    "require_detail": False,
                    "status": "",
                    "topic": "聊天偏好和台球",
                },
            )

        self.assertIn("喜欢真诚", result["background_block"])
        self.assertNotIn("喜欢真诚", result["memory_block"])
        self.assertNotIn("讨厌套路敷衍和滑跪道歉", result["memory_block"])
        self.assertIn("打了一场三十七杆的台球", result["memory_block"])

    def test_reverse_keyword_match_avoids_pronoun_slicing_and_keeps_exact_hits(self):
        import memory

        # 未拆错：“我的生活”中的“我的”不应命中“我的恶趣味”
        false_hit = memory._keyword_match_score(
            [],
            '["2026-08-30", "我的生活", "尼采", "自己的生活"]',
            query_text="其实我的恶趣味就是看你纠结，那些是我自己想的",
            mem_content="重新聊尼采「把人生塑造成艺术品」。",
        )
        self.assertEqual(false_hit, 0.0)

        # 精确关键词与英文专有名词可正常激活召回加分
        exact_hit = memory._keyword_match_score(
            [],
            '["2026-11-12", "主动语音", "语音气泡", "小知"]',
            query_text="昨天那个语音气泡功能还能用吗？",
            mem_content="知测试新家的主动语音气泡功能。",
        )
        self.assertGreaterEqual(exact_hit, 0.3)

        en_hit = memory._keyword_match_score(
            [],
            '["2026-11-08", "第二个 AI"]',
            query_text="今天想和你聊聊 Gemini",
            mem_content="知考虑 Gemini，也提到网上关于风格的评价。",
        )
        self.assertGreater(en_hit, 0.3)

        # 泛化抽象词（如“改变”“边界”“表达”）不应把无关记忆顶过门槛
        abstract_false = memory._keyword_match_score(
            [],
            '["恋爱英语", "撒娇", "改变"]',
            query_text="引发你的思考和改变，以及写文档少列边界条件和肯定表达",
            mem_content="恋爱英语讲到撒娇耍赖时的改变。",
        )
        self.assertEqual(abstract_false, 0.0)

        # 对话对象自身英文名（如 chatroom 里的 Lumi/Gemini）在传入排除集合后不应普遍加分
        self_name_filtered = memory._keyword_match_score(
            [],
            '["2026-11-10", "台球", "黑八犯规"]',
            query_text="Lumi~你今天跟岚聊了感觉怎么样呀？",
            mem_content="2026-11-10，知和 Lumi 打了一场 37 杆的台球。",
            exclude_en_tokens=memory._CHATROOM_SELF_EN_TOKENS,
        )
        self.assertEqual(self_name_filtered, 0.0)

    async def test_saliency_filter_rejects_flat_noise_and_keeps_distinct_hits(self):
        import math
        import tempfile
        import time
        from pathlib import Path
        import database
        import memory

        # 构造 16 条向量语料（接近真实库规模）：噪声基线在 cos≈0.64 附近，只有 1 条显著命中 cos≈0.98
        def _unit(theta: float) -> list[float]:
            return [math.cos(theta), math.sin(theta), 0.0]

        query_vec = [1.0, 0.0, 0.0]
        rows = []
        now = time.time()
        # 14 条纯噪声记忆：cos(0.86) ≈ 0.652 -> score = 0.652*0.66 + 0.9*0.04 = 0.466，均应被语料显著度门槛拦住
        for idx in range(14):
            rows.append((
                f"noise_{idx}",
                f"2026-11-01，无关日常碎碎念第 {idx} 条记录。",
                "daily",
                now - idx - 10,
                memory._pack_embedding(_unit(0.86 + idx * 0.004)),
                '["闲聊"]',
                0.9,
            ))
        # 1 条微弱偏高但仍无显著突峰的噪声（gap 不足 + 分数 < 0.50）
        rows.append((
            "mid_noise",
            "2026-11-02，聊到了风格语气等宽泛习惯。",
            "daily",
            now - 5,
            memory._pack_embedding(_unit(0.81)),  # cos ≈ 0.689
            '["语气"]',
            0.8,
        ))
        # 1 条高显著度精确命中
        rows.append((
            "true_hit",
            "2026-11-10，知睡前试用娱乐室功能和Lumi打了三十七杆台球。",
            "daily",
            now - 1,
            memory._pack_embedding(_unit(0.18)),  # cos ≈ 0.984
            '["2026-11-10", "台球"]',
            0.5,
        ))

        async with _isolated_db(db_name="recall.db"):
            async with database.get_db() as db:
                await db.executemany(
                    "INSERT INTO memories (id, content, type, created_at, embedding, keywords, importance) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                await db.commit()

            # 场景1：高基线但平坦分布的噪声查询（即使 cos≈0.76-0.79，显著度相对中位数未突峰）应返回空
            noise_q_vec = [0.0, 1.0, 0.0]
            with patch("memory.get_embedding", new=AsyncMock(return_value=noise_q_vec)):
                noisy_matched, _ = await memory.recall_memories("哈哈笑死打算调成5000字")
            self.assertEqual(noisy_matched, [])

            # 场景2：明确命中话题，应只召回 true_hit 而过滤掉平庸噪声
            with patch("memory.get_embedding", new=AsyncMock(return_value=query_vec)):
                matched, _ = await memory.recall_memories("前几天我们打台球谁赢了")
            self.assertEqual([m["id"] for m in matched], ["true_hit"])

    async def test_chatroom_recall_does_not_boost_self_name_lumi(self):
        import chatroom
        import database
        import memory
        import tempfile
        import time
        from pathlib import Path

        now = time.time()
        async with _isolated_db(db_name="cr_recall.db"):
            async with database.get_db() as db:
                await db.execute(
                    "INSERT INTO chatroom_memories (id, room_id, scope, content, keywords, importance, embedding, created_at) "
                    "VALUES (?, 'r1', 'connor', ?, ?, ?, ?, ?)",
                    (
                        "crm_noise_lumi",
                        "2026-11-10，知和 Lumi 打台球并调侃他。",
                        "2026-11-10,娱乐室,台球",
                        0.5,
                        memory._pack_embedding([0.65, 0.76]),
                        now - 500000,
                    ),
                )
                await db.commit()

            # vec_sim=0.65 -> score=0.449 < 0.50；旧逻辑会因“Lumi”白加 0.08 顶到 0.53
            with patch("chatroom.get_embedding", new=AsyncMock(return_value=[1.0, 0.0])):
                recalled = await chatroom.recall_chatroom_memories(
                    "Lumi~你今天跟岚聊了感觉怎么样呀？",
                    scope="connor",
                    min_results=0,
                )
            self.assertEqual(recalled, [])


class _FakeCursor:
    lastrowid = 1
    rowcount = 1

    def __init__(self, row=None):
        self.row = row

    async def fetchone(self):
        return self.row

    async def fetchall(self):
        return []


class _FakeDb:
    def __init__(self):
        self.row_factory = None

    async def execute(self, sql, params=()):
        if "SELECT model FROM conversations" in sql:
            return _FakeCursor({"model": "unit-model"})
        return _FakeCursor()

    async def commit(self):
        return None


class _FakeDbContext:
    async def __aenter__(self):
        return _FakeDb()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _fake_get_db():
    return _FakeDbContext()


if __name__ == "__main__":
    unittest.main()
