import scene_migration
import asyncio
import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import database
import memory
import window_toc
from routes import chat as chat_routes
from routes import chatroom as chatroom_routes
from routes import files as files_routes
from routes import window_toc as window_toc_routes


async def _seed_private_messages(conv_id: str, count: int, *, start_ts: float = 1000.0, step: float = 10.0, text_len: int = 12):
    async with database.get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO conversations (id, title, model, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (conv_id, f"会话-{conv_id}", "test-model", start_ts, start_ts),
        )
        for i in range(1, count + 1):
            role = "user" if i % 2 == 1 else "assistant"
            ts = start_ts + i * step
            content = f"msg-{i}-" + ("测试内容" * max(1, text_len // 4))
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (f"{conv_id}_m{i}", conv_id, role, content[:max(10, text_len)], ts),
            )
        await db.commit()


async def _seed_chatroom_messages(room_id: str, count: int, *, start_ts: float = 2000.0, step: float = 10.0):
    async with database.get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO chatroom_rooms (id, title, type, context_minutes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (room_id, f"房间-{room_id}", "group", 30, start_ts, start_ts),
        )
        for i in range(1, count + 1):
            sender = "user" if i % 3 == 1 else ("aion" if i % 3 == 2 else "connor")
            ts = start_ts + i * step
            await db.execute(
                "INSERT INTO chatroom_messages (id, room_id, sender, content, attachments, created_at) VALUES (?, ?, ?, ?, '[]', ?)",
                (f"{room_id}_cm{i}", room_id, sender, f"群消息第{i}条内容", ts),
            )
        await db.commit()


class WindowTocTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await window_toc.stop()
        await database.init_db()
        async with database.get_db() as db:
            await db.execute("DELETE FROM window_toc_chapters")
            await db.execute("DELETE FROM window_toc_state")
            await db.execute("DELETE FROM messages")
            await db.execute("DELETE FROM conversations")
            await db.execute("DELETE FROM chatroom_messages")
            await db.execute("DELETE FROM chatroom_rooms")
            await db.execute("DELETE FROM chatroom_digest_anchors")
            await db.commit()

    async def asyncTearDown(self):
        await window_toc.stop()

    async def test_existing_window_init_locks_legacy_messages_without_autobackfill(self):
        # 100 条存量老会话（keep_recent=30）：初始化应把全部 100 条锁定为存量历史
        await _seed_private_messages("conv-legacy", 100)
        mock_model = AsyncMock(return_value='{"append_previous": null, "chapters": []}')
        with patch.object(window_toc, "_call_toc_model", mock_model):
            res = await window_toc.process_scope_incremental("private", "conv-legacy", keep_recent=30)
        self.assertEqual(res.get("skipped"), "below_threshold")
        self.assertEqual(mock_model.await_count, 0)

        payload = await window_toc.get_scope_toc_payload("private", "conv-legacy", keep_recent=30)
        self.assertEqual(payload["overflow_count"], 0)
        self.assertEqual(payload["unindexed_older_count"], 100)
        self.assertEqual(payload["chapters"], [])

        # 再新增 20 条消息，不应把原先的 71..90 挤进自动压缩
        async with database.get_db() as db:
            for i in range(101, 121):
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                    (f"conv-legacy_m{i}", "conv-legacy", "user", f"新消息{i}", 1000.0 + i * 10),
                )
            await db.commit()
        with patch.object(window_toc, "_call_toc_model", mock_model):
            res2 = await window_toc.process_scope_incremental("private", "conv-legacy", keep_recent=30)
        self.assertEqual(res2.get("skipped"), "below_threshold")
        self.assertEqual(res2.get("overflow_count"), 0)
        self.assertEqual(mock_model.await_count, 0)

        # 不足一窗（20 条）的老会话初始化后，即使后续新增 50 条也不得自动压缩原 1..20 条
        await _seed_private_messages("conv-short-legacy", 20, start_ts=5000.0)
        await window_toc.get_scope_toc_payload("private", "conv-short-legacy", keep_recent=30)
        async with database.get_db() as db:
            for i in range(21, 71):
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                    (f"conv-short-legacy_m{i}", "conv-short-legacy", "user", f"新增{i}", 5000.0 + i * 10),
                )
            await db.commit()
        short_resp = json.dumps({
            "append_previous": None,
            "chapters": [{"start_idx": 1, "end_idx": 20, "title": "增量新话题", "summary": "仅覆盖新增消息。"}],
        }, ensure_ascii=False)
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value=short_resp)):
            res3 = await window_toc.process_scope_incremental("private", "conv-short-legacy", keep_recent=30)
        self.assertTrue(res3["ok"])
        p3 = await window_toc.get_scope_toc_payload("private", "conv-short-legacy", keep_recent=30)
        self.assertEqual(p3["chapters"][0]["start_msg_id"], "conv-short-legacy_m21")
        self.assertEqual(p3["chapters"][0]["end_msg_id"], "conv-short-legacy_m40")
        self.assertEqual(p3["unindexed_older_count"], 20)

    async def test_overflow_20_messages_and_char_threshold_triggers(self):
        # 模拟新建空白对话：先创建会话并初始化空目录状态
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES ('conv-20', '会话-20', 'test-model', 1000.0, 1000.0)"
            )
            await window_toc.ensure_scope_initialized(db, "private", "conv-20", keep_recent=30, msgs=[])
            await db.commit()
        await _seed_private_messages("conv-20", 50, start_ts=1000.0)

        mock_resp = json.dumps({
            "append_previous": None,
            "chapters": [
                {"start_idx": 1, "end_idx": 10, "title": "前十条话题", "summary": "讨论了第一部分。"},
                {"start_idx": 11, "end_idx": 20, "title": "后十条话题", "summary": "讨论了第二部分。"},
            ],
        }, ensure_ascii=False)
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value=mock_resp)):
            res = await window_toc.process_scope_incremental("private", "conv-20", keep_recent=30)

        self.assertTrue(res["ok"])
        self.assertEqual(res["processed_messages"], 20)
        self.assertEqual(len(res["created_ids"]), 2)
        payload = await window_toc.get_scope_toc_payload("private", "conv-20", keep_recent=30)
        self.assertEqual(len(payload["chapters"]), 2)
        self.assertEqual(payload["chapters"][0]["start_msg_id"], "conv-20_m1")
        self.assertEqual(payload["chapters"][0]["end_msg_id"], "conv-20_m10")
        self.assertEqual(payload["chapters"][1]["start_msg_id"], "conv-20_m11")
        self.assertEqual(payload["chapters"][1]["end_msg_id"], "conv-20_m20")
        self.assertEqual(payload["overflow_count"], 0)

        # 字数触发：8 条以上且 >= 8000 字
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES ('conv-chars', '会话-chars', 'test-model', 5000.0, 5000.0)"
            )
            await window_toc.ensure_scope_initialized(db, "private", "conv-chars", keep_recent=5, msgs=[])
            await db.commit()
        await _seed_private_messages("conv-chars", 5, start_ts=5000.0, text_len=20)
        async with database.get_db() as db:
            for i in range(6, 11):
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                    (f"conv-chars_m{i}", "conv-chars", "assistant", "超长文本" * 500, 5000.0 + i * 10),
                )
            for i in range(11, 21):
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                    (f"conv-chars_m{i}", "conv-chars", "user", f"后续消息{i}", 5000.0 + i * 10),
                )
            await db.commit()
        char_resp = json.dumps({
            "append_previous": None,
            "chapters": [{"start_idx": 1, "end_idx": 15, "title": "长文探讨", "summary": "汇总了长文要点。"}],
        }, ensure_ascii=False)
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value=char_resp)):
            res2 = await window_toc.process_scope_incremental("private", "conv-chars", keep_recent=5)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["processed_messages"], 15)

    async def test_idle_30min_trigger(self):
        await _seed_private_messages("conv-idle", 18, start_ts=1000.0, step=10.0)
        # 首次在只有 8 条时初始化，使后面多出的 10 条成为溢出
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_state (scope_type, scope_id, enabled, keep_recent, anchor_ts, anchor_msg_id, init_floor_ts, init_floor_msg_id, initialized, updated_at) "
                "VALUES ('private', 'conv-idle', 1, 10, 0, '', 0, '', 1, 1000.0)"
            )
            await db.commit()
        idle_resp = json.dumps({
            "append_previous": None,
            "chapters": [{"start_idx": 1, "end_idx": 8, "title": "睡前闲聊收尾", "summary": "聊了几句收尾。"}],
        }, ensure_ascii=False)
        # 最后一条 ts = 1180.0；未满 30 分钟时不应触发
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value=idle_resp)) as mock_call:
            count_early = await window_toc.run_idle_sweep_once(now_ts=1180.0 + 600.0)
            self.assertEqual(count_early, 0)
            self.assertEqual(mock_call.await_count, 0)

            count_due = await window_toc.run_idle_sweep_once(now_ts=1180.0 + 1900.0)
            self.assertEqual(count_due, 1)
            self.assertEqual(mock_call.await_count, 1)

    async def test_invalid_json_does_not_advance_cursor_and_sets_cooldown(self):
        await _seed_private_messages("conv-bad", 50, start_ts=1000.0)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_state (scope_type, scope_id, enabled, keep_recent, anchor_ts, anchor_msg_id, init_floor_ts, init_floor_msg_id, initialized, updated_at) "
                "VALUES ('private', 'conv-bad', 1, 30, 0, '', 0, '', 1, 1000.0)"
            )
            await db.commit()

        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value="not valid json")):
            res = await window_toc.process_scope_incremental("private", "conv-bad", keep_recent=30, now_ts=5000.0)
        self.assertFalse(res["ok"])
        payload = await window_toc.get_scope_toc_payload("private", "conv-bad", keep_recent=30)
        self.assertEqual(payload["state"]["anchor_ts"], 0.0)
        self.assertEqual(payload["overflow_count"], 20)
        self.assertTrue(payload["state"]["last_error"])

        # 冷却期内不再调用模型
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value="{}")) as mock_call:
            res_cool = await window_toc.process_scope_incremental("private", "conv-bad", keep_recent=30, now_ts=5060.0)
        self.assertEqual(res_cool.get("skipped"), "cooldown")
        self.assertEqual(mock_call.await_count, 0)

    async def test_append_previous_and_user_edited_protection(self):
        await _seed_private_messages("conv-app", 50, start_ts=1000.0, step=10.0)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_state (scope_type, scope_id, enabled, keep_recent, anchor_ts, anchor_msg_id, init_floor_ts, init_floor_msg_id, initialized, updated_at) "
                "VALUES ('private', 'conv-app', 1, 30, 0, '', 0, '', 1, 1000.0)"
            )
            await db.commit()

        first_resp = json.dumps({
            "append_previous": None,
            "chapters": [{"start_idx": 1, "end_idx": 20, "title": "周末出行计划", "summary": "初步定下去西湖。"}],
        }, ensure_ascii=False)
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value=first_resp)):
            await window_toc.process_scope_incremental("private", "conv-app", keep_recent=30)

        async with database.get_db() as db:
            for i in range(51, 71):
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                    (f"conv-app_m{i}", "conv-app", "user", f"追加消息{i}", 1000.0 + i * 10),
                )
            await db.commit()

        second_resp = json.dumps({
            "append_previous": {"end_idx": 20, "title": "周末杭州西湖出行全方案", "summary": "补充了早茶和住处安排。"},
            "chapters": [],
        }, ensure_ascii=False)
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value=second_resp)):
            res2 = await window_toc.process_scope_incremental("private", "conv-app", keep_recent=30)
        self.assertTrue(res2["appended_previous"])
        payload = await window_toc.get_scope_toc_payload("private", "conv-app", keep_recent=30)
        self.assertEqual(len(payload["chapters"]), 1)
        ch = payload["chapters"][0]
        self.assertEqual(ch["msg_count"], 40)
        self.assertEqual(ch["end_msg_id"], "conv-app_m40")

        # 用户手动编辑后，allow_append_prev 必须变为 False
        await window_toc.update_chapter(ch["id"], title="我改过的标题")
        self.assertFalse(window_toc._can_append_previous({**ch, "user_edited": 1}, [{"created_at": 1410.0}]))

    async def test_manual_and_ai_merge_and_volume_rollup(self):
        await _seed_chatroom_messages("room-m", 40, start_ts=3000.0, step=10.0)
        async with database.get_db() as db:
            now = 4000.0
            for idx in range(25):
                start_i = idx + 1
                await db.execute(
                    "INSERT INTO window_toc_chapters "
                    "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                    "VALUES (?, 'chatroom', 'room-m', ?, 0, '', ?, ?, ?, ?, ?, ?, 1, '2026-11-19', 0, 1, 'active', ?, ?)",
                    (
                        f"ch_{idx+1}", idx + 1, f"章节{idx+1}", f"第{idx+1}段摘要",
                        f"room-m_cm{start_i}", f"room-m_cm{start_i}",
                        3000.0 + start_i * 10, 3000.0 + start_i * 10, now, now,
                    ),
                )
            await db.commit()

        # 测试手动合并第 1 和第 2 章
        merged = await window_toc.merge_chapters(
            "chatroom", "room-m", ["ch_1", "ch_2"],
            mode="manual", title="插科打诨合集", summary="合并了前两段闲聊。",
        )
        self.assertEqual(merged["start_msg_id"], "room-m_cm1")
        self.assertEqual(merged["end_msg_id"], "room-m_cm2")
        self.assertEqual(merged["msg_count"], 2)

        # 测试 AI 合并第 3 和第 4 章
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value='{"title":"AI合并标题","summary":"AI合并摘要。"}')):
            merged_ai = await window_toc.merge_chapters("chatroom", "room-m", ["ch_3", "ch_4"], mode="ai")
        self.assertEqual(merged_ai["title"], "AI合并标题")
        self.assertEqual(merged_ai["start_msg_id"], "room-m_cm3")
        self.assertEqual(merged_ai["end_msg_id"], "room-m_cm4")

        # 补够 25 条未归卷章节以触发阶段总览打包
        async with database.get_db() as db:
            for extra in range(30, 33):
                await db.execute(
                    "INSERT INTO window_toc_chapters "
                    "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                    "VALUES (?, 'chatroom', 'room-m', 99, 0, '', ?, ?, ?, ?, ?, ?, 1, '2026-11-19', 0, 1, 'active', 4000.0, 4000.0)",
                    (f"ch_{extra}", f"补充{extra}", f"补充摘要{extra}", f"room-m_cm{extra}", f"room-m_cm{extra}", 3000.0 + extra * 10, 3000.0 + extra * 10),
                )
            await db.commit()

        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value='{"title":"第一阶段总览","summary":"汇总了前期十余段对话。"}')):
            vol_id = await window_toc.maybe_rollup_volumes("chatroom", "room-m")
        self.assertIsNotNone(vol_id)
        payload = await window_toc.get_scope_toc_payload("chatroom", "room-m")
        self.assertEqual(len(payload["volumes"]), 1)
        grouped_children = [c for c in payload["chapters"] if c["parent_id"] == vol_id]
        self.assertEqual(len(grouped_children), window_toc.ROLLUP_BATCH_SIZE)

    async def test_prompt_dedupe_timeline_cutoff_and_guest(self):
        await _seed_chatroom_messages("room-dedupe", 30, start_ts=1000.0, step=10.0)
        # 第1章: 1010..1050 (会被 memory 覆盖)
        # 第2章: 1060..1100 (未进库，未被覆盖 -> 应保留摘要)
        # 第3章: 1110..1150 (设为 stale -> 不得注入)
        # 第4章: 1160..1220 (结尾进入 timeline_messages -> 应被严格截断)
        async with database.get_db() as db:
            await db.executemany(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES (?, 'chatroom', 'room-dedupe', ?, 0, '', ?, ?, ?, ?, ?, ?, 5, '2026-11-19', 0, 1, ?, 2000.0, 2000.0)",
                [
                    ("d1", 1, "已进记忆库的话题", "重复摘要不应再次出现", "room-dedupe_cm1", "room-dedupe_cm5", 1010.0, 1050.0, "active"),
                    ("d2", 2, "刚聊过的热区话题", "热区摘要应当完整保留", "room-dedupe_cm6", "room-dedupe_cm10", 1060.0, 1100.0, "active"),
                    ("d3", 3, "原话已变动的章节", "过期旧摘要不应注入AI", "room-dedupe_cm11", "room-dedupe_cm15", 1110.0, 1150.0, "stale"),
                    ("d4", 4, "紧接当前原话", "已在原文窗口里的摘要不应出现", "room-dedupe_cm16", "room-dedupe_cm22", 1160.0, 1220.0, "active"),
                ],
            )
            await db.commit()

        timeline_msgs = [{"id": f"room-dedupe_cm{i}", "created_at": 1000.0 + i * 10} for i in range(18, 31)]
        covered_memories = [{
            "id": "mem1",
            "source_conv": "chatroom:room-dedupe",
            "source_start_ts": 1005.0,
            "source_end_ts": 1055.0,
        }]

        with patch.object(window_toc, "load_digest_anchor", return_value=1055.0):
            aion_block = await window_toc.build_window_toc_prompt_block(
                "chatroom",
                "room-dedupe",
                actor="aion",
                timeline_messages=timeline_msgs,
                covered_memories=covered_memories,
            )

        self.assertNotIn("已进记忆库的话题", aion_block)
        self.assertNotIn("重复摘要不应再次出现", aion_block)
        self.assertIn("热区摘要应当完整保留", aion_block)
        self.assertNotIn("原话已变动的章节", aion_block)
        self.assertNotIn("已在原文窗口里的摘要不应出现", aion_block)

        # Guest 模式无记忆库，第1章与第2章都应保留摘要（stale 和原文重叠章节仍排除）
        guest_block = await window_toc.build_window_toc_prompt_block(
            "chatroom",
            "room-dedupe",
            actor="guest",
            timeline_messages=timeline_msgs,
            covered_memories=covered_memories,
        )
        self.assertIn("重复摘要不应再次出现", guest_block)
        self.assertIn("热区摘要应当完整保留", guest_block)
        self.assertNotIn("原话已变动的章节", guest_block)

    async def test_codex_sentinel_uses_use_chat_slot_false(self):
        with patch.object(
            window_toc,
            "get_sentinel_config",
            return_value={"ready": True, "provider": "codex", "model": "gpt-5.6-luna"},
        ), patch.object(window_toc, "SETTINGS", {}), patch(
            "ai_providers.call_codex_sentinel",
            AsyncMock(return_value='{"ok": true}'),
        ) as mock_codex:
            out = await window_toc._call_toc_model("测试提示")

        self.assertEqual(out, '{"ok": true}')
        mock_codex.assert_awaited_once()
        self.assertIs(mock_codex.await_args.kwargs.get("use_chat_slot"), False)

    async def test_delete_cleanup_and_jump_fallback(self):
        await _seed_private_messages("conv-del", 10, start_ts=1000.0, step=10.0)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES ('cd1', 'private', 'conv-del', 1, 0, '', '测试章', '摘要', 'conv-del_m1', 'conv-del_m4', 1010.0, 1040.0, 4, '2026-11-19', 0, 1, 'active', 2000.0, 2000.0)"
            )
            await db.commit()

        # 删掉第 1 条消息 -> 章节应更新起点到 conv-del_m2 且 jump 能落到 m2
        async with database.get_db() as db:
            await db.execute("DELETE FROM messages WHERE id='conv-del_m1'")
            await db.commit()
        await window_toc.on_messages_deleted("private", "conv-del", ["conv-del_m1"])
        jump = await window_toc.resolve_jump_target("cd1")
        self.assertTrue(jump["ok"])
        self.assertEqual(jump["msg_id"], "conv-del_m2")

        # 删光剩下消息 -> 章节自动删除
        async with database.get_db() as db:
            await db.execute("DELETE FROM messages WHERE id IN ('conv-del_m2', 'conv-del_m3', 'conv-del_m4')")
            await db.commit()
        await window_toc.on_messages_deleted("private", "conv-del", ["conv-del_m2", "conv-del_m3", "conv-del_m4"])
        payload = await window_toc.get_scope_toc_payload("private", "conv-del")
        self.assertEqual(payload["chapters"], [])

    async def test_opt_in_backfill_and_cancellation(self):
        await _seed_private_messages("conv-bf", 60, start_ts=1000.0, step=10.0)
        # 初始化后前 30 条未编目
        await window_toc.get_scope_toc_payload("private", "conv-bf", keep_recent=30)

        call_count = 0

        async def fake_compress(batch, *, prev_chapter=None, model_key=""):
            nonlocal call_count
            call_count += 1
            self.assertEqual(model_key, "官Gem3.8flash")
            return None, [{
                "start_idx": 1,
                "end_idx": len(batch),
                "title": f"历史章节{call_count}",
                "summary": "历史补全摘要。",
            }]

        orig_notify = window_toc.notify_toc_updated

        async def stop_after_first_commit(st, sid):
            await orig_notify(st, sid)
            if st == "private" and sid == "conv-bf" and call_count >= 1:
                await window_toc.stop_backfill("private", "conv-bf")

        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=fake_compress), \
             patch.object(window_toc, "notify_toc_updated", side_effect=stop_after_first_commit):
            res = await window_toc.start_backfill(
                "private",
                "conv-bf",
                model_key="官Gem3.8flash",
                range_mode="last_100",
                step_delay=0.0,
            )
            self.assertTrue(res["ok"])
            task = window_toc._backfill_tasks.get(("private", "conv-bf"))
            if task:
                await task

        payload = await window_toc.get_scope_toc_payload("private", "conv-bf", keep_recent=30)
        self.assertEqual(call_count, 1)
        self.assertEqual(len(payload["chapters"]), 1)
        self.assertEqual(payload["unindexed_older_count"], 35)

    async def test_fastapi_routes_crud_jump_and_non_loopback_lan(self):
        await _seed_private_messages("conv-api", 15, start_ts=1000.0)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES "
                "('api_c1', 'private', 'conv-api', 1, 0, '', '第一章', '第一摘要', 'conv-api_m1', 'conv-api_m3', 1010.0, 1030.0, 1, 3, 3, '2026-11-19', 0, 1, 'active', 2000.0, 2000.0),"
                "('api_c2', 'private', 'conv-api', 2, 0, '', '第二章', '第二摘要', 'conv-api_m4', 'conv-api_m6', 1040.0, 1060.0, 4, 6, 3, '2026-11-19', 0, 1, 'active', 2000.0, 2000.0)"
            )
            await db.commit()

        app = FastAPI()
        app.include_router(window_toc_routes.router)
        transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 51234))
        headers = {"Origin": "http://192.168.1.10:8080"}
        async with httpx.AsyncClient(transport=transport, base_url="http://192.168.1.10:8080", headers=headers) as client:
            r1 = await client.get("/api/window-toc", params={"scope_type": "private", "scope_id": "conv-api", "context_limit": 300})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(len(r1.json()["chapters"]), 2)
            self.assertEqual(r1.json()["state"]["keep_recent"], 300)

            original = next(ch for ch in r1.json()["chapters"] if ch["id"] == "api_c1")
            r2 = await client.patch("/api/window-toc/chapters/api_c1", json={
                "title": "修改后", "expected_version": original["edit_version"],
            })
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json()["chapter"]["title"], "修改后")
            for old_changes in ({"title": "旧弹窗标题"}, {"summary": "旧弹窗摘要"}):
                stale = await client.patch("/api/window-toc/chapters/api_c1", json={
                    **old_changes, "expected_version": original["edit_version"],
                })
                self.assertEqual(stale.status_code, 409)

            r3 = await client.get("/api/window-toc/chapters/api_c1/jump")
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.json()["msg_id"], "conv-api_m1")

            versions = {ch["id"]: ch["edit_version"] for ch in r1.json()["chapters"]}
            merge_body = {
                "scope_type": "private",
                "scope_id": "conv-api",
                "chapter_ids": ["api_c1", "api_c2"],
                "mode": "manual",
                "title": "路由合并章",
                "summary": "路由合并摘要",
                "expected_versions": versions,
            }
            conflict = await client.post("/api/window-toc/merge", json=merge_body)
            self.assertEqual(conflict.status_code, 409)
            versions["api_c1"] = r2.json()["chapter"]["edit_version"]
            r4 = await client.post("/api/window-toc/merge", json=merge_body)
            self.assertEqual(r4.status_code, 200)
            merged_id = r4.json()["chapter"]["id"]

            r5 = await client.get("/api/window-toc/backfill/models")
            self.assertEqual(r5.status_code, 200)
            self.assertTrue(len(r5.json()["models"]) > 0)

            r6 = await client.delete(f"/api/window-toc/chapters/{merged_id}")
            self.assertEqual(r6.status_code, 200)

    async def test_stale_snapshot_discarded_when_scope_or_messages_mutated_mid_call(self):
        # 1) 增量等模型期间整个窗口被删除 -> 不留孤儿章节或状态
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES ('conv-race-del', '删除竞态', 'test-model', 1000.0, 1000.0)"
            )
            await window_toc.ensure_scope_initialized(db, "private", "conv-race-del", keep_recent=10, msgs=[])
            await db.commit()
        await _seed_private_messages("conv-race-del", 35, start_ts=1000.0)

        async def compress_and_delete_scope(batch, *, prev_chapter=None, model_key=""):
            async with database.get_db() as db:
                await db.execute("DELETE FROM messages WHERE conv_id='conv-race-del'")
                await db.execute("DELETE FROM conversations WHERE id='conv-race-del'")
                await db.commit()
            await window_toc.delete_scope("private", "conv-race-del")
            return None, [{"start_idx": 1, "end_idx": len(batch), "title": "过期章节", "summary": "不应该落盘。"}]

        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=compress_and_delete_scope):
            res_del = await window_toc.process_scope_incremental("private", "conv-race-del", keep_recent=10)
        self.assertEqual(res_del.get("skipped"), "stale_snapshot")
        async with database.get_db() as db:
            cnt_ch = (await (await db.execute("SELECT COUNT(*) FROM window_toc_chapters WHERE scope_id='conv-race-del'")).fetchone())[0]
            cnt_st = (await (await db.execute("SELECT COUNT(*) FROM window_toc_state WHERE scope_id='conv-race-del'")).fetchone())[0]
        self.assertEqual(cnt_ch, 0)
        self.assertEqual(cnt_st, 0)

        # 2) 增量等模型期间批次原文被删改 -> 提交阶段丢弃过期结果，游标不前移
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES ('conv-race-edit', '改删竞态', 'test-model', 1000.0, 1000.0)"
            )
            await window_toc.ensure_scope_initialized(db, "private", "conv-race-edit", keep_recent=10, msgs=[])
            await db.commit()
        await _seed_private_messages("conv-race-edit", 35, start_ts=1000.0)

        async def compress_and_mutate_batch(batch, *, prev_chapter=None, model_key=""):
            async with database.get_db() as db:
                await db.execute("UPDATE messages SET content='中途被改写的正文' WHERE id='conv-race-edit_m3'")
                await db.commit()
            return None, [{"start_idx": 1, "end_idx": len(batch), "title": "过期原文", "summary": "未体现最新修改。"}]

        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=compress_and_mutate_batch):
            res_mut = await window_toc.process_scope_incremental("private", "conv-race-edit", keep_recent=10)
        self.assertEqual(res_mut.get("skipped"), "stale_snapshot")
        payload_mut = await window_toc.get_scope_toc_payload("private", "conv-race-edit", keep_recent=10)
        self.assertEqual(payload_mut["chapters"], [])
        self.assertEqual(payload_mut["state"]["anchor_msg_id"], "")

        # 3) 手动补全等待模型期间，该批次上一条（将变成新 init_floor）被删除 -> 重试并以最新存活消息更新 init_floor
        await _seed_private_messages("conv-bf-race", 35, start_ts=1000.0)
        await window_toc.get_scope_toc_payload("private", "conv-bf-race", keep_recent=30)
        seen_calls = 0

        async def fake_bf_race(batch, *, prev_chapter=None, model_key=""):
            nonlocal seen_calls
            seen_calls += 1
            if seen_calls == 1:
                # 删掉第 10 条（紧挨批前、原计划作 init_floor）及批内一条消息
                async with database.get_db() as db:
                    await db.execute("DELETE FROM messages WHERE id IN ('conv-bf-race_m10', 'conv-bf-race_m12')")
                    await db.commit()
                await window_toc.on_messages_deleted("private", "conv-bf-race", ["conv-bf-race_m10", "conv-bf-race_m12"])
            return None, [{"start_idx": 1, "end_idx": len(batch), "title": f"补全章{seen_calls}", "summary": "实时一致性补全。"}]

        orig_notify_race = window_toc.notify_toc_updated

        async def stop_after_second_commit(st, sid):
            await orig_notify_race(st, sid)
            if st == "private" and sid == "conv-bf-race" and seen_calls >= 2:
                # 第二轮提交后 init_floor 精确落到 m8，随后停止下一批便于断言中间游标
                await window_toc.stop_backfill("private", "conv-bf-race")

        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=fake_bf_race), \
             patch.object(window_toc, "notify_toc_updated", side_effect=stop_after_second_commit):
            await window_toc.start_backfill(
                "private",
                "conv-bf-race",
                model_key="官Gem3.8flash",
                range_mode="last_100",
                step_delay=0.0,
            )
            task = window_toc._backfill_tasks.get(("private", "conv-bf-race"))
            if task:
                await task

        payload_bf = await window_toc.get_scope_toc_payload("private", "conv-bf-race", keep_recent=30)
        self.assertEqual(seen_calls, 2)
        self.assertEqual(payload_bf["state"]["init_floor_msg_id"], "conv-bf-race_m8")
        self.assertEqual(payload_bf["chapters"][-1]["title"], "补全章2")

    async def test_edit_and_edit_resend_invalidate_chapters_and_dissolve_volumes(self):
        await _seed_chatroom_messages("room-stale", 40, start_ts=1000.0, step=10.0)
        async with database.get_db() as db:
            for idx in range(25):
                no = idx + 1
                mid = f"room-stale_cm{no}"
                ts = 1000.0 + no * 10
                await db.execute(
                    "INSERT INTO window_toc_chapters "
                    "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                    "VALUES (?, 'chatroom', 'room-stale', ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 1, '2026-11-19', 0, 1, 'active', 2000.0, 2000.0)",
                    (f"sc_{no}", no, f"话题_{no:02d}", f"旧摘要_{no:02d}", mid, mid, ts, ts, no, no),
                )
            await db.commit()

        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value='{"title":"前期阶段总览","summary":"包含旧摘要_01。"}')):
            vol_id = await window_toc.maybe_rollup_volumes("chatroom", "room-stale")
        self.assertIsNotNone(vol_id)

        # 1) 改写总览子章 sc_1 的原话 -> sc_1 变 stale，且父阶段总览被立即解散
        async with database.get_db() as db:
            await db.execute("UPDATE chatroom_messages SET content='改写后的新表达1' WHERE id='room-stale_cm1'")
            await db.commit()
        await window_toc.on_messages_changed("chatroom", "room-stale", edited_msg_ids=["room-stale_cm1"])

        payload1 = await window_toc.get_scope_toc_payload("chatroom", "room-stale")
        self.assertEqual(payload1["volumes"], [])
        sc1 = next(c for c in payload1["chapters"] if c["id"] == "sc_1")
        self.assertEqual(sc1["status"], "stale")

        guest_prompt = await window_toc.build_window_toc_prompt_block("chatroom", "room-stale", actor="guest")
        self.assertNotIn("话题_01", guest_prompt)
        self.assertNotIn("旧摘要_01", guest_prompt)
        self.assertNotIn("前期阶段总览", guest_prompt)

        # 2) 改写最近热区章 sc_24 -> 对 Aion 屏蔽；重生成 sc_24 后恢复 active 并重新注入完整摘要
        async with database.get_db() as db:
            await db.execute("UPDATE chatroom_messages SET content='改写后的新表达24' WHERE id='room-stale_cm24'")
            await db.commit()
        await window_toc.on_messages_changed("chatroom", "room-stale", edited_msg_ids=["room-stale_cm24"])
        aion_stale_prompt = await window_toc.build_window_toc_prompt_block("chatroom", "room-stale", actor="aion")
        self.assertNotIn("话题_24", aion_stale_prompt)
        self.assertNotIn("旧摘要_24", aion_stale_prompt)

        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value='{"title":"更新后话题_24","summary":"已基于最新表达重生成。"}')):
            regen = await window_toc.regenerate_chapter("sc_24")
        self.assertEqual(regen["status"], "active")
        aion_prompt = await window_toc.build_window_toc_prompt_block("chatroom", "room-stale", actor="aion")
        self.assertIn("已基于最新表达重生成", aion_prompt)

        # 3) 模拟 edit-resend 更新并重发移动最后一个被编目章节的原话（即使没有被删除的后续消息）
        async with database.get_db() as db:
            await db.execute("UPDATE chatroom_messages SET content='重新发送的内容', created_at=9999.0 WHERE id='room-stale_cm25'")
            await db.commit()
        await window_toc.on_messages_changed(
            "chatroom",
            "room-stale",
            deleted_msg_ids=[],
            edited_msg_ids=["room-stale_cm25"],
            moved_msg_ids=["room-stale_cm25"],
        )
        payload2 = await window_toc.get_scope_toc_payload("chatroom", "room-stale")
        self.assertFalse(any(c["id"] == "sc_25" for c in payload2["chapters"]))

    async def test_stale_reactivation_and_contiguous_merge_guards(self):
        await _seed_chatroom_messages("room-guards", 12, start_ts=1000.0, step=10.0)
        async with database.get_db() as db:
            for idx in range(4):
                no = idx + 1
                mid = f"room-guards_cm{no}"
                ts = 1000.0 + no * 10
                await db.execute(
                    "INSERT INTO window_toc_chapters "
                    "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                    "VALUES (?, 'chatroom', 'room-guards', ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 1, '2026-11-19', 0, 1, 'active', 2000.0, 2000.0)",
                    (f"gd_{no}", no, f"章{no}", f"旧摘要{no}", mid, mid, ts, ts, no, no),
                )
            await db.commit()

        # 1) 非相邻章节（第1、3章）不允许合并
        with self.assertRaises(ValueError):
            await window_toc.merge_chapters("chatroom", "room-guards", ["gd_1", "gd_3"], mode="ai")
        with self.assertRaises(ValueError):
            await window_toc.merge_chapters(
                "chatroom", "room-guards", ["gd_1", "gd_3"], mode="manual", title="跳章", summary="不允许"
            )

        # 2) 原话变动变成 stale 后：只改标题或提交未改动的旧摘要均保持 stale；必须修改摘要才恢复 active
        async with database.get_db() as db:
            await db.execute("UPDATE chatroom_messages SET content='原话已编辑1' WHERE id='room-guards_cm1'")
            await db.commit()
        await window_toc.on_messages_changed("chatroom", "room-guards", edited_msg_ids=["room-guards_cm1"])

        after_title = await window_toc.update_chapter("gd_1", title="只改标题")
        self.assertEqual(after_title["status"], "stale")
        after_same_sum = await window_toc.update_chapter("gd_1", summary="旧摘要1")
        self.assertEqual(after_same_sum["status"], "stale")

        # 含 stale 章时：AI 合并拒绝且不调模型；手写合并省略摘要也拒绝；亲手填新摘要才成功恢复 active
        ai_mock = AsyncMock(return_value='{"title":"不该被调用","summary":"不该"}')
        with patch.object(window_toc, "_call_toc_model", ai_mock):
            with self.assertRaises(ValueError):
                await window_toc.merge_chapters("chatroom", "room-guards", ["gd_1", "gd_2"], mode="ai")
        ai_mock.assert_not_awaited()

        with self.assertRaises(ValueError):
            await window_toc.merge_chapters(
                "chatroom", "room-guards", ["gd_1", "gd_2"], mode="manual", title="手写无摘要", summary=""
            )

        merged_fixed = await window_toc.merge_chapters(
            "chatroom", "room-guards", ["gd_1", "gd_2"], mode="manual", title="重撰相邻章", summary="重写的新合并摘要。"
        )
        self.assertEqual(merged_fixed["status"], "active")
        self.assertEqual(merged_fixed["msg_count"], 2)

    async def test_atomic_route_invalidation_file_replace_and_image_retry(self):
        # 1) 真实 PUT /api/messages/{id} 与 process_scope_incremental 并发：编辑与章节失效原子提交，不漏旧摘要
        conv_id = "conv-atomic-rt"
        await _seed_private_messages(conv_id, 25, start_ts=1000.0)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_state (scope_type, scope_id, enabled, keep_recent, anchor_ts, anchor_msg_id, anchor_rowid, init_floor_ts, init_floor_msg_id, init_floor_rowid, initialized, updated_at) "
                "VALUES ('private', ?, 1, 10, 1100.0, ?, 10, 0, '', 0, 1, 1000.0)",
                (conv_id, f"{conv_id}_m10"),
            )
            await db.execute(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES ('rt_c1', 'private', ?, 1, 0, '', '前10条', '老摘要1', ?, ?, 1010.0, 1100.0, 1, 10, 10, '2026-11-19', 0, 1, 'active', 2000.0, 2000.0)",
                (conv_id, f"{conv_id}_m1", f"{conv_id}_m10"),
            )
            await db.commit()

        config.CHATS_DIR.mkdir(parents=True, exist_ok=True)
        app = FastAPI()
        app.include_router(chat_routes.router)
        app.include_router(files_routes.router)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
            async def slow_model_then_route_edit(batch, *, prev_chapter=None, model_key=""):
                r_edit = await client.put(f"/api/messages/{conv_id}_m12", json={"content": "模型等待期间被真实路由改写"})
                self.assertEqual(r_edit.status_code, 200)
                return None, [{"start_idx": 1, "end_idx": len(batch), "title": "过期批次", "summary": "不应该写盘。"}]

            with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=slow_model_then_route_edit):
                res_inc = await window_toc.process_scope_incremental("private", conv_id, keep_recent=10, force=True)
            self.assertEqual(res_inc.get("skipped"), "stale_snapshot")

            # 通过真实 PUT /api/messages/{id} 改 rt_c1 里的消息 -> 同事务立刻变 stale
            r_put_c1 = await client.put(f"/api/messages/{conv_id}_m5", json={"content": "改写老章正文"})
            self.assertEqual(r_put_c1.status_code, 200)
            payload_c1 = await window_toc.get_scope_toc_payload("private", conv_id, keep_recent=10)
            rt1 = next(c for c in payload_c1["chapters"] if c["id"] == "rt_c1")
            self.assertEqual(rt1["status"], "stale")

            # 2) 通过真实 PUT /api/files/{conv_id} 整窗替换聊天文件 -> 旧章节清空且游标落到新末条
            new_md = (
                f"# 替换后对话\n> 模型: test-model\n> ID: {conv_id}\n\n"
                "### 你 · 2026-11-19 10:00:00\n新第一句\n\n"
                "### AI · 2026-11-19 10:01:00\n新第二句\n"
            )
            r_file = await client.put(f"/api/files/{conv_id}", json={"content": new_md})
            self.assertEqual(r_file.status_code, 200)
            payload_file = await window_toc.get_scope_toc_payload("private", conv_id, keep_recent=10)
            self.assertEqual(payload_file["chapters"], [])
            self.assertEqual(payload_file["overflow_count"], 0)
            self.assertEqual(payload_file["unindexed_older_count"], 2)

        # 3) 聊天室图片重试开始、完成写回、启动恢复 -> 对应章节均同事务失效为 stale
        await _seed_chatroom_messages("room-img-rt", 4, start_ts=2000.0)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES ('img_c1', 'chatroom', 'room-img-rt', 1, 0, '', '图片原章', '生图失败时的摘要', 'room-img-rt_cm1', 'room-img-rt_cm2', 2010.0, 2020.0, 1, 2, 2, '2026-11-19', 0, 1, 'active', 2100.0, 2100.0)"
            )
            await db.execute(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES ('img_c2', 'chatroom', 'room-img-rt', 2, 0, '', '重启恢复章', '重试中断前旧摘要', 'room-img-rt_cm3', 'room-img-rt_cm4', 2030.0, 2040.0, 3, 4, 2, '2026-11-19', 0, 1, 'active', 2100.0, 2100.0)"
            )
            await db.execute(
                "UPDATE chatroom_messages SET attachments=? WHERE id='room-img-rt_cm2'",
                (json.dumps([{"type": "chatroom_image_retry", "running": False, "attempt": 0}]),),
            )
            await db.execute(
                "INSERT INTO chatroom_image_retries (message_id, snapshot) VALUES ('room-img-rt_cm2', ?)",
                (b"fake-zip-start",),
            )
            await db.execute(
                "UPDATE chatroom_messages SET attachments=? WHERE id='room-img-rt_cm4'",
                (json.dumps([{"type": "chatroom_image_retry", "running": True, "attempt": 1}]),),
            )
            await db.execute(
                "INSERT INTO chatroom_image_retries (message_id, snapshot) VALUES ('room-img-rt_cm4', ?)",
                (b"fake-zip-recover",),
            )
            await db.commit()

        # 3a) 点击重试开始即失效 img_c1
        cr_app = FastAPI()
        cr_app.include_router(chatroom_routes.router)
        with patch("capabilities.is_capability_enabled", return_value=True), \
             patch.object(chatroom_routes, "_run_image_retry", AsyncMock()) as run_retry:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=cr_app), base_url="http://127.0.0.1:8080") as client:
                r_start = await client.post(
                    "/api/chatroom/rooms/room-img-rt/messages/room-img-rt_cm2/retry-image",
                    json={"attempt": 0},
                )
        self.assertEqual(r_start.status_code, 202)
        # 点击时“正在重新生成”与补读事件同一事务登记，后台任务拿到的是这条事件。
        running = run_retry.call_args.args[0]
        self.assertEqual((running["type"], running["data"]["id"]), ("chatroom_msg_updated", "room-img-rt_cm2"))
        self.assertIsInstance(running["sync_seq"], int)
        payload_start = await window_toc.get_scope_toc_payload("chatroom", "room-img-rt")
        self.assertEqual(next(c for c in payload_start["chapters"] if c["id"] == "img_c1")["status"], "stale")

        # 3b) 完成写回失效（重新激活 img_c1 后测完成回调）
        async with database.get_db() as db:
            await db.execute("UPDATE window_toc_chapters SET status='active' WHERE id='img_c1'")
            await db.commit()
        with patch.object(chatroom_routes.image_retry, "generate", AsyncMock(return_value="retry_ok.png")):
            await chatroom_routes._run_image_retry(running, 1, {"prompt": "画一只猫"})
        payload_img = await window_toc.get_scope_toc_payload("chatroom", "room-img-rt")
        img_c1 = next(c for c in payload_img["chapters"] if c["id"] == "img_c1")
        self.assertEqual(img_c1["status"], "stale")

        # 3c) 服务启动恢复中断重试 -> img_c2 同事务失效为 stale
        async with database.get_db() as db:
            await chatroom_routes.image_retry.init_storage(db)
            await db.commit()
            cm4_content = (await (await db.execute(
                "SELECT content FROM chatroom_messages WHERE id='room-img-rt_cm4'"
            )).fetchone())[0]
        self.assertEqual(cm4_content, "上次重试已中断")
        payload_rec = await window_toc.get_scope_toc_payload("chatroom", "room-img-rt")
        self.assertEqual(next(c for c in payload_rec["chapters"] if c["id"] == "img_c2")["status"], "stale")

    async def test_archive_backfill_and_pause_stop_keep_recent_guards(self):
        # 1) 倒序原档拒绝 last_7d，last_100 -> all 连续按 rowid 补全且不漏空洞
        conv_arch = "conv_lan_ordered_raw_bf1"
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?, '原档补全', 'test-model', 1000.0, 1000.0)",
                (conv_arch,),
            )
            for i in range(1, 36):
                # 前 20 条时间戳很老，中间穿插几条新时间戳，验证按条数/全量均严格按 rowid 无空洞推进
                ts = 500.0 + i if i <= 20 else 9999999999.0 - i * 10
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
                    (f"{conv_arch}_m{i}", conv_arch, f"原档{i}", ts),
                )
            await db.commit()

        await window_toc.get_scope_toc_payload("private", conv_arch, keep_recent=80)
        with self.assertRaises(ValueError):
            await window_toc.start_backfill("private", conv_arch, model_key="官Gem3.8flash", range_mode="last_7d", step_delay=0.0)

        seen_batches = []
        async def fake_arch_bf(batch, *, prev_chapter=None, model_key=""):
            seen_batches.append([m["id"] for m in batch])
            return None, [{"start_idx": 1, "end_idx": len(batch), "title": f"段{len(seen_batches)}", "summary": "顺序补全。"}]

        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=fake_arch_bf):
            await window_toc.start_backfill("private", conv_arch, model_key="官Gem3.8flash", range_mode="all", step_delay=0.0)
            task = window_toc._backfill_tasks.get(("private", conv_arch))
            if task:
                await task

        payload_arch = await window_toc.get_scope_toc_payload("private", conv_arch, keep_recent=80)
        self.assertTrue(payload_arch["archive_order"])
        self.assertEqual(payload_arch["unindexed_older_count"], 0)
        flattened = [mid for b in seen_batches for mid in b]
        self.assertEqual(len(flattened), 35)
        self.assertEqual(set(flattened), {f"{conv_arch}_m{i}" for i in range(1, 36)})
        # 补全绝不能把已保存的 keep_recent=80 改回默认 30
        async with database.get_db() as db:
            st = await window_toc._read_state_row(db, "private", conv_arch)
        self.assertEqual(int(st["keep_recent"]), 80)

        # 2) 等模型期间暂停开关 -> 不提交并保持原游标；取消补全 -> 本批不写入；调大 keep_recent -> 作废当前批
        conv_pause = "conv-pause-guard"
        await _seed_private_messages(conv_pause, 30, start_ts=1000.0)
        async with database.get_db() as db:
            await window_toc.ensure_scope_initialized(db, "private", conv_pause, keep_recent=10, msgs=[])
            await db.commit()

        async def pause_mid_call(batch, *, prev_chapter=None, model_key=""):
            await window_toc.set_scope_enabled("private", conv_pause, False)
            return None, [{"start_idx": 1, "end_idx": len(batch), "title": "暂停不应落盘", "summary": "应被跳过。"}]

        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=pause_mid_call):
            res_p = await window_toc.process_scope_incremental("private", conv_pause, keep_recent=10, force=False)
        self.assertEqual(res_p.get("skipped"), "disabled")

        conv_keep_up = "conv-keep-up-guard"
        await _seed_private_messages(conv_keep_up, 30, start_ts=1000.0)
        async with database.get_db() as db:
            await window_toc.ensure_scope_initialized(db, "private", conv_keep_up, keep_recent=10, msgs=[])
            await db.commit()

        async def raise_keep_recent_mid_call(batch, *, prev_chapter=None, model_key=""):
            await window_toc.get_scope_toc_payload("private", conv_keep_up, keep_recent=25)
            return None, [{"start_idx": 1, "end_idx": len(batch), "title": "缩窗不应落盘", "summary": "保留条数已提高。"}]

        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=raise_keep_recent_mid_call):
            res_k = await window_toc.process_scope_incremental("private", conv_keep_up, keep_recent=10, force=False)
        self.assertEqual(res_k.get("skipped"), "stale_snapshot")
        payload_keep_up = await window_toc.get_scope_toc_payload("private", conv_keep_up, keep_recent=25)
        self.assertEqual(payload_keep_up["chapters"], [])

        conv_stop_bf = "conv-stop-bf-guard"
        await _seed_private_messages(conv_stop_bf, 30, start_ts=1000.0)
        await window_toc.get_scope_toc_payload("private", conv_stop_bf, keep_recent=30)

        async def stop_mid_backfill(batch, *, prev_chapter=None, model_key=""):
            await window_toc.stop_backfill("private", conv_stop_bf)
            return None, [{"start_idx": 1, "end_idx": len(batch), "title": "停止不应落盘", "summary": "应被放弃。"}]

        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=stop_mid_backfill):
            await window_toc.start_backfill("private", conv_stop_bf, model_key="官Gem3.8flash", range_mode="last_100", step_delay=0.0)
            task2 = window_toc._backfill_tasks.get(("private", conv_stop_bf))
            if task2:
                await task2
        payload_after_stop = await window_toc.get_scope_toc_payload("private", conv_stop_bf, keep_recent=30)
        self.assertEqual(payload_after_stop["chapters"], [])
        self.assertEqual(payload_after_stop["unindexed_older_count"], 30)

    async def test_archive_conv_uses_rowid_order_and_jump_fallback(self):
        conv_id = "conv_lan_ordered_raw_arch1"
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?, '原档窗口', 'test-model', 1000.0, 1000.0)",
                (conv_id,),
            )
            await window_toc.ensure_scope_initialized(db, "private", conv_id, keep_recent=10, msgs=[])
            # 故意插入时间戳严格倒序（越靠前时间戳越大）的 35 条消息
            for i in range(1, 36):
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
                    (f"{conv_id}_m{i}", conv_id, f"原档第{i}条", 10000.0 - i * 100),
                )
            await db.commit()

        resp = json.dumps({
            "append_previous": None,
            "chapters": [{"start_idx": 1, "end_idx": 25, "title": "原档开篇", "summary": "按页面 rowid 正序整理。"}],
        }, ensure_ascii=False)
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value=resp)):
            res = await window_toc.process_scope_incremental("private", conv_id, keep_recent=10)
        self.assertTrue(res["ok"])
        payload = await window_toc.get_scope_toc_payload("private", conv_id, keep_recent=10)
        ch = payload["chapters"][0]
        self.assertEqual(ch["start_msg_id"], f"{conv_id}_m1")
        self.assertEqual(ch["end_msg_id"], f"{conv_id}_m25")
        self.assertEqual(ch["start_rowid"], 1)
        self.assertEqual(ch["end_rowid"], 25)

        # 删掉前 5 条后，跳转兜底按 rowid 取段内第一条 m6（若按时间会误落到更晚 rowid）
        async with database.get_db() as db:
            for i in range(1, 6):
                await db.execute("DELETE FROM messages WHERE id=?", (f"{conv_id}_m{i}",))
            await db.commit()
        await window_toc.on_messages_deleted("private", conv_id, [f"{conv_id}_m{i}" for i in range(1, 6)])
        jump = await window_toc.resolve_jump_target(ch["id"])
        self.assertEqual(jump["msg_id"], f"{conv_id}_m6")

        # 整章 1..25 都被手工清空时（保留一个残留章节行测试最近邻回退），应按 rowid 找 m26 而不是时间戳相近的末尾
        async with database.get_db() as db:
            for i in range(6, 26):
                await db.execute("DELETE FROM messages WHERE id=?", (f"{conv_id}_m{i}",))
            await db.commit()
        jump_after = await window_toc.resolve_jump_target(ch["id"])
        self.assertEqual(jump_after["msg_id"], f"{conv_id}_m26")

    async def test_same_second_boundary_delete_does_not_bleed_or_skip_cursor(self):
        conv_id = "conv-same-sec"
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?, '同秒边界', 'test-model', 1000.0, 1000.0)",
                (conv_id,),
            )
            for i in range(1, 7):
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, 'user', ?, 1000.0)",
                    (f"{conv_id}_m{i}", conv_id, f"同秒消息{i}"),
                )
            await db.execute(
                "INSERT INTO window_toc_state (scope_type, scope_id, enabled, keep_recent, anchor_ts, anchor_msg_id, anchor_rowid, init_floor_ts, init_floor_msg_id, init_floor_rowid, initialized, updated_at) "
                "VALUES ('private', ?, 1, 1, 1000.0, ?, 4, 0, '', 0, 1, 1000.0)",
                (conv_id, f"{conv_id}_m4"),
            )
            await db.execute(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) VALUES "
                "('ss_1', 'private', ?, 1, 0, '', '同秒第一章', '摘要一', ?, ?, 1000.0, 1000.0, 1, 2, 2, '2026-11-19', 0, 1, 'active', 2000.0, 2000.0),"
                "('ss_2', 'private', ?, 2, 0, '', '同秒第二章', '摘要二', ?, ?, 1000.0, 1000.0, 3, 4, 2, '2026-11-19', 0, 1, 'active', 2000.0, 2000.0)",
                (conv_id, f"{conv_id}_m1", f"{conv_id}_m2", conv_id, f"{conv_id}_m3", f"{conv_id}_m4"),
            )
            await db.commit()

        # 删掉 ss_1 终点 m2 和 ss_2 终点/游标 m4
        async with database.get_db() as db:
            await db.execute("DELETE FROM messages WHERE id IN (?, ?)", (f"{conv_id}_m2", f"{conv_id}_m4"))
            await db.commit()
        await window_toc.on_messages_deleted("private", conv_id, [f"{conv_id}_m2", f"{conv_id}_m4"])

        payload = await window_toc.get_scope_toc_payload("private", conv_id, keep_recent=1)
        ss1 = next(c for c in payload["chapters"] if c["id"] == "ss_1")
        ss2 = next(c for c in payload["chapters"] if c["id"] == "ss_2")
        # ss_1 绝不能吞并同秒的 m3，ss_2 也不会跨越 m3
        self.assertEqual(ss1["start_msg_id"], f"{conv_id}_m1")
        self.assertEqual(ss1["end_msg_id"], f"{conv_id}_m1")
        self.assertEqual(ss1["msg_count"], 1)
        self.assertEqual(ss2["start_msg_id"], f"{conv_id}_m3")
        self.assertEqual(ss2["end_msg_id"], f"{conv_id}_m3")
        self.assertEqual(ss2["msg_count"], 1)
        # 游标精确回退到 m3，同秒后续 m5/m6 仍在待处理窗口中不丢失
        self.assertEqual(payload["state"]["anchor_msg_id"], f"{conv_id}_m3")
        self.assertEqual(payload["overflow_count"], 1)

    async def test_merged_background_block_chronological_dedupe_and_partial_overlap(self):
        room_id = "room-merge-tl"
        await _seed_chatroom_messages(room_id, 6, start_ts=datetime(2026, 11, 18, 8, 0).timestamp(), step=60.0)
        ts_0810 = datetime(2026, 11, 18, 8, 10).timestamp()
        ts_0820 = datetime(2026, 11, 18, 8, 20).timestamp()
        ts_1000 = datetime(2026, 11, 18, 10, 0).timestamp()
        ts_1002 = datetime(2026, 11, 18, 10, 2).timestamp()
        ts_1022 = datetime(2026, 11, 18, 10, 22).timestamp()
        ts_1025 = datetime(2026, 11, 18, 10, 25).timestamp()
        ts_1100 = datetime(2026, 11, 18, 11, 0).timestamp()
        ts_1200 = datetime(2026, 11, 18, 12, 0).timestamp()
        ts_1215 = datetime(2026, 11, 18, 12, 15).timestamp()
        ts_2330 = datetime(2026, 11, 18, 23, 30).timestamp()
        ts_2333 = datetime(2026, 11, 18, 23, 33).timestamp()
        ts_2334 = datetime(2026, 11, 18, 23, 34).timestamp()
        ts_0050_next = datetime(2026, 11, 19, 0, 50).timestamp()

        async with database.get_db() as db:
            await db.executemany(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES (?, 'chatroom', ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 2, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                [
                    ("tl_1", room_id, 1, "晨间问候", "早起煮咖啡和问候。", f"{room_id}_cm1", f"{room_id}_cm1", ts_0810, ts_0820, 1, 1),
                    ("tl_2", room_id, 2, "买菜清单", "被范围记忆完整覆盖的内容。", f"{room_id}_cm2", f"{room_id}_cm2", ts_1000, ts_1025, 2, 2),
                    ("tl_3", room_id, 3, "午饭小插曲", "聊了中午吃什么。", f"{room_id}_cm3", f"{room_id}_cm3", ts_1200, ts_1215, 3, 3),
                    ("tl_4", room_id, 4, "图标初稿", "已被单点记忆覆盖的短章。", f"{room_id}_cm4", f"{room_id}_cm4", ts_2330, ts_2334, 4, 4),
                    ("tl_5", room_id, 5, "跨夜聊书页", "先看图标又讨论书页按钮命名。", f"{room_id}_cm5", f"{room_id}_cm5", ts_2333, ts_0050_next, 5, 5),
                ],
            )
            await db.commit()

        # 刻意按倒序传入 surfaced_memories
        surfaced = [
            {"id": "m_pt", "content": "2026-11-18，展示心树新图标。", "source_conv": f"chatroom:{room_id}", "source_start_ts": ts_2333, "source_end_ts": ts_2333, "unresolved": False},
            {"id": "m_unres", "content": "2026-11-18，约定周末去植物园。", "source_conv": f"chatroom:{room_id}", "source_start_ts": ts_1100, "source_end_ts": ts_1100, "unresolved": True},
            {"id": "m_range", "content": "2026-11-18，核对了买菜和采买清单。", "source_conv": f"chatroom:{room_id}", "source_start_ts": ts_1002, "source_end_ts": ts_1022, "unresolved": False},
        ]

        block = await window_toc.build_merged_background_block(
            "chatroom",
            room_id,
            actor="aion",
            surfaced_memories=surfaced,
            recalled_memories=[],
            timeline_messages=[],
        )

        self.assertTrue(block.startswith("[背景记忆]\n"))
        self.assertNotIn("（本窗前情）", block)
        self.assertNotIn("（记忆）", block)
        self.assertNotIn("2026-11-18，", block)

        # 已被记忆完整覆盖的短章（tl_2、tl_4）连标题也不再重复出现
        self.assertNotIn("买菜清单", block)
        self.assertNotIn("图标初稿", block)

        # 跨夜半重叠章节保留后半段脉络
        self.assertIn("跨夜聊书页：先看图标又讨论书页按钮命名。", block)

        # 未决置顶 + 其余记忆与未覆盖目录按时间严格正序排列
        idx_pinned = block.index("📌 [2026-11-18 11:00] 约定周末去植物园。（还没做/还没去）")
        idx_0810 = block.index("- [2026-11-18 08:10-08:20] 晨间问候")
        idx_1002 = block.index("- [2026-11-18 10:02-10:22] 核对了买菜和采买清单。")
        idx_1200 = block.index("- [2026-11-18 12:00-12:15] 午饭小插曲")
        idx_2333_mem = block.index("- [2026-11-18 23:33] 展示心树新图标。")
        idx_2333_toc = block.index("- [2026-11-18 23:33 至 2026-11-19 00:50] 跨夜聊书页")
        self.assertLess(idx_pinned, idx_0810)
        self.assertLess(idx_0810, idx_1002)
        self.assertLess(idx_1002, idx_1200)
        self.assertLess(idx_1200, idx_2333_mem)
        self.assertLess(idx_2333_mem, idx_2333_toc)

    async def test_source_aware_dedupe_gaps_and_record_time_merge(self):
        room_id = "room-src-dedupe"
        t0 = datetime(2026, 11, 18, 9, 0).timestamp()
        await _seed_chatroom_messages(room_id, 5, start_ts=t0, step=60.0)
        async with database.get_db() as db:
            await db.executemany(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES (?, 'chatroom', ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 2, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                [
                    ("sd_1", room_id, 1, "跨窗撞车话题", "其他窗口记忆不应该把本窗压掉。", f"{room_id}_cm1", f"{room_id}_cm1", t0, t0 + 600, 1, 1),
                    ("sd_2", room_id, 2, "端点头碰头话题", "只盖住 1 分钟头尾不应整章消失。", f"{room_id}_cm2", f"{room_id}_cm2", t0 + 1200, t0 + 2700, 2, 2),
                    ("sd_3", room_id, 3, "前多后少长章节", "前 35 分钟被盖住但后 25 分钟独立。", f"{room_id}_cm3", f"{room_id}_cm3", t0 + 3000, t0 + 6600, 3, 3),
                ],
            )
            await db.commit()

        rec_created = datetime(2026, 11, 18, 19, 30).timestamp()
        surfaced = [
            # 来自另一个私聊窗口的同期记忆 + 来自其他房间的同期记忆：都不得压掉本房间的 sd_1
            {
                "id": "m_other",
                "content": "2026-11-18，私聊聊别的。",
                "source_conv": "conv-another",
                "source_start_ts": t0,
                "source_end_ts": t0 + 600,
                "unresolved": False,
            },
            # 无来源补记记忆：不压掉本窗章节，保留 [记录 YYYY-MM-DD HH:MM]，且不删除正文开头的事件日期
            {
                "id": "m_rec",
                "content": "2026-11-03 那天下雨出门忘带伞。",
                "source_conv": "chatroom:" + room_id,
                "source_start_ts": 0.0,
                "source_end_ts": 0.0,
                "created_at": rec_created,
                "unresolved": False,
            },
            # 同房来源，只碰到 sd_2 前 1 分钟 + sd_3 前 35 分钟（留下 25 分钟缺口 >= 20 分钟）
            {
                "id": "m_edge",
                "content": "2026-11-18，只盖住端点的记忆。",
                "source_conv": f"chatroom:{room_id}",
                "source_start_ts": t0 + 1200,
                "source_end_ts": t0 + 1260,
                "unresolved": False,
            },
            {
                "id": "m_gap",
                "content": "2026-11-18，盖住前 35 分钟。",
                "source_conv": f"chatroom:{room_id}",
                "source_start_ts": t0 + 3000,
                "source_end_ts": t0 + 5100,
                "unresolved": False,
            },
        ]

        block = await window_toc.build_merged_background_block(
            "chatroom", room_id, actor="aion", surfaced_memories=surfaced, recalled_memories=[], timeline_messages=[],
        )
        self.assertIn("跨窗撞车话题", block)
        self.assertIn("端点头碰头话题", block)
        self.assertIn("前多后少长章节", block)
        self.assertIn("- [记录 2026-11-18 19:30] 2026-11-03 那天下雨出门忘带伞。", block)

        # 长期想法跨度（建于~改于）和周/月阶段汇总卡（compression_stage>=1 / period_kind in week,month）都不得压掉窗口具体章节
        long_span_recalled = [
            {
                "id": "m_destination_only",
                "room_id": room_id,
                "source_start_ts": t0,
                "source_end_ts": t0 + 600,
                "content": "归档房间不是原话来源",
            },
            {
                "id": "th_span",
                "memory_kind": "lumi_thought",
                "content": "长期想法跨了一整天",
                "source_conv": "",
                "source_start_ts": t0 - 600,
                "source_end_ts": t0 + 86400,
            },
            {
                "id": "wk_span",
                "period_kind": "week",
                "compression_stage": 1,
                "content": "本周主线周报汇总",
                "source_conv": f"chatroom:{room_id}",
                "source_start_ts": t0 - 3600,
                "source_end_ts": t0 + 86400,
            },
        ]
        block2 = await window_toc.build_merged_background_block(
            "chatroom", room_id, actor="aion", surfaced_memories=[], recalled_memories=long_span_recalled, timeline_messages=[],
        )
        self.assertIn("跨窗撞车话题", block2)
        self.assertIn("端点头碰头话题", block2)
        self.assertIn("前多后少长章节", block2)

    async def test_surfacing_memories_includes_source_conv(self):
        now_ts = datetime.now().timestamp()
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, keywords, importance, unresolved, source_conv, source_start_ts, source_end_ts, archive_state) "
                "VALUES ('mem_sc_1', '2026-11-19，测试来源窗口字段。', 'daily', ?, '测试', 3, 0, 'conv-src-check', ?, ?, 'active')",
                (now_ts, now_ts - 600.0, now_ts - 300.0),
            )
            await db.commit()

        surfaced, _ = await memory.build_surfacing_memories()
        hit = next((m for m in surfaced if m["id"] == "mem_sc_1"), None)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["source_conv"], "conv-src-check")

    async def test_noncontiguous_raw_gap_merge_append_guards_and_normalized_backfill(self):
        room_id = "room-gap-guard"
        await _seed_chatroom_messages(room_id, 6, start_ts=1000.0, step=60.0)
        async with database.get_db() as db:
            await db.executemany(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES (?, 'chatroom', ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 2, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                [
                    ("gg_1", room_id, 1, "第一章", "前两句", f"{room_id}_cm1", f"{room_id}_cm2", 1060.0, 1120.0, 1, 2),
                    ("gg_2", room_id, 2, "中间章", "中间两句", f"{room_id}_cm3", f"{room_id}_cm4", 1180.0, 1240.0, 3, 4),
                    ("gg_3", room_id, 3, "第三章", "后两句", f"{room_id}_cm5", f"{room_id}_cm6", 1300.0, 1360.0, 5, 6),
                ],
            )
            await db.commit()

        # 删除第 2 章但保留其原话：第 1 章和第 3 章虽在目录数组相邻，因跨过存活原话不得合并
        self.assertTrue(await window_toc.delete_chapter("gg_2"))
        with self.assertRaises(ValueError):
            await window_toc.merge_chapters(
                "chatroom", room_id, ["gg_1", "gg_3"], mode="manual", title="跨洞合并", summary="不应该允许",
            )

        # _can_append_previous：检验相邻原话序号 + 倒序负时间差上限
        all_msgs = [
            {"id": f"{room_id}_cm{i}", "created_at": 1000.0 + i * 60.0}
            for i in range(1, 7)
        ]
        prev = {"id": "gg_1", "status": "active", "parent_id": "", "user_edited": 0, "msg_count": 2, "end_msg_id": f"{room_id}_cm2", "end_ts": 1120.0}
        self.assertTrue(window_toc._can_append_previous(prev, [all_msgs[2]], all_msgs=all_msgs))
        self.assertFalse(window_toc._can_append_previous(prev, [all_msgs[3]], all_msgs=all_msgs))
        self.assertFalse(
            window_toc._can_append_previous(
                prev,
                [{"id": f"{room_id}_cm3", "created_at": 1120.0 - window_toc.PREV_CHAPTER_MAX_GAP_SECONDS - 10}],
                archive_order=True,
            )
        )

        # start_backfill 传入大小写/空白字符 " LAST_100 " 必须归一化并严格截断到 100 条
        conv_bf = "conv-norm-100"
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?, '归一化补全', 'test-model', 1000.0, 1000.0)",
                (conv_bf,),
            )
            for i in range(1, 116):
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
                    (f"{conv_bf}_m{i}", conv_bf, f"消息{i}", 1000.0 + i),
                )
            await db.commit()
        await window_toc.get_scope_toc_payload("private", conv_bf, keep_recent=10)

        seen_bf: list[str] = []

        async def fake_compress(batch, prev_chapter=None, model_key="", all_msgs=None, archive_order=False):
            del prev_chapter, model_key, all_msgs, archive_order
            seen_bf.extend(m["id"] for m in batch)
            return None, [{"start_idx": 1, "end_idx": len(batch), "title": "旧段", "summary": "旧段摘要"}]

        model_key = window_toc.list_backfill_models()[0]["key"]
        with patch.object(window_toc, "_compress_batch_to_chapters", side_effect=fake_compress):
            res = await window_toc.start_backfill("private", conv_bf, model_key=model_key, range_mode=" LAST_100 ", step_delay=0.0)
            self.assertEqual(res.get("range_mode"), "last_100")
            task = window_toc._backfill_tasks[("private", conv_bf)]
            await task
        self.assertEqual(len(seen_bf), 100)

    async def test_strict_scope_provenance_fact_exclusion_and_revision_token(self):
        room_a = "room-prov-a"
        room_b = "room-prov-b"
        t0 = datetime(2026, 11, 18, 10, 0).timestamp()
        await _seed_chatroom_messages(room_a, 2, start_ts=t0, step=60.0)
        await _seed_chatroom_messages(room_b, 2, start_ts=t0, step=60.0)

        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES ('prov_c1', 'chatroom', ?, 1, 0, '', '本房话题', '只有真正本房来源且非阶段卡才覆盖。', ?, ?, ?, ?, 1, 2, 2, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                (room_a, f"{room_a}_cm1", f"{room_a}_cm2", t0 + 60.0, t0 + 120.0),
            )
            await db.commit()

        rev_0 = await window_toc.get_scope_toc_revision("chatroom", room_a)

        # 1) room_id=connor_unified 且无 source_msg_id -> 来源不明，不压本房
        # 2) source_msg_id 指向 room_b -> 外房记忆，不压本房
        # 3) period_kind='fact' 或 compression_batch_id 非空 -> 阶段卡，就算 source_conv 相同也不压具体章
        non_covering = [
            {"id": "m_unknown", "room_id": "connor_unified", "content": "2026-11-18，来源不明。", "source_msg_id": "[]", "source_start_ts": t0, "source_end_ts": t0 + 300},
            {"id": "m_other_room", "room_id": "connor_unified", "content": "2026-11-18，别的房间。", "source_msg_id": json.dumps([f"chatroom:{room_b}_cm1"]), "source_start_ts": t0, "source_end_ts": t0 + 300},
            {"id": "m_fact", "period_kind": "fact", "compression_stage": 0, "source_conv": f"chatroom:{room_a}", "content": "提炼事实卡。", "source_start_ts": t0, "source_end_ts": t0 + 300},
            {"id": "m_batch", "compression_batch_id": "batch_1", "source_conv": f"chatroom:{room_a}", "content": "阶段批次派生卡。", "source_start_ts": t0, "source_end_ts": t0 + 300},
        ]
        block_keep = await window_toc.build_merged_background_block(
            "chatroom", room_a, actor="aion", surfaced_memories=[], recalled_memories=non_covering, timeline_messages=[],
        )
        self.assertIn("本房话题", block_keep)

        # 4) room_id=connor_unified 且 source_msg_id 命中 room_a 消息 -> 确认同房来源，可压掉已被完整覆盖的短章
        same_room_by_msg = [
            {
                "id": "m_hit_a",
                "room_id": "connor_unified",
                "source_msg_id": json.dumps([f"chatroom:{room_a}_cm1"]),
                "content": "2026-11-18，本房那段已经进日常记忆了。",
                "source_start_ts": t0,
                "source_end_ts": t0 + 300,
            }
        ]
        block_drop = await window_toc.build_merged_background_block(
            "chatroom", room_a, actor="aion", surfaced_memories=[], recalled_memories=same_room_by_msg, timeline_messages=[],
        )
        self.assertNotIn("本房话题", block_drop)

        # 修订号随章节编辑变化
        await window_toc.update_chapter("prov_c1", title="改过后的本房话题")
        rev_1 = await window_toc.get_scope_toc_revision("chatroom", room_a)
        self.assertNotEqual(rev_0, rev_1)

    async def test_inject_mode_off_standard_detailed_and_newest_priority_budget(self):
        room_id = "room-mode-check"
        t0 = datetime(2026, 11, 18, 9, 0).timestamp()
        await _seed_chatroom_messages(room_id, 60, start_ts=t0, step=60.0)

        # 写入 18 条相邻且每条约 120 字摘要的章节，测试 1100 字预算与档位行为
        async with database.get_db() as db:
            for idx in range(18):
                msg_no = idx + 1
                await db.execute(
                    "INSERT INTO window_toc_chapters "
                    "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                    "VALUES (?, 'chatroom', ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 1, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                    (
                        f"mc_{msg_no}",
                        room_id,
                        msg_no,
                        f"第{msg_no:02d}轮辩论议题",
                        f"核心观点{msg_no:02d}：" + ("充分论证双方依据与反驳细节。" * 8),
                        f"{room_id}_cm{msg_no}",
                        f"{room_id}_cm{msg_no}",
                        t0 + msg_no * 60.0,
                        t0 + msg_no * 60.0,
                        msg_no,
                        msg_no,
                    ),
                )
            await db.commit()

        # 1) 默认模式为 standard；验证标准模式 1100 字预算优先保住最新 5 条完整摘要，且整体按正序输出
        payload0 = await window_toc.get_scope_toc_payload("chatroom", room_id)
        self.assertEqual(payload0["state"]["inject_mode"], "standard")
        std_block = await window_toc.build_window_toc_prompt_block(
            "chatroom", room_id, actor="aion", timeline_messages=[], covered_memories=[],
        )
        for latest_idx in range(14, 19):
            self.assertIn(f"第{latest_idx:02d}轮辩论议题：核心观点{latest_idx:02d}：", std_block)
        self.assertLess(std_block.index("第14轮辩论议题"), std_block.index("第18轮辩论议题"))

        # 2) PATCH /api/window-toc/state 切换模式不会改动 enabled，非法模式返回 400
        wtoc_app = FastAPI()
        wtoc_app.include_router(window_toc_routes.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wtoc_app), base_url="http://127.0.0.1:8080") as client:
            r_bad = await client.patch(
                "/api/window-toc/state",
                json={"scope_type": "chatroom", "scope_id": room_id, "inject_mode": "invalid_mode"},
            )
            self.assertEqual(r_bad.status_code, 400)

            r_off = await client.patch(
                "/api/window-toc/state",
                json={"scope_type": "chatroom", "scope_id": room_id, "inject_mode": "off"},
            )
            self.assertEqual(r_off.status_code, 200)
            self.assertEqual(r_off.json()["inject_mode"], "off")
            self.assertTrue(r_off.json()["enabled"])

        # 3) off 模式：独立目录与背景合流完全不注入章节，但保留外部记忆；且自动滚动整理照常工作
        self.assertEqual(
            await window_toc.build_window_toc_prompt_block("chatroom", room_id, actor="aion", timeline_messages=[], covered_memories=[]),
            "",
        )
        merged_off = await window_toc.build_merged_background_block(
            "chatroom",
            room_id,
            actor="aion",
            surfaced_memories=[{"id": "mem_keep", "content": "一条外部背景记忆。", "created_at": t0, "unresolved": False}],
            recalled_memories=[],
            timeline_messages=[],
        )
        self.assertIn("一条外部背景记忆。", merged_off)
        self.assertNotIn("辩论议题", merged_off)

        # enabled 仍为 True：往已有窗口追加 30 条新消息（keep_recent=10 -> 溢出 20 条）并在 off 模式下触发自动整理应照常生成章节
        async with database.get_db() as db:
            for extra in range(61, 91):
                await db.execute(
                    "INSERT INTO chatroom_messages (id, room_id, sender, content, attachments, created_at) VALUES (?, ?, 'user', ?, '[]', ?)",
                    (f"{room_id}_cm{extra}", room_id, f"日常闲聊{extra}", t0 + extra * 60.0),
                )
            await db.commit()
        with patch.object(window_toc, "_call_toc_model", AsyncMock(return_value=json.dumps({
            "append_previous": None,
            "chapters": [{"start_idx": 1, "end_idx": 20, "title": "闲聊后续章节", "summary": "off模式下依然正常整理。"}],
        }, ensure_ascii=False))):
            inc_off = await window_toc.process_scope_incremental("chatroom", room_id, keep_recent=10, force=True)
        self.assertEqual(inc_off.get("processed_messages"), 20)
        payload_off = await window_toc.get_scope_toc_payload("chatroom", room_id, keep_recent=10)
        self.assertIn("闲聊后续章节", [c["title"] for c in payload_off["chapters"]])

        # 4) detailed 模式：3000 字预算保住最新 12 条完整摘要，且生成/重生成/AI合并均使用详细提示词与 600 字上限
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wtoc_app), base_url="http://127.0.0.1:8080") as client:
            r_det = await client.patch(
                "/api/window-toc/state",
                json={"scope_type": "chatroom", "scope_id": room_id, "inject_mode": "detailed"},
            )
            self.assertEqual(r_det.status_code, 200)
            self.assertEqual(r_det.json()["inject_mode"], "detailed")

        det_block = await window_toc.build_window_toc_prompt_block(
            "chatroom", room_id, actor="aion", timeline_messages=[], covered_memories=[],
        )
        # 18 章 + 刚新增的 1 章共 19 章，最新 12 章即第 8..18 轮 + 闲聊后续章节，均带完整摘要
        for latest_idx in range(8, 19):
            self.assertIn(f"第{latest_idx:02d}轮辩论议题：核心观点{latest_idx:02d}：", det_block)

        long_450 = "正方论点与依据非常充分。" * 35  # 420+ 字
        self.assertGreater(len(long_450), 320)
        captured_prompts: list[str] = []

        async def capture_detailed(prompt, *, model_key=""):
            del model_key
            captured_prompts.append(prompt)
            if "合并成" in prompt:
                return json.dumps({"title": "详细合并辩论章", "summary": long_450[:450]}, ensure_ascii=False)
            if "生成一个" in prompt:
                return json.dumps({"title": "详细重生成章节", "summary": long_450[:450]}, ensure_ascii=False)
            return json.dumps({
                "append_previous": None,
                "chapters": [{"start_idx": 1, "end_idx": 10, "title": "深度辩论章节", "summary": long_450[:450]}],
            }, ensure_ascii=False)

        async with database.get_db() as db:
            for extra in range(91, 101):
                await db.execute(
                    "INSERT INTO chatroom_messages (id, room_id, sender, content, attachments, created_at) VALUES (?, ?, 'aion', ?, '[]', ?)",
                    (f"{room_id}_cm{extra}", room_id, f"辩论发言{extra}", t0 + extra * 60.0),
                )
            await db.commit()

        with patch.object(window_toc, "_call_toc_model", side_effect=capture_detailed):
            res_det_inc = await window_toc.process_scope_incremental("chatroom", room_id, keep_recent=10, force=True)
            regen_ch = await window_toc.regenerate_chapter("mc_1")
            merged_ch = await window_toc.merge_chapters("chatroom", room_id, ["mc_2", "mc_3"], mode="ai")

        self.assertEqual(len(captured_prompts), 3)
        for p in captured_prompts:
            self.assertIn("详细", p)
            self.assertIn("论点", p)
        new_det_id = res_det_inc["created_ids"][0]
        payload_det = await window_toc.get_scope_toc_payload("chatroom", room_id, keep_recent=10)
        new_det_ch = next(c for c in payload_det["chapters"] if c["id"] == new_det_id)
        self.assertGreater(len(new_det_ch["summary"]), 320)
        self.assertGreater(len(regen_ch["summary"]), 320)
        self.assertGreater(len(merged_ch["summary"]), 320)

    async def test_standard_clips_long_chapters_and_two_phase_budget(self):
        room_id = "room-two-phase"
        t0 = datetime(2026, 11, 18, 10, 0).timestamp()
        await _seed_chatroom_messages(room_id, 20, start_ts=t0, step=60.0)

        long_500 = "这是详细档写下的完整论证细节与反驳步骤。" * 26  # > 500 chars
        medium_220 = "核心要点展开论证逻辑链与关键例证。" * 13  # ~221 chars
        async with database.get_db() as db:
            # 第1..4章为普通长，第5章（250+字），第6章（500字详细），第7章（220字）
            # 重点测试：标准档把 500 字副本裁剪到 <=320 字（库内原文不动）；
            # 再造一组“某中间章超预算、但下一章完整摘要放得下”来验证两阶段分配（不抢占标题名额）
            await db.executemany(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES (?, 'chatroom', ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 2, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                [
                    ("tp_1", room_id, 1, "很早以前的话题1", medium_220[:120], f"{room_id}_cm1", f"{room_id}_cm2", t0 + 60, t0 + 120, 1, 2),
                    ("tp_2", room_id, 2, "较早的补充讨论2", medium_220[:180], f"{room_id}_cm3", f"{room_id}_cm4", t0 + 180, t0 + 240, 3, 4),
                    ("tp_3", room_id, 3, "详细档留下的500字长章3", long_500[:500], f"{room_id}_cm5", f"{room_id}_cm6", t0 + 300, t0 + 360, 5, 6),
                ],
            )
            await db.commit()

        # 1) 标准档渲染：500字长章在注入副本里必须裁剪到 <=320（带…），但数据库原章仍是 500 字
        block_std = await window_toc.build_window_toc_prompt_block(
            "chatroom", room_id, actor="aion", timeline_messages=[], covered_memories=[],
        )
        line_3 = next(l for l in block_std.splitlines() if "详细档留下的500字长章3：" in l)
        rendered_summary = line_3.split("详细档留下的500字长章3：", 1)[1]
        self.assertLessEqual(len(rendered_summary), 320)
        self.assertTrue(rendered_summary.endswith("…"))
        async with database.get_db() as db:
            db_sum = await (await db.execute("SELECT summary FROM window_toc_chapters WHERE id='tp_3'")).fetchone()
        self.assertEqual(len(db_sum[0]), 500)

        # 2) 两阶段预算严格性：
        # 构造预算=180、detailed_count=3：最新章(idx0)约90字，idx1详情约130字（装不下）标题12字，idx2详情约80字（装得下）
        # 两阶段必须先选 idx0 详情 + idx2 详情（不会先花12字装 idx1 标题而挤掉 idx2 详情），且总长含\n<=180
        tiny_profile = {
            **window_toc.INJECT_MODE_PROFILES,
            "standard": {"char_budget": 180, "detailed_count": 3, "max_total_count": 5, "summary_max_chars": 320},
        }
        chapters = [
            {"id": "a", "title": "早章标题", "summary": "S" * 55, "start_ts": t0 + 60, "end_ts": t0 + 60},
            {"id": "b", "title": "中章大段", "summary": "M" * 110, "start_ts": t0 + 120, "end_ts": t0 + 120},
            {"id": "c", "title": "最新近章", "summary": "N" * 55, "start_ts": t0 + 180, "end_ts": t0 + 180},
        ]
        with patch.dict(window_toc.INJECT_MODE_PROFILES, tiny_profile):
            entries = window_toc._select_companion_toc_entries(
                chapters, [], 0.0, scope_type="chatroom", scope_id=room_id, inject_mode="standard",
            )
        joined = "\n".join(e["text"] for e in entries)
        self.assertLessEqual(len(joined), 180)
        # 早章完整摘要应保住（因为第一阶段未先占位中章标题）
        self.assertIn("早章标题：" + ("S" * 55), joined)
        self.assertIn("最新近章：" + ("N" * 55), joined)
        self.assertNotIn("M" * 50, joined)

        # 3) 单条超预算时也不能越界：budget=40，依然严格 <= 40
        tight_profile = {
            **window_toc.INJECT_MODE_PROFILES,
            "standard": {"char_budget": 40, "detailed_count": 5, "max_total_count": 20, "summary_max_chars": 320},
        }
        with patch.dict(window_toc.INJECT_MODE_PROFILES, tight_profile):
            entries_tight = window_toc._select_companion_toc_entries(
                [chapters[-1]], [], 0.0, scope_type="chatroom", scope_id=room_id, inject_mode="standard",
            )
        self.assertEqual(len(entries_tight), 1)
        self.assertLessEqual(len(entries_tight[0]["text"]), 40)

    async def test_manual_edit_and_merge_allow_600_and_reject_over_600(self):
        room_id = "room-manual-600"
        t0 = datetime(2026, 11, 18, 11, 0).timestamp()
        await _seed_chatroom_messages(room_id, 6, start_ts=t0, step=60.0)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_state (scope_type, scope_id, enabled, inject_mode, initialized, updated_at) "
                "VALUES ('chatroom', ?, 1, 'standard', 1, 2000.0)",
                (room_id,),
            )
            await db.executemany(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES (?, 'chatroom', ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 1, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                [
                    ("ed_1", room_id, 1, "标准档长章一", "甲" * 450, f"{room_id}_cm1", f"{room_id}_cm1", t0 + 60, t0 + 60, 1, 1),
                    ("ed_2", room_id, 2, "标准档长章二", "乙" * 100, f"{room_id}_cm2", f"{room_id}_cm2", t0 + 120, t0 + 120, 2, 2),
                ],
            )
            await db.commit()

        # 标准档下把已有 450 字手改扩充到 480 字必须保留全部 480 字；超过 600 字明确报错
        up_480 = await window_toc.update_chapter("ed_1", summary="甲" * 480)
        self.assertEqual(len(up_480["summary"]), 480)
        await window_toc.update_chapter("ed_2", summary="乙" * 130)
        with self.assertRaisesRegex(ValueError, "600"):
            await window_toc.merge_chapters(
                "chatroom", room_id, ["ed_1", "ed_2"], mode="manual", title="省略摘要",
            )
        with self.assertRaises(ValueError):
            await window_toc.update_chapter("ed_1", summary="甲" * 601)

        # 手动合并允许最多 600 字，超过 600 字明确拒绝
        with self.assertRaises(ValueError):
            await window_toc.merge_chapters(
                "chatroom", room_id, ["ed_1", "ed_2"], mode="manual", title="超长合并", summary="丙" * 601,
            )
        merged_500 = await window_toc.merge_chapters(
            "chatroom", room_id, ["ed_1", "ed_2"], mode="manual", title="手动合并", summary="丙" * 500,
        )
        self.assertEqual(len(merged_500["summary"]), 500)

    async def test_source_msg_id_overrides_archive_room_id_and_clips_mixed_span(self):
        room_a = "room-archive-a"
        room_b = "room-source-b"
        t0 = datetime(2026, 11, 18, 8, 0).timestamp()
        await _seed_chatroom_messages(room_a, 10, start_ts=t0, step=60.0)
        await _seed_chatroom_messages(room_b, 10, start_ts=t0, step=60.0)
        # 在 room_b 放一条 t0+2000 的消息，在 room_a 放一条 t0+1800 的消息用于混合跨度测试
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_messages (id, room_id, sender, content, attachments, created_at) VALUES (?, ?, 'user', 'b晚消息', '[]', ?)",
                (f"{room_b}_cm99", room_b, t0 + 2000),
            )
            await db.execute(
                "INSERT INTO chatroom_messages (id, room_id, sender, content, attachments, created_at) VALUES (?, ?, 'user', 'a晚消息', '[]', ?)",
                (f"{room_a}_cm20", room_a, t0 + 1800),
            )
            await db.executemany(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES (?, 'chatroom', ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, 2, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                [
                    ("ra_1", room_a, 1, "A房早段话题", "不应被归档到A房的B房卡片误压。", f"{room_a}_cm1", f"{room_a}_cm2", t0 + 60, t0 + 120, 1, 2),
                    ("ra_2", room_a, 2, "A房晚段话题", "混合来源卡片不能借B房时间把这章压掉。", f"{room_a}_cm20", f"{room_a}_cm20", t0 + 1800, t0 + 1900, 11, 11),
                    ("rb_1", room_b, 1, "B房同期话题", "卡片实际来源是B房，这里应正确去重。", f"{room_b}_cm1", f"{room_b}_cm2", t0 + 60, t0 + 120, 1, 2),
                ],
            )
            await db.commit()

        # Connor digest 将 B 房卡片写进了 room_id=room_a 的归档房间，但 source_msg_id 指向 room_b
        archived_b_card = [{
            "id": "mem_from_b",
            "room_id": room_a,
            "source_msg_id": json.dumps([f"chatroom:{room_b}_cm1"]),
            "content": "2026-11-18，其实是在B房聊的事。",
            "source_start_ts": t0,
            "source_end_ts": t0 + 300,
        }]
        blk_a = await window_toc.build_merged_background_block(
            "chatroom", room_a, actor="connor", surfaced_memories=[], recalled_memories=archived_b_card, timeline_messages=[],
        )
        blk_b = await window_toc.build_merged_background_block(
            "chatroom", room_b, actor="connor", surfaced_memories=[], recalled_memories=archived_b_card, timeline_messages=[],
        )
        self.assertIn("A房早段话题", blk_a)
        self.assertNotIn("B房同期话题", blk_b)

        # 混合来源记忆同时引用 room_a_cm1(t0+60) 和 room_b_cm99(t0+2000)，整体区间到 t0+2100；
        # 在 room_a 里只按 room_a_cm1 的时间区间（t0+60 附近）覆盖 ra_1，绝不能连 ra_2 一起盖掉！
        mixed_card = [{
            "id": "mem_mixed",
            "room_id": room_a,
            "source_msg_id": json.dumps([f"chatroom:{room_a}_cm1", f"chatroom:{room_b}_cm99"]),
            "content": "2026-11-18，混了A房早段和B房晚段的复合记忆。",
            "source_start_ts": t0,
            "source_end_ts": t0 + 2100,
        }]
        blk_mixed_a = await window_toc.build_merged_background_block(
            "chatroom", room_a, actor="connor", surfaced_memories=[], recalled_memories=mixed_card, timeline_messages=[],
        )
        self.assertNotIn("A房早段话题", blk_mixed_a)
        self.assertIn("A房晚段话题", blk_mixed_a)

    async def test_monotonic_revision_and_inject_mode_in_token(self):
        room_id = "room-rev-check"
        await _seed_chatroom_messages(room_id, 5, start_ts=1000.0, step=10.0)
        with patch("window_toc.time.time", return_value=5000.0):
            rev_0 = await window_toc.get_scope_toc_revision("chatroom", room_id)
            await window_toc.update_scope_state("chatroom", room_id, inject_mode="detailed")
            rev_1 = await window_toc.get_scope_toc_revision("chatroom", room_id)
            await window_toc.update_scope_state("chatroom", room_id, inject_mode="off")
            rev_2 = await window_toc.get_scope_toc_revision("chatroom", room_id)
        self.assertEqual(rev_1[1], "detailed")
        self.assertEqual(rev_2[1], "off")
        self.assertGreater(rev_1[0], rev_0[0])
        self.assertGreater(rev_2[0], rev_1[0])
        self.assertNotEqual(rev_0, rev_1)
        self.assertNotEqual(rev_1, rev_2)

    async def test_chatroom_pre_model_toc_refresh_drops_toc_on_off_and_error(self):
        import chatroom
        from unittest.mock import MagicMock

        room_id = "room-mcp-switch-off"
        t0 = datetime(2026, 11, 18, 9, 0).timestamp()
        await _seed_chatroom_messages(room_id, 5, start_ts=t0, step=60.0)
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO window_toc_state (scope_type, scope_id, enabled, inject_mode, initialized, updated_at) "
                "VALUES ('chatroom', ?, 1, 'standard', 1, 2000.0)",
                (room_id,),
            )
            await db.execute(
                "INSERT INTO window_toc_chapters "
                "(id, scope_type, scope_id, chapter_no, level, parent_id, title, summary, start_msg_id, end_msg_id, start_ts, end_ts, start_rowid, end_rowid, msg_count, day_key, user_edited, ai_visible, status, created_at, updated_at) "
                "VALUES ('rm_c1', 'chatroom', ?, 1, 0, '', '敏感前情目录章', '不应在切到off后还送给模型。', ?, ?, ?, ?, 1, 2, 2, '2026-11-18', 0, 1, 'active', 2000.0, 2000.0)",
                (room_id, f"{room_id}_cm1", f"{room_id}_cm2", t0 + 60.0, t0 + 120.0),
            )
            await db.commit()

        async def run_actor_turn(actor: str, *, switch_during_continuation: bool = False):
            async with database.get_db() as db:
                kind = "connor_1v1" if actor == "connor_1v1" else "group"
                await db.execute("UPDATE chatroom_rooms SET type=? WHERE id=?", (kind, room_id))
                # 房型不再推导成员：切换房型时一并换成该房型的默认成员。
                await db.execute("DELETE FROM chatroom_members WHERE room_id=?", (room_id,))
                await db.executemany(
                    "INSERT INTO chatroom_members(room_id, member_id, position, joined_seq, left_seq, persona, model, "
                    "created_at, updated_at) VALUES (?,?,?,0,NULL,'','',1,1)",
                    [(room_id, member, position) for position, member in enumerate(scene_migration.LEGACY_ROSTERS[kind])])
                await db.commit()
            # 重置回 standard 模式
            await window_toc.update_scope_state("chatroom", room_id, inject_mode="standard")
            captured_prompts: list[list[dict]] = []

            async def fake_mcp(history, msgs, query_text, model_key, *, actor: str, room_id: str, ambient_context: str = ""):
                # 模拟正在等待 MCP 时用户在侧栏点切为 off
                if not switch_during_continuation:
                    await window_toc.update_scope_state("chatroom", room_id, inject_mode="off")
                return False

            async def fake_stream(prompts, model_key, *args, **kwargs):
                captured_prompts.append(list(prompts))
                yield "好的，收到。"

            async def fake_kitchen(history, stream_fn, **kwargs):
                async for ch in stream_fn(history):
                    yield ch
                if switch_during_continuation:
                    await window_toc.update_scope_state("chatroom", room_id, inject_mode="off")
                    continued = list(history) + [{"role": "system", "content": "厨房二次查询结果"}]
                    async for ch in stream_fn(continued):
                        yield ch

            async def fake_save(rid, sender, content, msg_id, **kwargs):
                return {"id": msg_id, "sender": sender, "content": content, "attachments": []}

            async def fake_mem_blocks(*args, **kwargs):
                return {
                    "surfaced_memories": [{"id": "m_keep", "content": "一条正常保留的背景记忆。", "created_at": t0, "unresolved": False}],
                    "recalled_memories": [],
                    "runtime_block": "",
                    "background_block": "[背景记忆]\n- 一条正常保留的背景记忆。",
                    "related_block": "",
                    "digest_result": {},
                }

            queue = asyncio.Queue()
            with patch.object(chatroom, "build_memory_blocks", new=AsyncMock(side_effect=fake_mem_blocks)), \
                 patch.object(chatroom, "build_context_segments", new=AsyncMock(return_value=[])), \
                 patch.object(chatroom, "append_now_playing_state", new=AsyncMock()), \
                 patch.object(chatroom, "load_worldbook", return_value={"ai_name": "岚", "user_name": "用户"}), \
                 patch.object(chatroom_routes, "_maybe_inject_room_mcp_context", new=AsyncMock(side_effect=fake_mcp)), \
                 patch.object(chatroom_routes, "_maybe_handle_connor_browser_context", new=AsyncMock()), \
                 patch.object(chatroom_routes, "kitchen_stream", side_effect=fake_kitchen), \
                 patch.object(chatroom_routes, "stream_ai", side_effect=fake_stream), \
                 patch.object(chatroom_routes, "_stream_connor_model", side_effect=fake_stream), \
                 patch.object(chatroom_routes, "resolve_model_transport_mode", return_value="legacy"), \
                 patch.object(chatroom_routes, "_save_msg", AsyncMock(side_effect=fake_save)), \
                 patch.object(chatroom_routes, "_process_chatroom_commands", AsyncMock(return_value=("好的，收到。", {}))), \
                 patch.object(chatroom_routes, "_extract_and_save_images", AsyncMock(return_value=[])), \
                 patch.object(chatroom_routes, "_emit_chatroom_debug", AsyncMock()), \
                 patch.object(chatroom_routes, "_chatroom_debug_payload", MagicMock(return_value={})), \
                 patch.object(chatroom_routes, "_fire_chatroom_followups", MagicMock()):
                if actor == "aion":
                    limit = 1 if switch_during_continuation else 30
                    await chatroom_routes._reply_aion(room_id, [{"id": "u", "sender": "user", "content": "hi"}], limit, "hi", "model", queue)
                elif actor == "connor_group":
                    await chatroom_routes._reply_connor(room_id, [{"id": "u", "sender": "user", "content": "hi"}], 30, "hi", queue)
                else:
                    await chatroom_routes._generate_connor_reply(room_id, {"id": room_id, "type": "connor_1v1"}, [{"id": "u", "sender": "user", "content": "hi"}], queue, 30)

            self.assertEqual(len(captured_prompts), 2 if switch_during_continuation else 1)
            if switch_during_continuation:
                self.assertTrue(any("敏感前情目录章" in m.get("content", "") for m in captured_prompts[0]))
                self.assertIn({"role": "system", "content": "厨房二次查询结果"}, captured_prompts[-1])
            joined_prompt = "\n".join(str(m.get("content") or "") for m in captured_prompts[-1])
            self.assertNotIn("敏感前情目录章", joined_prompt)
            self.assertIn("一条正常保留的背景记忆。", joined_prompt)

        for target_actor in ("aion", "connor_group", "connor_1v1"):
            await run_actor_turn(target_actor)
        await run_actor_turn("aion", switch_during_continuation=True)

        # 异常降级验证：复核阶段读取目录失败时，不得保留旧 TOC，必须退回纯外部背景记忆
        fake_bg = {"role": "user", "content": "[参考资料]\n[背景记忆]\n- 保留记忆\n- [日期] 敏感前情目录章：摘要"}
        history_err = [fake_bg]
        with patch.object(window_toc, "get_scope_toc_revision", new=AsyncMock(side_effect=RuntimeError("db fail"))):
            await window_toc.refresh_background_message_if_stale(
                history_err,
                scope_type="chatroom",
                scope_id=room_id,
                actor="aion",
                rev_before=(1, "standard", 1.0, 1, 1, 1.0, 1.0),
                bg_msg_ref=fake_bg,
                insert_idx=0,
                surfaced_memories=[{"id": "m_plain", "content": "纯外部背景记忆", "created_at": t0, "unresolved": False}],
                has_surfaced_list=True,
            )
        self.assertEqual(len(history_err), 1)
        self.assertNotIn("敏感前情目录章", history_err[0]["content"])
        self.assertIn("纯外部背景记忆", history_err[0]["content"])

        # 无外部背景记忆且复核异常时，直接从 history 移除含旧 TOC 的消息
        fake_bg_only_toc = {"role": "user", "content": "[参考资料]\n[背景记忆]\n- 敏感前情目录章：摘要"}
        history_drop = [fake_bg_only_toc]
        with patch.object(window_toc, "get_scope_toc_revision", new=AsyncMock(side_effect=RuntimeError("db fail"))):
            await window_toc.refresh_background_message_if_stale(
                history_drop,
                scope_type="chatroom",
                scope_id=room_id,
                actor="aion",
                rev_before=(1, "standard", 1.0, 1, 1, 1.0, 1.0),
                bg_msg_ref=fake_bg_only_toc,
                insert_idx=0,
                surfaced_memories=[],
                has_surfaced_list=True,
            )
        self.assertEqual(history_drop, [])


if __name__ == "__main__":
    unittest.main()
