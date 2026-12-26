import json
import sys
import re
import tempfile
import unittest
import scene_migration
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context_builder import render_merged_timeline


class TransferContextTest(unittest.TestCase):
    def test_transfer_history_identifies_both_parties_in_private_and_group_chats(self):
        cases = [
            ("aion", "private", "assistant", "[转账：52.50元]", "「Aion」给「Ithil」转账 52.50元"),
            ("aion", "private", "user", "[转账：20元]", "「Ithil」给「Aion」转账 20元"),
            ("connor", "private", "connor", "[转账：30元]", "「Connor」给「Ithil」转账 30元"),
            ("connor", "private", "user", "[转账：40元]", "「Ithil」给「Connor」转账 40元"),
            ("connor", "group", "aion", "[转账：50元]", "「Aion」给「Ithil」转账 50元"),
            ("aion", "group", "connor", "[转账：60元]", "「Connor」给「Ithil」转账 60元"),
            ("connor", "group", "user", "[转账给 Aion ：70.25元]", "「Ithil」给「Aion」转账 70.25元"),
            ("aion", "group", "user", "[转账给Connor: 80元]", "「Ithil」给「Connor」转账 80元"),
            ("aion", "group", "user", "[转账：90元]", "「Ithil」给「Connor」转账 90元"),
            ("connor", "group", "user", "[转账：90元]", "「Ithil」给「Connor」转账 90元"),
        ]
        with (
            patch("context_builder.load_worldbook", return_value={"ai_name": "Aion", "user_name": "Ithil"}),
            patch("chatroom.load_chatroom_config", return_value={"connor_name": "Connor"}),
        ):
            for who, source, sender, tag, expected in cases:
                with self.subTest(who=who, source=source, sender=sender, tag=tag):
                    message = {"source": source, "sender": sender, "content": f"零花钱~{tag}", "created_at": 1}
                    rendered = render_merged_timeline([message], who)[-1]["content"]
                    self.assertIn(expected, rendered)
                    self.assertIn("零花钱~", rendered)
                    self.assertIn("<meta>发送时间：", rendered)
                    self.assertEqual(message["content"], f"零花钱~{tag}")

    def test_ambiguous_or_missing_name_is_not_rewritten_as_a_payment(self):
        with patch("context_builder._timeline_display_names", return_value=("读者", "同名", "同名")):
            for sender, target in (("user", "同名"), ("user", "旧名"), ("aion", "旧名")):
                tag = f"[转账给{target}：5元]"
                message = {"source": "group", "sender": sender, "content": tag}
                self.assertIn(tag, render_merged_timeline([message], "aion")[-1]["content"])

    def test_transfer_uses_configured_names_and_preserves_other_wallet_markers(self):
        with (
            patch("context_builder.load_worldbook", return_value={"ai_name": "星星", "user_name": "月亮"}),
            patch("chatroom.load_chatroom_config", return_value={"connor_name": "小熊"}),
        ):
            rendered = render_merged_timeline([
                {"source": "group", "sender": "user", "content": "[转账给星星：12.34元][转账给小熊：5元][转账：-3元][转账：0元]"},
            ], "connor")[-1]["content"]
        self.assertIn("「月亮」给「星星」转账 12.34元", rendered)
        self.assertIn("「月亮」给「小熊」转账 5元", rendered)
        self.assertIn("[转账：-3元]", rendered)
        self.assertIn("[转账：0元]", rendered)


def test_lounge_report_summary_remains_visible_in_later_model_timeline():
    summary = "刚才去朋友家聊了养花，对方最近在种薄荷。"
    rendered = render_merged_timeline(
        [
            {
                "source": "group",
                "sender": "aion",
                "content": summary,
                "created_at": 1786369912.0,
                "attachments": json.dumps(
                    [
                        {
                            "type": "lounge_visit_report",
                            "direction": "outbound",
                            "partner_name": "朋友",
                            "summary": summary,
                        }
                    ],
                    ensure_ascii=False,
                ),
            }
        ],
        "aion",
    )

    assert any(summary in item["content"] for item in rendered)


