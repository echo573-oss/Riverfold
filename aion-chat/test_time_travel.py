"""时空旅行模式（原时空 / 望后）、场景时间隔离、分支记忆截断、独立记忆回流与重逢来信轻提示增量回归测试。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite

_TMP_DIR = tempfile.TemporaryDirectory(prefix="aionshome_tt_test_")
os.environ.setdefault("AIONSHOME_DATA_DIR", _TMP_DIR.name)

_AION_CHAT_DIR = Path(__file__).resolve().parent
if str(_AION_CHAT_DIR) not in sys.path:
    sys.path.insert(0, str(_AION_CHAT_DIR))

import config
import database
import chat_branching
import memory_compression
import persona_lab_adapters  # noqa: F401
import persona_lab_core
from future_letters import aionshome_adapter as fl_adapter
from future_letters import session_runner as fl_runner
from future_letters.store import FutureLettersStore
from time_travel_reflow import (
    TIME_TRAVEL_PERIOD_KIND,
    reflow_time_travel_window,
    revoke_time_travel_reflow,
)


class TestTimeTravelMode(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # 双重断言测试数据隔离（绝不触碰真实 aion-chat/data/）
        real_data_dir = (_AION_CHAT_DIR / "data").resolve()
        isolated_root = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
        self.assertTrue(Path(config.DATA_DIR).resolve().is_relative_to(isolated_root))
        self.assertTrue(Path(config.DB_PATH).resolve().is_relative_to(isolated_root))
        self.assertTrue(Path(database.DB_PATH).resolve().is_relative_to(isolated_root))
        self.assertFalse(Path(config.DB_PATH).resolve().is_relative_to(real_data_dir))

        await database.init_db()
        await memory_compression.ensure_calendar_compression_schema()

        # 写入一段 2025-08-12 的历史私聊对话和一条“未来”正式记忆
        self.anchor_ts = 1755005400.0  # 2025-08-12 21:30:00 (UTC+8)
        self.future_ts = self.anchor_ts + 86400 * 90
        async with database.get_db() as db:
            await persona_lab_core.ensure_persona_lab_schema(db)
            await db.execute("DELETE FROM persona_lab_messages")
            await db.execute("DELETE FROM persona_lab_windows")
            await db.execute("DELETE FROM messages")
            await db.execute("DELETE FROM conversations")
            await db.execute("DELETE FROM memories")
            await db.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                ("conv_old", "2025夏夜散步", self.anchor_ts - 600, self.future_ts),
            )
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("m_1", "conv_old", "user", "今晚风好舒服，我们去江边走走吧。", self.anchor_ts - 120),
            )
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("m_2", "conv_old", "assistant", "好呀，我带上薄外套就出门。", self.anchor_ts, ),
            )
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("m_future", "conv_old", "user", "这是三个月后的未来消息，原时空绝不能看到。", self.future_ts),
            )
            await db.execute(
                "INSERT INTO memories (id, content, keywords, importance, type, created_at, source_start_ts, source_end_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("mem_past_recent", "前天晚上在江边吹风聊起最喜欢的夏夜汽水", "江边,夏夜,汽水", 0.85, "daily", self.anchor_ts - 86400, self.anchor_ts - 86400, self.anchor_ts - 86400),
            )
            await db.execute(
                "INSERT INTO memories (id, content, keywords, importance, type, created_at, source_start_ts, source_end_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("mem_spanning_month", "整个八月跨界月卡：包含八月二十日去海边的未来计划", "八月,海边,江边", 0.9, "daily", self.anchor_ts + 86400 * 10, self.anchor_ts - 86400 * 5, self.anchor_ts + 86400 * 8),
            )
            await db.execute(
                "INSERT INTO memories (id, content, keywords, importance, type, created_at, source_start_ts, source_end_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("mem_future", "三个月后我们去看了极光（未来秘密）", "极光", 0.9, "daily", self.future_ts, self.future_ts, self.future_ts),
            )
            await db.commit()

    async def test_original_mode_isolation_and_scene_time(self):
        result = await chat_branching.create_chat_branch(
            "aion",
            "conv_old",
            "m_2",
            target_type="time_travel",
            config_overrides={"time_travel_mode": "original"},
            trigger_reply=False,
        )
        self.assertEqual(result["target_type"], "time_travel")
        self.assertEqual(result["time_travel_mode"], "original")

        win = result["window"]
        snap = win["config_snapshot"]
        self.assertEqual(snap["time_travel_mode"], "original")
        self.assertEqual(snap["memory_recall_mode"], "branch_cutoff")
        self.assertEqual(snap["memory_cutoff_ts"], self.anchor_ts)
        self.assertTrue(snap["include_memory_recall"])
        self.assertEqual(snap["scene_time_mode"], "branch_anchor")
        self.assertFalse(snap["include_live_context"])
        self.assertFalse(snap["include_cross_messages"])
        self.assertFalse(snap["include_system_capabilities"])
        self.assertFalse(snap["disable_active_memory_search"])

        # 快照严格截断，不含未来消息
        msgs = await persona_lab_core.list_lab_messages(win["id"])
        contents = [m["content"] for m in msgs]
        self.assertIn("好呀，我带上薄外套就出门。", contents)
        self.assertNotIn("这是三个月后的未来消息，原时空绝不能看到。", contents)

        # 构建上下文：原时空默认不加载当下实时状态、只召回分支节点前的记忆（含近3天锚定到分支前3天），
        # 严格过滤跨界月卡与未来记忆，时间显示为历史场景时间，且提示词已精简
        adapter = persona_lab_core.get_persona_adapter("aion")

        async def _fake_embed(_text, **_kwargs):
            return None

        async def _fake_digest(_recent):
            return {"keywords": ["江边", "汽水", "极光", "海边"], "topic": "夏夜", "is_search_needed": False}

        with (
            patch("persona_lab_adapters.build_context_segments", new=AsyncMock(side_effect=AssertionError("默认不应加载当下实时状态"))),
            patch("memory.get_embedding", _fake_embed),
            patch("persona_lab_adapters.instant_digest", _fake_digest),
        ):
            ctx = await adapter.build_turn_context(
                window=win,
                lab_messages=msgs,
                user_content="今天月亮真亮呀，记得江边汽水、海边和极光吗",
                effective_config=snap,
            )

        all_text = "\n".join(str(m.get("content") or "") for m in ctx.messages)
        self.assertIn("系统当前的准确时间是 2025年08月12日", all_text)
        self.assertIn("夏夜汽水", all_text)
        self.assertNotIn("极光", all_text)
        self.assertNotIn("跨界月卡", all_text)
        self.assertNotIn("[对话情境说明]", all_text)
        self.assertIn("FUTURE_LETTER_REQUEST", all_text)

        # 原时空下的主动搜索同样受分支截止时间约束：命中历史，不剧透未来
        captured_followup: list[str] = []

        async def _fake_followup_stream(messages, model_key, **kwargs):
            captured_followup.append("\n".join(str(m.get("content") or "") for m in messages))
            yield "只查到了江边汽水。"

        with (
            patch("active_memory_search.get_embedding", _fake_embed),
            patch.object(persona_lab_core, "stream_ai", _fake_followup_stream),
        ):
            followup_text, traces, calls, cancelled = await persona_lab_core._run_readonly_memory_search_followup(
                window=win,
                snapshot=snap,
                base_messages=ctx.messages,
                first_raw_text="让我想想 [MEMORY_SEARCH: 极光|detail][MEMORY_SEARCH: 夏夜汽水|detail]",
                original_question="我们去看过极光或者喝过汽水吗",
                model_key=snap["model_key"],
                base_meta={},
                temperature=None,
                max_tokens=None,
                cancel_event=persona_lab_core.asyncio.Event(),
            )
        self.assertEqual(followup_text, "只查到了江边汽水。")
        self.assertFalse(cancelled)
        self.assertEqual(len(calls), 1)
        followup_prompt = "\n".join(captured_followup)
        self.assertIn("夏夜汽水", followup_prompt)
        self.assertNotIn("极光（未来秘密）", followup_prompt)
        self.assertNotIn("跨界月卡", followup_prompt)

        # 允许在实验配置中手动调整原时空参数（不再硬锁死）
        updated = await persona_lab_core.update_lab_window_config(
            win["id"],
            {
                "memory_recall_mode": "off",
                "scene_time_mode": "current",
                "include_live_context": True,
            },
        )
        self.assertEqual(updated["config_snapshot"]["memory_recall_mode"], "off")
        self.assertFalse(updated["config_snapshot"]["include_memory_recall"])
        self.assertEqual(updated["config_snapshot"]["scene_time_mode"], "current")
        self.assertTrue(updated["config_snapshot"]["include_live_context"])

        # 修改配置后再次发言，模型指令不能绕过关闭档位。
        async def request_search(*args, **kwargs):
            yield "想想看 [MEMORY_SEARCH: 极光|detail]"

        with (
            patch.object(persona_lab_core, "stream_ai", request_search),
            patch.object(persona_lab_core, "search_actor_memories", new_callable=AsyncMock) as search,
            patch.object(persona_lab_adapters, "instant_digest", new_callable=AsyncMock) as digest,
            patch.object(persona_lab_adapters, "build_context_segments", new=AsyncMock(return_value=[])),
        ):
            events = [e async for e in persona_lab_core.run_lab_turn_stream(win["id"], "还记得吗？")]
        self.assertEqual(events[-1]["status"], "ok")
        self.assertEqual(events[-1]["message"]["content"], "想想看")
        self.assertFalse(any("检索结果" in e.get("text", "") for e in events))
        self.assertEqual(events[-1]["blocked_tools"][0]["kind"], "memory_search")
        self.assertFalse(events[-1]["blocked_tools"][0]["executed"])
        search.assert_not_awaited()
        digest.assert_not_awaited()

    async def test_cross_period_cards_use_calendar_end_not_just_last_source(self):
        import active_memory_search
        import chatroom
        import memory

        anchor = self.anchor_ts
        for target, actor, surface in (
            ("main", "aion", memory.build_surfacing_memories),
            ("chatroom", "connor", chatroom.build_surfacing_chatroom_memories),
        ):
            for kind, stage, start, end in (
                ("week", 2, 1754841600, 1755446400),
                ("month", 3, 1753977600, 1756656000),
            ):
                with self.subTest(actor=actor, kind=kind):
                    key = f"{actor}_{kind}"
                    parent = "mem_past_recent"
                    lo, hi = memory_compression._source_time_span(
                        [parent], {parent: {"source_start_ts": anchor - 3600, "source_end_ts": anchor - 600}},
                        start, end,
                    )
                    self.assertLess(hi, anchor)
                    self.assertGreater(end, anchor)
                    async with database.get_db() as db:
                        await memory_compression._insert_output(
                            db, target=target, memory_id=key, batch_id="batch_" + key,
                            item={"content": "江边汽水" + key, "keywords": ["汽水"], "importance": 0.99,
                                  "source_memory_ids": [parent]},
                            stage=stage, period_kind=kind, period_start_ts=start, period_end_ts=end,
                            source_start_ts=lo, source_end_ts=hi, allowed_source_ids=[parent], embedding=None,
                        )
                        await db.commit()
                    self.assertNotIn(key, (await surface(max_ts=anchor))[1])
                    for cutoff, visible in ((anchor, False), (end, True), (None, True)):
                        opened = await active_memory_search.open_memory_source(
                            actor, "memory:" + key, "汽水", max_ts=cutoff,
                        )
                        self.assertEqual(bool(opened), visible)

    def test_harness_real_date_warning_flags(self):
        # Codex App Server 已关闭 include_environment_context，不报真实日期风险
        codex_key = next((k for k, v in config.MODELS.items() if v.get("provider") == "codex_cli"), None)
        if codex_key:
            caps = persona_lab_core.get_model_lab_capabilities(codex_key)
            self.assertFalse(caps["harness_may_inject_real_date"])
        # 外部闭源 Harness（如 antigravity_cli / kiro_acp）显式标出可能自带真实日期
        agy_key = next((k for k, v in config.MODELS.items() if v.get("provider") in ("antigravity_cli", "antigravity_acp", "kiro_acp")), None)
        if agy_key:
            caps = persona_lab_core.get_model_lab_capabilities(agy_key)
            self.assertTrue(caps["harness_may_inject_real_date"])
            self.assertTrue(bool(caps["real_date_warning"]))

    async def test_reflow_idempotent_compression_exclusion_source_lookup_and_revoke(self):
        created = await chat_branching.create_chat_branch(
            "aion",
            "conv_old",
            "m_2",
            target_type="time_travel",
            config_overrides={"time_travel_mode": "original"},
            trigger_reply=False,
        )
        win_id = created["window"]["id"]

        # 新增穿越后的真实重逢对话
        m_user = await persona_lab_core.save_lab_message(win_id, role="user", source="human", content="其实我从未来回来看你了，那天江边很冷。")
        m_ai = await persona_lab_core.save_lab_message(win_id, role="assistant", source="candidate_model", content="那这次我多带一条围巾给你。")

        fake_ai = AsyncMock(return_value=json.dumps({
            "memories": [{
                "content": "重逢对话中你回到2025年夏夜江边，我答应这次多带一条围巾给你（本次重逢新对话，未改变原历史）。",
                "keywords": ["夏夜", "围巾", "重逢"],
                "importance": 0.72,
            }]
        }, ensure_ascii=False))

        before_ts = time.time() - 2
        with patch("memory.get_embedding", new=AsyncMock(return_value=None)):
            res1 = await reflow_time_travel_window(win_id, ai_call_fn=fake_ai)

        self.assertEqual(res1["status"], "reflowed")
        self.assertEqual(len(res1["memory_ids"]), 1)
        mem_id = res1["memory_ids"][0]

        # 1. 验证正式库记录：实际发生时间、前缀标注、period_kind='time_travel'
        async with database.get_db() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute("SELECT * FROM memories WHERE id=?", (mem_id,))).fetchone()
            self.assertIsNotNone(row)
            self.assertGreaterEqual(float(row["created_at"]), before_ts)
            self.assertIn("【时空旅行·原时空｜节点 2025-08-12】", row["content"])
            self.assertEqual(row["period_kind"], TIME_TRAVEL_PERIOD_KIND)
            src_ids = json.loads(row["source_msg_id"])
            self.assertIn(f"lab:{m_user['id']}", src_ids)
            self.assertIn(f"lab:{m_ai['id']}", src_ids)

        # 2. 永不进入自动日压缩候选
        daily_candidates = await memory_compression._candidate_rows("main", "daily")
        self.assertNotIn(mem_id, [r["id"] for r in daily_candidates])

        # 3. 正式环境可按需检索穿越原文
        import memory as mem_mod
        detail_text = await mem_mod.fetch_source_details([dict(row)], ["围巾"])
        self.assertIn("多带一条围巾", detail_text)

        # 4. 幂等：重复调用不重复写入
        res2 = await reflow_time_travel_window(win_id, ai_call_fn=fake_ai)
        self.assertEqual(res2["status"], "already_reflowed")
        self.assertTrue(res2["idempotent"])
        self.assertEqual(fake_ai.await_count, 1)

        # 5. 一键撤销：正式记忆和覆盖登记清理，分支原文完好保留
        rev = await revoke_time_travel_reflow(win_id)
        self.assertEqual(rev["status"], "revoked")
        self.assertEqual(rev["deleted_count"], 1)
        async with database.get_db() as db:
            row_after = await (await db.execute("SELECT id FROM memories WHERE id=?", (mem_id,))).fetchone()
            self.assertIsNone(row_after)
            cov_after = await (await db.execute(
                "SELECT COUNT(*) FROM memory_message_coverage WHERE memory_id=?", (mem_id,)
            )).fetchone()
            self.assertEqual(cov_after[0], 0)
        branch_msgs = await persona_lab_core.list_lab_messages(win_id)
        self.assertEqual(len(branch_msgs), 4)

    async def test_reunion_letter_directive_and_original_mode_isolation(self):
        # 普通测试窗口拦截 FUTURE_LETTER_REQUEST，时空旅行窗口放行但仍拦截 MEMORY
        raw = "写封信吧 [FUTURE_LETTER_REQUEST: 江边的晚风] [MEMORY: 这条必须拦截]"
        vis_lab, blk_lab = persona_lab_core.intercept_lab_tool_commands(raw, allow_future_letter=False)
        self.assertEqual(vis_lab, "写封信吧")
        self.assertTrue(all(not b["executed"] for b in blk_lab))

        vis_tt, blk_tt = persona_lab_core.intercept_lab_tool_commands(raw, allow_future_letter=True)
        self.assertEqual(vis_tt, "写封信吧")
        fl_entry = next(b for b in blk_tt if b["kind"] == "future_letter_request")
        mem_entry = next(b for b in blk_tt if b["kind"] == "memory_write")
        self.assertTrue(fl_entry["executed"])
        self.assertFalse(mem_entry["executed"])

        # 验证 session_runner 在原时空重逢来信下：关闭探索、注入场景时间、保留自定义 category_label、独立标记重逢来信，
        # 并将基于历史场景时间的定时拆封日期自动平移到真实未来
        store = FutureLettersStore(Path(_TMP_DIR.name) / "tt_fl_root")
        opp = store.create_standalone_opportunity(
            actor_id="aion",
            writing_mode="present_note",
            locked_model_key="fake-model",
            prompt_hint="夏夜江边",
            branch_spec={
                "source_window_id": "conv_old",
                "source_window_title": "2025夏夜散步",
                "source_message_id": "m_2",
                "trigger_context": "用户：今晚风好舒服",
                "time_travel": {
                    "reunion_letter": True,
                    "mode": "original",
                    "mode_label": "原时空",
                    "persona_id": "aion",
                    "anchor_ts": self.anchor_ts,
                    "anchor_date": "2025-08-12",
                    "source_window_id": "conv_old",
                    "source_window_title": "2025夏夜散步",
                    "source_message_id": "m_2",
                    "lab_window_id": "lab_win_1",
                    "scene_ts": self.anchor_ts + 300,
                    "scene_time_str": "2025-08-12 21:35",
                },
            },
            origin="time_travel_reunion",
        )

        captured_prompts: list[str] = []

        class _FakeHost:
            def list_actors(self):
                return [{"id": "user", "display_name": "小鱼"}, {"id": "aion", "display_name": "岚"}]

            def get_actor_display_name(self, aid):
                return "岚" if aid == "aion" else "小鱼"

            def validate_locked_model(self, model_key):
                return {"model_key": model_key, "provider": "vertex", "model_id": "fake-id", "available": True}

            def get_persona_context_baseline(self, actor_id, *, mode, model_key):
                return {"system_messages": [], "persona_source": "test", "persona_config_sha256": "abc", "river_available": True}

            async def invoke_locked_private_model(self, *args, **kwargs):
                messages = kwargs.get("messages") or (args[2] if len(args) > 2 else [])
                mkey = kwargs.get("locked_model_key") or kwargs.get("model_key") or "fake-model"
                captured_prompts.append("\n".join(str(m.get("content") or "") for m in messages))
                return fl_runner.ModelInvocationResult(
                    text=json.dumps({
                        "action": "seal_letter",
                        "continue": False,
                        "letters": [{
                            "recipient_id": "user",
                            "title": "江边风起时",
                            "body": "写给穿过时光来看我的你。",
                            "unlock_mode": "scheduled",
                            "unlock_at": "2025-09-12",
                            "category_label": "悄悄话",
                        }],
                    }, ensure_ascii=False),
                    actual_model_key=mkey,
                    actual_provider="vertex",
                    confirmed_model_id="fake-id",
                    confirmed_provider="vertex",
                    model_verification="verified",
                    persona_source="test",
                    persona_config_sha256="abc",
                    private_isolated=True,
                    ephemeral_session=True,
                )

        done_opp = await fl_runner.run_writing_opportunity(
            store=store,
            host=_FakeHost(),
            opportunity_id=opp["id"],
            actor_id="aion",
            writing_mode="present_note",
            locked_model_key="fake-model",
            prompt_hint="夏夜江边",
            branch_spec=opp["branch_spec"],
        )
        self.assertEqual(done_opp.status, "completed")
        self.assertEqual(len(done_opp.letter_ids), 1)
        self.assertTrue(any("现在时间：2025-08-12 21:35" in p for p in captured_prompts))
        self.assertTrue(all("search_memory" not in p for p in captured_prompts))

        envelopes = store.list_envelopes(viewer_id="user")
        env = next(e for e in envelopes if e["id"] == done_opp.letter_ids[0])
        # 自定义 category_label 保留，重逢来信作为独立来源标识存在
        self.assertEqual(env["category_label"], "悄悄话")
        self.assertTrue(env["is_reunion_letter"])
        self.assertEqual(env["source_badge"], "重逢来信")
        # 2025-09-12 已按相对场景偏移平移到真实未来，不会刚封存就立刻到期
        self.assertEqual(env["state"], "sealed")
        self.assertFalse(env["is_available"])
        self.assertIn("time_travel_unlock_mapping", env["source_trace"])
        self.assertEqual(env["source_trace"]["time_travel"]["lab_window_id"], "lab_win_1")
        self.assertEqual(env["source_trace"]["branch"]["source_message_id"], "m_2")

    def test_scene_unlock_date_conversion_and_validation(self):
        from future_letters.domain import LetterError

        scene_ts = self.anchor_ts  # 2025-08-12
        real_now_ts = self.anchor_ts + 86400 * 490  # ~2026-12

        # 1. 相对历史场景的未来日期 -> 平移到真实未来
        u_at, _, _, mapping = fl_runner._resolve_time_travel_unlock_dates(
            unlock_mode="scheduled",
            unlock_at="2025-09-12",
            unlock_window_start=None,
            unlock_window_end=None,
            scene_ts=scene_ts,
            real_now_ts=real_now_ts,
        )
        self.assertIsNotNone(mapping)
        self.assertGreater(fl_runner.parse_iso_timestamp(u_at), real_now_ts)

        # 2. 已经是真实未来日期 -> 原样保留
        u_at2, _, _, mapping2 = fl_runner._resolve_time_travel_unlock_dates(
            unlock_mode="scheduled",
            unlock_at="2028-01-01",
            unlock_window_start=None,
            unlock_window_end=None,
            scene_ts=scene_ts,
            real_now_ts=real_now_ts,
        )
        self.assertIsNone(mapping2)
        self.assertTrue(u_at2.startswith("2028-01-01"))

        # 3. 早于场景时间 -> 明确报错
        with self.assertRaises(LetterError):
            fl_runner._resolve_time_travel_unlock_dates(
                unlock_mode="scheduled",
                unlock_at="2025-08-01",
                unlock_window_start=None,
                unlock_window_end=None,
                scene_ts=scene_ts,
                real_now_ts=real_now_ts,
            )

        # 4. 随机信相对历史场景区间 -> 平移到真实未来区间
        _, ws, we, r_map = fl_runner._resolve_time_travel_unlock_dates(
            unlock_mode="random",
            unlock_at=None,
            unlock_window_start="2025-08-20",
            unlock_window_end="2025-09-20",
            scene_ts=scene_ts,
            real_now_ts=real_now_ts,
        )
        self.assertIsNotNone(r_map)
        self.assertGreater(fl_runner.parse_iso_timestamp(ws), real_now_ts)
        self.assertGreater(fl_runner.parse_iso_timestamp(we), fl_runner.parse_iso_timestamp(ws))

    async def test_concurrent_reflow_is_idempotent(self):
        import asyncio

        created = await chat_branching.create_chat_branch(
            "aion",
            "conv_old",
            "m_2",
            target_type="time_travel",
            config_overrides={"time_travel_mode": "original"},
            trigger_reply=False,
        )
        win_id = created["window"]["id"]
        await persona_lab_core.save_lab_message(win_id, role="user", source="human", content="并发测试消息")

        call_count = 0

        async def _slow_ai(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.05)
            return json.dumps({
                "memories": [{"content": "并发回流只应写入一次。", "keywords": ["并发"], "importance": 0.6}]
            }, ensure_ascii=False)

        with patch("memory.get_embedding", new=AsyncMock(return_value=None)):
            r1, r2 = await asyncio.gather(
                reflow_time_travel_window(win_id, ai_call_fn=_slow_ai),
                reflow_time_travel_window(win_id, ai_call_fn=_slow_ai),
            )

        self.assertEqual(call_count, 1)
        statuses = {r1["status"], r2["status"]}
        self.assertEqual(statuses, {"reflowed", "already_reflowed"})
        async with database.get_db() as db:
            cnt = await (await db.execute(
                "SELECT COUNT(*) FROM memories WHERE source_conv=?", (f"time_travel:{win_id}",)
            )).fetchone()
            self.assertEqual(cnt[0], 1)

    async def test_time_travel_sealed_letter_notice_persists_broadcasts_and_stays_out_of_context(self):
        created = await chat_branching.create_chat_branch(
            "aion",
            "conv_old",
            "m_2",
            target_type="time_travel",
            config_overrides={"time_travel_mode": "lookback"},
            trigger_reply=False,
        )
        win = created["window"]
        self.assertIn("望后模式", win["title"])

        broadcast_events: list[dict] = []

        async def _fake_broadcast(ev):
            broadcast_events.append(ev)

        with patch("ws.manager.broadcast", _fake_broadcast):
            saved_notice = await fl_adapter.publish_future_letter_sealed_notice(
                {
                    "id": "flt_tt_notice_1",
                    "author_id": "aion",
                    "author_name": "岚",
                    "recipient_id": "user",
                    "unlock_mode": "scheduled",
                    "category_label": "悄悄话",
                    "display_category": "悄悄话",
                },
                channel="persona_lab",
                scope_id=win["id"],
            )

        self.assertIsNotNone(saved_notice)
        self.assertEqual(saved_notice["role"], "system")
        self.assertEqual(saved_notice["source"], "future_letter_sealed")
        self.assertEqual(saved_notice["attachments"][0]["type"], "future_letter_sealed")
        self.assertEqual(len(broadcast_events), 1)
        self.assertEqual(broadcast_events[0]["type"], "persona_lab_notice")
        self.assertEqual(broadcast_events[0]["window_id"], win["id"])

        # 数据库读回带 attachments，但绝不进入模型对话历史与记忆回流
        msgs = await persona_lab_core.list_lab_messages(win["id"])
        notice_row = next(m for m in msgs if m["role"] == "system")
        self.assertEqual(notice_row["attachments"][0]["letter_id"], "flt_tt_notice_1")

        formatted = persona_lab_adapters._format_lab_history_messages(msgs, ai_sender="aion", context_limit=30)
        self.assertFalse(any("寄往以后" in m["content"] for m in formatted))

        from persona_lab_autochat import _build_agent_messages
        # 提示不应成为代聊模型的自述，也不能挤掉真实对话。
        agent = _build_agent_messages({}, msgs + [notice_row] * 24, round_index=1, target_rounds=2)
        self.assertNotIn(notice_row["content"], [m["content"] for m in agent])
        self.assertIn("好呀，我带上薄外套就出门。", [m["content"] for m in agent])

        reflow_empty = await reflow_time_travel_window(win["id"])
        self.assertEqual(reflow_empty["status"], "empty")

    async def test_lab_latest_page_and_explicit_older_offsets(self):
        from routes.persona_lab import api_list_messages

        window = await persona_lab_core.create_lab_window("aion")
        wid = window["id"]
        async with database.get_db() as db:
            await db.executemany(
                "INSERT INTO persona_lab_messages(id,window_id,role,source,content,created_at) VALUES(?,?,?,?,?,?)",
                [(f"page_{i}", wid, "user", "human", str(i), self.anchor_ts) for i in range(206)],
            )
            await db.commit()
        notice = await persona_lab_core.save_lab_message(
            wid, role="system", source="future_letter_sealed", content="已寄出",
        )
        page = await api_list_messages(wid, offset=None, limit=200)
        self.assertEqual(page["total"], 207)
        self.assertEqual(len(page["messages"]), 200)
        self.assertEqual(page["messages"][-1]["id"], notice["id"])
        older = await persona_lab_core.list_lab_messages(wid, offset=0, limit=7)
        self.assertEqual([m["id"] for m in older + page["messages"][:-1]], [f"page_{i}" for i in range(206)])
        self.assertEqual((await persona_lab_core.list_lab_messages(wid, offset=5, limit=1))[0]["id"], "page_5")

    async def test_lumi_historical_branch_defaults_cutoff_and_scene_time(self):
        async with database.get_db() as db:
            await db.execute("DELETE FROM chatroom_messages")
            await db.execute("DELETE FROM chatroom_rooms")
            await db.execute("DELETE FROM chatroom_memories")
            await db.execute(
                "INSERT INTO chatroom_rooms (id, title, type, created_at, updated_at) VALUES (?, ?, 'connor_1v1', ?, ?)",
                ("room_lumi_old", "2025夏日唱片店", self.anchor_ts - 600, self.future_ts),
            )
            await db.execute(
                "INSERT INTO chatroom_messages (id, room_id, sender, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("lm_1", "room_lumi_old", "user", "这张老黑胶你听过吗", self.anchor_ts - 60),
            )
            await db.execute(
                "INSERT INTO chatroom_messages (id, room_id, sender, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("lm_2", "room_lumi_old", "connor", "听过，吉他前奏特别温柔。", self.anchor_ts),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id, room_id, scope, content, keywords, importance, created_at, source_start_ts, source_end_ts) "
                "VALUES (?, 'room_lumi_old', 'connor', ?, ?, 0.85, ?, ?, ?)",
                ("crm_past", "前两天在唱片店试听了橙色封面的老黑胶", "唱片店,老黑胶", self.anchor_ts - 86400, self.anchor_ts - 86400, self.anchor_ts - 86400),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id, room_id, scope, content, keywords, importance, created_at, source_start_ts, source_end_ts) "
                "VALUES (?, 'room_lumi_old', 'connor', ?, ?, 0.9, ?, ?, ?)",
                ("crm_span", "跨界月卡：八月下旬一起修了录音机（未来）", "唱片店,录音机", self.anchor_ts + 86400 * 5, self.anchor_ts - 86400 * 3, self.anchor_ts + 86400 * 4),
            )
            await db.execute(
                "INSERT INTO chatroom_memories (id, room_id, scope, content, keywords, importance, created_at, source_start_ts, source_end_ts) "
                "VALUES (?, 'room_lumi_old', 'connor', ?, ?, 0.9, ?, ?, ?)",
                ("crm_future", "三个月后冬天一起堆了雪人（未来秘密）", "雪人,黑胶", self.future_ts, self.future_ts, self.future_ts),
            )
            await db.commit()

        created = await chat_branching.create_chat_branch(
            "connor",
            "room_lumi_old",
            "lm_2",
            target_type="persona_lab",
            trigger_reply=False,
        )
        win = created["window"]
        snap = win["config_snapshot"]
        self.assertEqual(snap["memory_recall_mode"], "branch_cutoff")
        self.assertEqual(snap["scene_time_mode"], "branch_anchor")
        self.assertFalse(snap["include_live_context"])
        self.assertFalse(snap["include_system_capabilities"])

        adapter = persona_lab_core.get_persona_adapter("connor")
        msgs = await persona_lab_core.list_lab_messages(win["id"])

        async def _fake_embed(_text, **_kwargs):
            return None

        async def _fake_digest(_recent):
            return {"keywords": ["唱片店", "老黑胶", "雪人", "录音机"], "topic": "老黑胶", "is_search_needed": False}

        with (
            patch("persona_lab_adapters.build_context_segments", new=AsyncMock(side_effect=AssertionError("默认不应加载当下实时状态"))),
            patch("chatroom.get_embedding", _fake_embed),
            patch("memory.get_embedding", _fake_embed),
            patch("context_builder.instant_digest", _fake_digest),
        ):
            ctx = await adapter.build_turn_context(
                window=win,
                lab_messages=msgs,
                user_content="记得橙色老黑胶、录音机和雪人吗",
                effective_config=snap,
            )

        all_text = "\n".join(str(m.get("content") or "") for m in ctx.messages)
        self.assertIn("系统当前的准确时间是 2025年08月12日", all_text)
        self.assertIn("橙色封面的老黑胶", all_text)
        self.assertNotIn("跨界月卡", all_text)
        self.assertNotIn("堆了雪人", all_text)


if __name__ == "__main__":
    unittest.main()