class GroupWindowContinuityTest(unittest.IsolatedAsyncioTestCase):
    async def test_new_group_uses_global_timeline_and_configured_limit(self):
        import chatroom
        import context_builder

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "timeline.db"

            def connect():
                return aiosqlite.connect(db_path)

            async with connect() as db:
                await db.executescript("""
                    CREATE TABLE messages (
                        id TEXT, conv_id TEXT, role TEXT, content TEXT,
                        created_at REAL, attachments TEXT
                    );
                    CREATE TABLE chatroom_rooms (id TEXT, type TEXT);
                    CREATE TABLE chatroom_messages (
                        id TEXT, room_id TEXT, sender TEXT, content TEXT,
                        created_at REAL, attachments TEXT
                    );
                    INSERT INTO chatroom_rooms(id, type) VALUES
                        ('old-group', 'group'), ('new-group', 'group'),
                        ('private-room', 'connor_1v1');
                """)
                await db.commit()
                # 与启动时相同：旧结构聊天室先迁移到成员表，再按成员判定读写。
                await scene_migration.migrate(db)
                # Insert out of time order; include private rows for each actor.
                for i in reversed(range(1, 41)):
                    content = f"timeline-row-{i:02d}"
                    if i % 5 == 0 and i != 40:
                        await db.execute(
                            "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)",
                            (str(i), "private-conv", "user", content, i, "[]"),
                        )
                        room_id = "private-room"
                    else:
                        room_id = "new-group" if i == 40 else "old-group"
                    await db.execute(
                        "INSERT INTO chatroom_messages(id, room_id, sender, content, created_at, attachments) VALUES (?, ?, ?, ?, ?, ?)",
                        (str(i), room_id, "user", content, i, "[]"),
                    )
                await db.commit()

            work_hint = AsyncMock(return_value={"role": "user", "content": "【关联作品】Connor 的旧原件"})
            recalled = [{"id": "cr_lumi_thought_fixture"}]
            with (
                patch.object(context_builder, "get_db", connect),
                patch.object(chatroom, "load_worldbook", return_value={}),
                patch.object(chatroom, "_read_connor_persona", return_value=""),
                patch.object(chatroom, "build_context_segments", new=AsyncMock(return_value=[])),
                patch.object(chatroom, "with_current_device_context", side_effect=lambda history, **kw: history),
                patch.object(chatroom, "recalled_work_hint", new=work_hint),
                patch.object(chatroom, "build_memory_blocks", new=AsyncMock(return_value={
                    "time_block": "test time", "memory_block": "", "digest_result": {},
                    "recalled_memories": recalled,
                })),
            ):
                for build, target_room in (
                    (chatroom.build_aion_group_context, "new-group"),
                    (chatroom.build_connor_group_context, "new-group"),
                    (chatroom.build_connor_1v1_context, "private-room"),
                ):
                    for limit in (4, 32):
                        with self.subTest(actor=build.__name__, limit=limit):
                            history, _ = await build(
                                target_room, [], context_limit=limit,
                                query_text="Continue the previous conversation",
                            )
                            actual = [
                                int(match)
                                for message in history
                                for match in re.findall(r"timeline-row-(\d+)", message["content"])
                            ]
                            self.assertEqual(list(range(41 - limit, 41)), actual)
                            has_work = any("【关联作品】Connor 的旧原件" in message["content"] for message in history)
                            self.assertEqual(has_work, target_room == "private-room")
                self.assertEqual(work_hint.await_count, 2)
                self.assertTrue(all(call.args == ("connor", recalled) for call in work_hint.await_args_list))


class BoundedTimelineTest(unittest.IsolatedAsyncioTestCase):
    async def test_paging_keeps_visible_system_events_and_reads_only_recent_rows(self):
        import context_builder as cb

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'timeline.db'
            async with aiosqlite.connect(path) as db:
                await db.executescript('''
                    CREATE TABLE messages (id TEXT, conv_id TEXT, role TEXT, content TEXT, created_at REAL, attachments TEXT);
                    CREATE TABLE chatroom_rooms (id TEXT, type TEXT);
                    CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT, content TEXT, created_at REAL, attachments TEXT);
                    INSERT INTO chatroom_rooms(id, type) VALUES ('old','group'),('new','group'),('private','connor_1v1');
                ''')
                await db.commit()
                # 与启动时相同：旧结构聊天室先迁移到成员表，再按成员判定读写。
                await scene_migration.migrate(db)
                await db.executemany('INSERT INTO chatroom_messages(id, room_id, sender, content, created_at, attachments) VALUES (?,?,?,?,?,?)',
                    [(str(i), 'old', 'user', f'old-{i}', i, '[]') for i in range(1000)])
                # Several pages of invisible notices, including equal timestamps.
                await db.executemany('INSERT INTO chatroom_messages(id, room_id, sender, content, created_at, attachments) VALUES (?,?,?,?,?,?)',
                    [(f'h{i}', 'new', 'system', 'UI only', 2000, '[]') for i in range(150)])
                events = [('pat', '拍一拍', '[{"type":"system_model_context"}]'),
                          ('supervision', '查看了动态：今天正常', '[]'),
                          ('web', '搜索了天气', '[]'), ('music', '点了一首歌', '[]')]
                for i, (msg_id, content, attachments) in enumerate(events):
                    await db.execute('INSERT INTO chatroom_messages(id, room_id, sender, content, created_at, attachments) VALUES (?,?,?,?,?,?)',
                                     (msg_id, 'old', 'system', content, 1500 + i, attachments))
                await db.execute("INSERT INTO messages VALUES ('p','conv','user','private',1504,'[]')")
                await db.execute("INSERT INTO chatroom_messages(id, room_id, sender, content, created_at, attachments) VALUES ('c','private','user','private',1504,'[]')")
                await db.commit()

            fetched = []
            @asynccontextmanager
            async def connect():
                async with aiosqlite.connect(path) as db:
                    execute = db.execute
                    async def counted(sql, params=()):
                        cur = await execute(sql, params)
                        original = cur.fetchall
                        async def fetchall():
                            rows = await original()
                            fetched.append(len(rows))
                            return rows
                        cur.fetchall = fetchall
                        return cur
                    db.execute = counted
                    yield db

            with patch.object(cb, 'get_db', connect), patch.object(cb, 'load_trip_products', AsyncMock(return_value={})):
                for who, private_id in [('aion', 'p'), ('connor', 'c')]:
                    fetched.clear()
                    result = await cb.fetch_merged_timeline(who, 6)
                    self.assertEqual([m['id'] for m in result], ['999','pat','supervision','web','music',private_id])
                    self.assertLess(sum(fetched), 400, 'Recent context must not materialize all old history')
                    # Bounds and room filters retain their existing meaning.
                    bounded = await cb.fetch_merged_timeline(who, 30, room_id='old', since_ts=1501, until_ts=1503)
                    self.assertEqual([m['id'] for m in bounded], ['supervision','web','music'])
                    ties = await cb.fetch_merged_timeline(who, 70, until_ts=999)
                    self.assertEqual([m['id'] for m in ties], [str(i) for i in range(930,1000)])
                async with aiosqlite.connect(path) as db:
                    await db.executemany('INSERT INTO chatroom_messages(id, room_id, sender, content, created_at, attachments) VALUES (?,?,?,?,?,?)',
                        [(f'tie{i}', 'new', 'user', 'same instant', 3000, '[]') for i in range(100)])
                    await db.commit()
                # More equal-time visible rows than one page: no skips or duplicates.
                tied = await cb.fetch_merged_timeline('connor', 90)
                self.assertEqual([m['id'] for m in tied], [f'tie{i}' for i in range(10,100)])


class Connor1v1IsolationTest(unittest.IsolatedAsyncioTestCase):
    async def test_connor_1v1_windows_are_isolated_while_keeping_group_timeline(self):
        import chatroom
        import context_builder

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "connor_isolation.db"

            @asynccontextmanager
            async def connect():
                async with aiosqlite.connect(db_path) as db:
                    yield db

            async with connect() as db:
                await db.executescript("""
                    CREATE TABLE messages (
                        id TEXT, conv_id TEXT, role TEXT, content TEXT,
                        created_at REAL, attachments TEXT
                    );
                    CREATE TABLE chatroom_rooms (id TEXT, type TEXT);
                    CREATE TABLE chatroom_messages (
                        id TEXT, room_id TEXT, sender TEXT, content TEXT,
                        created_at REAL, attachments TEXT
                    );
                    INSERT INTO chatroom_rooms(id, type) VALUES
                        ('group-room', 'group'),
                        ('connor-old', 'connor_1v1'),
                        ('connor-new', 'connor_1v1');
                    INSERT INTO messages VALUES
                        ('main-1', 'main-conv', 'user', 'main-msg-1', 100, '[]');
                    INSERT INTO chatroom_messages(id, room_id, sender, content, created_at, attachments) VALUES
                        ('old-1', 'connor-old', 'user', 'connor-old-msg-1', 101, '[]'),
                        ('old-2', 'connor-old', 'connor', 'connor-old-msg-2', 102, '[]'),
                        ('grp-1', 'group-room', 'user', 'group-msg-1', 103, '[]'),
                        ('new-1', 'connor-new', 'user', 'connor-new-msg-1', 104, '[]');
                """)
                await db.commit()
                # 与启动时相同：旧结构聊天室先迁移到成员表，再按成员判定读写。
                await scene_migration.migrate(db)
                await db.commit()

            with (
                patch.object(context_builder, "get_db", connect),
                patch.object(context_builder, "load_trip_products", AsyncMock(return_value={})),
                patch.object(chatroom, "load_worldbook", return_value={}),
                patch.object(chatroom, "_read_connor_persona", return_value=""),
                patch.object(chatroom, "build_context_segments", new=AsyncMock(return_value=[])),
                patch.object(chatroom, "with_current_device_context", side_effect=lambda history, **kw: history),
                patch.object(chatroom, "append_now_playing_state", new=AsyncMock()),
                patch.object(chatroom, "append_intimacy_prompt"),
                patch.object(chatroom, "build_memory_blocks", new=AsyncMock(return_value={
                    "time_block": "test time", "memory_block": "", "digest_result": {},
                })),
            ):
                new_only = await context_builder.fetch_merged_timeline("connor", 20, connor_room_id="connor-new")
                self.assertEqual([m["id"] for m in new_only], ["grp-1", "new-1"])
                self.assertEqual(
                    await context_builder.count_merged_timeline("connor", connor_room_id="connor-new"),
                    2,
                )

                old_only = await context_builder.fetch_merged_timeline("connor", 20, connor_room_id="connor-old")
                self.assertEqual([m["id"] for m in old_only], ["old-1", "old-2", "grp-1"])

                unscoped = await context_builder.fetch_merged_timeline("connor", 20)
                self.assertEqual([m["id"] for m in unscoped], ["old-1", "old-2", "grp-1", "new-1"])

                ctx_new, _ = await chatroom.build_connor_1v1_context("connor-new", [], context_limit=20, query_text="hi")
                new_text = "\n".join(m["content"] for m in ctx_new if isinstance(m.get("content"), str))
                self.assertIn("connor-new-msg-1", new_text)
                self.assertIn("group-msg-1", new_text)
                self.assertNotIn("connor-old-msg-1", new_text)
                self.assertNotIn("connor-old-msg-2", new_text)
                self.assertNotIn("main-msg-1", new_text)

                ctx_group, _ = await chatroom.build_connor_group_context("group-room", [], context_limit=20, query_text="hi")
                group_text = "\n".join(m["content"] for m in ctx_group if isinstance(m.get("content"), str))
                self.assertIn("connor-old-msg-1", group_text)
                self.assertIn("connor-new-msg-1", group_text)
                self.assertIn("group-msg-1", group_text)


class RecentThoughtsInjectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_build_context_segments_injects_recent_thoughts_as_runtime_state(self):
        import context_builder
        import recent_thoughts
        from context_blocks import CTX_RUNTIME, segments_to_messages

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "thoughts.db"
            connect = lambda: aiosqlite.connect(db_path)
            with (
                patch.object(recent_thoughts, "get_db", connect),
                patch.object(recent_thoughts, "_broadcast_recent_thoughts_changed", AsyncMock()),
                patch.object(context_builder, "build_capability_prompt_items", AsyncMock(return_value=[])),
                patch.object(context_builder, "is_capability_enabled", return_value=False),
                patch.object(context_builder, "get_device_context_for_prompt", return_value=""),
                patch.object(context_builder, "build_cli_file_storage_text", return_value=""),
                patch.object(context_builder, "load_trip_products", AsyncMock(return_value={})),
            ):
                await recent_thoughts.save_recent_thought(
                    "aion", "昨晚听见风吹窗帘，想周末找时间整理那盒旧磁带。", source_action="album_browse"
                )
                await recent_thoughts.save_recent_thought(
                    "connor", "昨天在相册里看见一只很像小橘的猫，下次想聊聊它。", source_action="album_browse"
                )

                segs_aion = await context_builder.build_context_segments(
                    "用户", who="aion", excluded_capabilities={"post_sentinel"}
                )
                runtime_aion = [s for s in segs_aion if s.kind == CTX_RUNTIME]
                joined_aion = "\n".join(s.body for s in runtime_aion)
                self.assertIn("[你近期留在心里的想法]", joined_aion)
                self.assertIn("旧磁带", joined_aion)
                self.assertNotIn("小橘", joined_aion)
                # 通过统一通道渲染后，以「当前状态」而非系统指令注入
                rendered_aion = "\n".join(m["content"] for m in segments_to_messages(runtime_aion))
                self.assertIn("当前状态", rendered_aion)

                segs_connor = await context_builder.build_context_segments(
                    "用户", who="connor", excluded_capabilities={"post_sentinel"}
                )
                joined_connor = "\n".join(s.body for s in segs_connor if s.kind == CTX_RUNTIME)
                self.assertIn("小橘", joined_connor)
                self.assertNotIn("旧磁带", joined_connor)

                # 私密模式或显式排除 recent_thoughts 时不应注入
                segs_whisper = await context_builder.build_context_segments(
                    "用户", who="aion", whisper_mode=True, excluded_capabilities={"post_sentinel"}
                )
                self.assertNotIn("旧磁带", "\n".join(s.body for s in segs_whisper))

                segs_excluded = await context_builder.build_context_segments(
                    "用户", who="aion", excluded_capabilities={"post_sentinel", "recent_thoughts"}
                )
                self.assertNotIn("旧磁带", "\n".join(s.body for s in segs_excluded))
