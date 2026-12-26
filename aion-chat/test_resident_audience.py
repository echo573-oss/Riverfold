"""第二批复审修复：派生内容（画像、工具二次回复、目录、记忆召回与主动检索）都按发生时受众与目的地核对，
新居民显示名不露稳定 ID，触发消息按读者可见，成员中途变化不连带别人，库内拦从未入房者裸写。

沿用 test_resident_group 的 A/B/C 对照房：A 房扩员（小满、小麦加入），B 房原两人默认名单，
C 房原第二槽离开后用户说了“C房缺席期间的话”。临时库，不联网、不调用真实模型。
"""
import json
import sqlite3
from unittest.mock import AsyncMock, patch

import memory_audience
import resident_scenes as scenes
import residents as r
from test_resident_group import GUEST, PERCEPTION, WORLD, GroupBase

ABSENT = "C房缺席期间的话"


class AudienceBase(GroupBase):
    async def insert(self, sql, params=()):
        async with self.database.get_db() as db:
            await db.execute(sql, params)
            await db.commit()

    async def created_at(self, message_id):
        async with self.database.get_db() as db:
            return (await (await db.execute("SELECT created_at FROM chatroom_messages WHERE id=?",
                                            (message_id,))).fetchone())[0]

    async def admitted(self, reader, memories, room):
        return [m["id"] for m in await memory_audience.admit(reader, memories, room)]


class ProfileLaneTests(AudienceBase):
    async def test_profile_lanes_follow_who_was_present_and_sentinel_reads_only_that_audience(self):
        import post_sentinel
        import profile_audience
        await self.say("B", "user", "B房两人都在")
        await self.say("A", "user", "A房扩员后")
        await self.insert("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES('D','D','group',1,1)")
        await self.change(scenes.leave, "D", r.PRIMARY)
        await self.say("D", "user", "D房只有乙")
        ids = ["B房两人都在", "C房原两人都在时", ABSENT, "A房加入前的话", "A房扩员后", "D房只有乙"]
        async with self.database.get_db() as db:
            lanes = await profile_audience.source_audiences(db, [f"chatroom:{i}" for i in ids])
        self.assertEqual(lanes, {"chatroom:B房两人都在": "group", "chatroom:C房原两人都在时": "group",
                                 f"chatroom:{ABSENT}": "aion", "chatroom:A房加入前的话": "group",
                                 "chatroom:D房只有乙": "connor"}, "扩员后的消息不进任何画像")
        job = {"scope": "chatroom", "message_id": "A房扩员后", "parent_id": "A", "content": "A房扩员后",
               "source_id": "chatroom:A房扩员后", "source_ts": await self.created_at("A房扩员后")}
        self.assertEqual(await post_sentinel._context_for_job(job), (None, None))
        job = {"scope": "chatroom", "message_id": ABSENT, "parent_id": "C", "content": ABSENT,
               "source_id": f"chatroom:{ABSENT}", "source_ts": await self.created_at(ABSENT)}
        messages, sources = await post_sentinel._context_for_job(job)
        self.assertEqual([m["text"] for m in messages], [ABSENT], "同房两人都在时的话属于另一受众，不交给模型")
        self.assertEqual(job["_audience"], "aion")
        self.assertEqual(list(sources.values()), [f"chatroom:{ABSENT}"])


class FollowupAndTocTests(AudienceBase):
    async def rejoin(self):
        await self.change(scenes.join, "C", r.COMPANION)
        await self.say("C", "user", "乙回来了")

    async def followup(self, room, actor):
        with patch.object(self.cr, "build_context_segments", AsyncMock(return_value=[])), \
                patch.object(self.cr, "append_now_playing_state", AsyncMock()), \
                patch.object(self.cr, "load_codex_custom_instructions", lambda: ""):
            messages = await self.cr._build_chatroom_followup_messages(room, actor, "red", WORLD, "检索回执")
        return "\n".join(str(m.get("content") or "") for m in messages)

    async def test_tool_followup_reads_only_what_the_speaker_was_present_for(self):
        await self.rejoin()
        connor = await self.followup("C", r.COMPANION)
        self.assertNotIn(ABSENT, connor)
        self.assertIn("乙回来了", connor)
        self.assertIn(ABSENT, await self.followup("C", r.PRIMARY), "本房历史按读者规则：甲当时在场")
        with self.assertRaises(r.IdentityError):
            await self.followup("A", r.PRIMARY)

    async def test_room_chapters_go_only_to_readers_present_for_the_whole_chapter(self):
        import window_toc
        await self.rejoin()
        ts = await self.created_at(ABSENT)
        async with self.database.get_db() as db:
            await window_toc.ensure_window_toc_schema(db)
            await db.execute("INSERT OR REPLACE INTO window_toc_state(scope_type,scope_id,inject_mode,revision,updated_at) "
                             "VALUES ('chatroom','C','standard',1,?)", (ts,))
            await db.execute(
                "INSERT INTO window_toc_chapters(id,scope_type,scope_id,level,chapter_no,title,summary,start_msg_id,"
                "end_msg_id,start_ts,end_ts,msg_count,status,created_at,updated_at) VALUES ('ch-absent','chatroom','C',0,1,"
                "'缺席章节','缺席章节摘要',?,?,?,?,1,'active',?,?)", (ABSENT, ABSENT, ts, ts, ts, ts))
            await db.commit()
        connor, _ = await window_toc.build_merged_background_with_revision("chatroom", "C", actor=r.COMPANION,
                                                                           timeline_messages=[])
        aion, _ = await window_toc.build_merged_background_with_revision("chatroom", "C", actor=r.PRIMARY,
                                                                         timeline_messages=[])
        self.assertNotIn("缺席章节摘要", connor)
        self.assertIn("缺席章节摘要", aion)


class RecallAudienceTests(AudienceBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.absent_ts = await self.created_at(ABSENT)
        self.secret = {"id": "mem-c", "content": "甲记得C房的暗号", "created_at": self.absent_ts + 1,
                       "source_msg_id": json.dumps([f"chatroom:{ABSENT}"])}
        await self.insert("INSERT INTO memories(id,content,type,created_at,source_msg_id) VALUES (?,?,?,?,?)",
                          (self.secret["id"], self.secret["content"], "daily", self.secret["created_at"],
                           self.secret["source_msg_id"]))

    async def test_memories_follow_sources_and_destination_members(self):
        old = {"id": "old", "content": "很早以前的事", "created_at": 1}
        later = {"id": "later", "content": "缺席之后写下的旧式记忆", "created_at": self.absent_ts + 5}
        windowed = {"id": "windowed", "content": "时间窗覆盖缺席", "created_at": self.absent_ts + 9,
                    "source_start_ts": self.absent_ts - 1, "source_end_ts": self.absent_ts + 1}
        private = {"id": "private", "content": "私聊里的事", "created_at": 2, "source_msg_id": '["private:pm"]'}
        gone = {"id": "gone", "content": "来源已删", "created_at": 3, "source_msg_id": '["chatroom:no-such"]'}
        everything = [self.secret, old, later, windowed, private, gone]
        self.assertEqual(await self.admitted("aion", everything, "B"), ["old", "private", "gone"],
                         "乙在 B 房：她缺席时的原话、以及可能取自那段时间的无来源记忆都不带")
        self.assertEqual(await self.admitted("aion", everything, "C"), [m["id"] for m in everything], "本房按读者规则")
        self.assertEqual(await self.admitted("aion", everything, None), [m["id"] for m in everything], "私聊原样")
        self.assertEqual(await self.admitted("aion", [private, old], "A"), [], "扩员房不带私聊来源和来源不明的记忆")
        # 乙离开又回到 C 房：她自己的记忆照样能带回去。
        await self.change(scenes.join, "C", r.COMPANION)
        own = {"id": "own", "content": "乙在B房记下", "created_at": 4, "source_msg_id": '["chatroom:B房旧话"]'}
        self.assertEqual(await self.admitted("connor", [own], "C"), ["own"])
        self.assertEqual(await self.admitted("connor", [own], "A"), [], "小满、小麦都没见过 B 房的话")

    async def test_group_recall_and_active_search_keep_the_absent_secret_out_of_room_b(self):
        import active_memory_search as ams
        import context_builder
        req = ams.MemorySearchRequest(query="缺席期间", history=True)
        private_hits = await ams.search_actor_memories("aion", [req])
        self.assertTrue(any(ABSENT in s for h in private_hits for s in h.sources), "甲的私聊照常能搜到")
        room_hits = await ams.search_actor_memories("aion", [req], destination="B")
        self.assertFalse(any(ABSENT in s for h in room_hits for s in h.sources))
        self.assertEqual(await ams.open_memory_source(
            "aion", f"chatroom:{ABSENT}", dest=memory_audience.Destination("B")), [])
        self.assertEqual(await ams.open_memory_source(
            "aion", "memory:mem-c", dest=memory_audience.Destination("B")), [])
        self.assertTrue(await ams.open_memory_source("aion", "memory:mem-c"))
        with patch.object(context_builder, "recall_memories", AsyncMock(return_value=([self.secret], [self.secret]))), \
                patch.object(context_builder, "build_surfacing_memories", AsyncMock(return_value=([self.secret], set()))), \
                patch.object(context_builder, "build_health_summary", AsyncMock(return_value="")):
            digest = {"is_search_needed": True, "require_detail": True, "keywords": ["暗号"], "topic": "暗号"}
            in_b = await context_builder.build_memory_blocks("暗号", [], digest_result=digest, audience=("aion", "B"))
            in_c = await context_builder.build_memory_blocks("暗号", [], digest_result=digest, audience=("aion", "C"))
        self.assertNotIn("甲记得C房的暗号", json.dumps(in_b, ensure_ascii=False, default=str))
        self.assertIn("甲记得C房的暗号", in_c["background_block"] + in_c["memory_block"])

    async def test_expanded_non_anonymous_group_recalls_safe_memories_for_legacy_and_blocks_private_or_unsourced(self):
        import chatroom
        import memory
        import memory_vectors
        from test_resident_group import PRIVATE_TEXT, TWIN

        vec = [1.0, 0.0]
        blob = memory._pack_embedding(vec)
        memory_vectors.get_vector_index().clear()
        self.addCleanup(memory_vectors.get_vector_index().clear)

        # 构造共享与非共享来源消息：
        # - A 房（原两人 + 小满 + 小麦）扩员后的共同消息
        # - S 房（另一间同样包含原两人 + 小满 + 小麦的扩员群聊）共同消息
        # - B 房（只有原两人的传统群聊）消息
        # - D 房（Lumi 单聊）消息与岚的主私聊消息
        await self.say("A", "user", "在A房约好周末去灯塔放纸船", "a-shared-1")
        await self.insert(
            "INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES('S','共同茶话会','group',1,1)"
        )
        await self.change(scenes.join, "S", GUEST)
        await self.change(scenes.join, "S", TWIN)
        await self.say("S", "user", "共同茶话会提到灯塔明信片", "s-shared-1")
        await self.say("B", "user", "B房只有原两人的灯塔暗号", "b-legacy-only")
        await self.insert(
            "INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES('D','Lumi单聊','connor_1v1',1,1)"
        )
        await self.say("D", "user", "Lumi单聊灯塔秘密", "d-lumi-dm")
        await self.insert(
            "INSERT INTO messages(id,conv_id,role,content,created_at) VALUES('pm-lighthouse','p','user','岚私聊灯塔秘密',?)",
            (self.stamp + 1,),
        )

        # 岚的主记忆库：2 条允许带入 A 房的安全共享记忆 + 3 条必须拦截的记忆（私聊、原两人群、无精确来源）。
        aion_rows = [
            ("a-ok-room", "岚记得A房约好去海边灯塔放纸船", "chatroom:A", json.dumps(["chatroom:a-shared-1"])),
            ("a-ok-cross", "岚记得共同茶话会聊过灯塔明信片", "chatroom:S", json.dumps(["chatroom:s-shared-1"])),
            ("a-block-priv", "岚私聊独家灯塔秘密记忆", "p", json.dumps(["private:pm-lighthouse"])),
            ("a-block-b", "岚在原两人B房记下的灯塔暗号", "chatroom:B", json.dumps(["chatroom:b-legacy-only"])),
            ("a-block-unsourced", "岚早期无精确来源的灯塔旧记忆", "", None),
        ]
        for idx, (mid, content, conv, src) in enumerate(aion_rows, start=1):
            await self.insert(
                "INSERT INTO memories(id,content,type,created_at,source_conv,embedding,embedding_model,keywords,importance,source_msg_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (mid, content, "daily", self.stamp + 10 + idx, conv, blob, "", "灯塔", 0.8, src),
            )

        # Lumi 的聊天室记忆库：2 条允许带入 A 房的安全共享记忆 + 3 条必须拦截的记忆（单聊、原两人群、无精确来源）。
        lumi_rows = [
            ("c-ok-room", "A", "Lumi记得A房约好去海边灯塔放纸船", json.dumps(["chatroom:a-shared-1"])),
            ("c-ok-cross", "S", "Lumi记得共同茶话会聊过灯塔明信片", json.dumps(["chatroom:s-shared-1"])),
            ("c-block-dm", "D", "Lumi单聊独家灯塔秘密记忆", json.dumps(["chatroom:d-lumi-dm"])),
            ("c-block-b", "B", "Lumi在原两人B房记下的灯塔暗号", json.dumps(["chatroom:b-legacy-only"])),
            ("c-block-unsourced", "A", "Lumi早期无精确来源的灯塔旧记忆", "[]"),
        ]
        for idx, (mid, room_id, content, src) in enumerate(lumi_rows, start=1):
            await self.insert(
                "INSERT INTO chatroom_memories(id,room_id,scope,content,keywords,importance,embedding,embedding_model,created_at,source_msg_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (mid, room_id, r.COMPANION, content, "灯塔", 0.8, blob, "", self.stamp + 20 + idx, src),
            )

        vec_mock = AsyncMock(return_value=vec)
        with patch.object(memory, "get_embedding", vec_mock), patch.object(chatroom, "get_embedding", vec_mock):
            await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@甲 @乙 还记得灯塔的事吗")))

        aion_prompt = self.frame(r.PRIMARY)["prompt"]
        lumi_prompt = self.frame(r.COMPANION)["prompt"]

        # 正向断言：岚与 Lumi 在非匿名扩员群聊中都恢复安全记忆召回（防全过滤假绿）。
        self.assertIn("[你记得的事]", aion_prompt)
        self.assertIn("岚记得A房约好去海边灯塔放纸船", aion_prompt)
        self.assertIn("岚记得共同茶话会聊过灯塔明信片", aion_prompt)
        self.assertIn("[你记得的事]", lumi_prompt)
        self.assertIn("Lumi记得A房约好去海边灯塔放纸船", lumi_prompt)
        self.assertIn("Lumi记得共同茶话会聊过灯塔明信片", lumi_prompt)

        # 反向断言：私聊记忆、单聊记忆、未在场原两人群记忆、无精确来源老记忆与全家私密上下文全部拦截。
        for forbidden in (
            "岚私聊独家灯塔秘密记忆",
            "岚在原两人B房记下的灯塔暗号",
            "岚早期无精确来源的灯塔旧记忆",
            "Lumi单聊独家灯塔秘密记忆",
            "Lumi在原两人B房记下的灯塔暗号",
            "Lumi早期无精确来源的灯塔旧记忆",
            PERCEPTION,
            PRIVATE_TEXT,
            "B房旧话",
            "C房",
        ):
            self.assertNotIn(forbidden, aion_prompt)
            self.assertNotIn(forbidden, lumi_prompt)

    async def test_scene_safe_recall_preserves_direct_limit_and_anonymous_semantics(self):
        import chatroom
        import memory
        import memory_vectors
        import resident_memory
        from test_resident_group import TWIN

        vec = [1.0, 0.0]
        blob = memory._pack_embedding(vec)
        memory_vectors.get_vector_index().clear()
        self.addCleanup(memory_vectors.get_vector_index().clear)

        topics = (
            "天文台望远镜观测记录",
            "港口夜航灯塔水纹笔记",
            "森林露营烤棉花糖趣事",
            "阁楼手绘折纸星图册",
            "海滩退潮拾取贝壳盒",
            "旧书店古籍航海日志",
            "山顶气象站风向标清单",
        )
        # 1) 新居民单聊默认上限保持 6 条（不得被压低到 5 条）。
        direct = await self.cr.create_room(self.cr.RoomCreate(
            title="小满单聊", type=scenes.DIRECT, resident=GUEST,
        ))
        direct_id = direct["id"]
        await self.say(direct_id, "user", "单聊聊起星星", "dm-star-0")
        for idx, topic in enumerate(topics, start=1):
            await self.insert(
                "INSERT INTO chatroom_memories(id,room_id,scope,content,keywords,importance,embedding,embedding_model,created_at,source_msg_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"g-dm-{idx}", direct_id, GUEST, f"星星·{topic}（小满单聊）", "星星", 0.9 - idx * 0.01,
                 blob, "", self.stamp + 30 + idx, json.dumps(["chatroom:dm-star-0"])),
            )

        # 2) 扩员群聊准备 7 条可共享记忆，分别验证岚非匿名/匿名上限（5 条）与小满匿名上限（5 条）。
        await self.say("A", "user", "大家聊聊星星计划", "a-star-0")
        for idx, topic in enumerate(topics, start=1):
            await self.insert(
                "INSERT INTO memories(id,content,type,created_at,source_conv,embedding,embedding_model,keywords,importance,source_msg_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"a-star-{idx}", f"星星·{topic}（岚共享）", "daily", self.stamp + 50 + idx, "chatroom:A",
                 blob, "", "星星", 0.9 - idx * 0.01, json.dumps(["chatroom:a-star-0"])),
            )
            await self.insert(
                "INSERT INTO chatroom_memories(id,room_id,scope,content,keywords,importance,embedding,embedding_model,created_at,source_msg_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"g-grp-{idx}", "A", GUEST, f"星星·{topic}（小满群聊）", "星星", 0.9 - idx * 0.01,
                 blob, "", self.stamp + 70 + idx, json.dumps(["chatroom:a-star-0"])),
            )

        vec_mock = AsyncMock(return_value=vec)
        with (
            patch.object(memory, "get_embedding", vec_mock),
            patch.object(chatroom, "get_embedding", vec_mock),
            patch.object(resident_memory, "get_embedding", vec_mock),
        ):
            direct_hist, _ = await chatroom.scene_group_context(
                GUEST, direct_id, scene=scenes.DIRECT, participants=(GUEST,), query_text="星星",
            )
            direct_mem_text = "\n".join(
                str(m.get("content") or "") for m in direct_hist if "[你记得的事]" in str(m.get("content") or "")
            )
            direct_lines = [line for line in direct_mem_text.splitlines() if line.startswith("- ")]
            self.assertEqual(len(direct_lines), 6, "新居民单聊默认安全召回上限应保持 6 条")

            aion_hist, _ = await chatroom.scene_group_context(
                r.PRIMARY, "A", scene=scenes.GROUP, participants=(r.PRIMARY, r.COMPANION, GUEST, TWIN), query_text="星星",
            )
            aion_lines = [
                line
                for m in aion_hist if "[你记得的事]" in str(m.get("content") or "")
                for line in str(m.get("content") or "").splitlines() if line.startswith("- ")
            ]
            self.assertEqual(len(aion_lines), 5, "岚在扩员群聊中的安全召回上限应保持 5 条")

            anon_session = {
                "active": True,
                "started_seq": 0,
                "aliases": {"user": "匿名甲", r.PRIMARY: "匿名乙", r.COMPANION: "匿名丙", GUEST: "匿名丁", TWIN: "匿名戊"},
            }
            anon_hist, _ = await chatroom.scene_group_context(
                GUEST, "A", scene=scenes.GROUP, participants=(r.PRIMARY, r.COMPANION, GUEST, TWIN),
                query_text="星星", anonymous_session=anon_session,
            )
            anon_prompt = "\n".join(str(m.get("content") or "") for m in anon_hist)
            anon_lines = [
                line
                for m in anon_hist if "[你记得的事]" in str(m.get("content") or "")
                for line in str(m.get("content") or "").splitlines() if line.startswith("- ")
            ]
            self.assertEqual(len(anon_lines), 5, "匿名讨论保持 5 条安全召回上限")
            self.assertIn("[群聊说明 - 匿名讨论]", anon_prompt)
            self.assertNotIn("参与者：用户（读者）", anon_prompt)


class SourceNameTests(AudienceBase):
    async def test_memory_sources_show_resident_names_never_stable_ids(self):
        import chatroom
        import memory
        from routes import memories, memory_library
        await self.say("A", GUEST, "小满带了标本", "guest-line")
        with patch.object(chatroom, "get_embedding", AsyncMock(return_value=None)):
            mem_id = await chatroom.save_chatroom_memory(room_id="A", scope=r.COMPANION, content="聊到标本",
                                                         keywords="标本", source_msg_id='["chatroom:guest-line"]')
        await self.insert("INSERT INTO memories(id,content,type,created_at,source_msg_id) VALUES "
                          "('aion-guest','聊到标本','daily',1,'[\"chatroom:guest-line\"]')")
        source = await self.cr.get_memory_source(mem_id)
        self.assertEqual([(m["role"], m["name"]) for m in source["messages"]], [("assistant", "小满")])
        main = await memories.get_memory_source("aion-guest")
        self.assertEqual([(m["role"], m["name"]) for m in main["messages"]], [("assistant", "小满")])
        library = await memory_library.memory_sources("chatroom", mem_id, page=1, limit=50)
        evidence = [
            await chatroom.fetch_chatroom_source_details([{"id": mem_id, "content": "聊到标本",
                                                           "source_msg_id": '["chatroom:guest-line"]'}], ["标本"]),
            await memory.fetch_source_details([{"id": "aion-guest", "content": "聊到标本",
                                                "source_msg_id": '["chatroom:guest-line"]'}], ["标本"]),
        ]
        self.assertEqual([(m["name"], m["speaker"]) for m in library["messages"]], [("小满", "小满")])
        dumped = json.dumps([source, main, evidence], ensure_ascii=False)
        self.assertNotIn(GUEST, dumped)
        self.assertIn("小满", evidence[0])
        self.assertIn("小满", evidence[1])


class TriggerAndRosterTests(AudienceBase):
    async def test_first_reply_after_joining_uses_only_visible_messages_and_keeps_its_note(self):
        import resident_memory
        seen = []
        real = resident_memory.scene_memories

        async def spy(actor, room_id, query_text, **kwargs):
            seen.append(query_text)
            return await real(actor, room_id, query_text, **kwargs)

        self.script[GUEST] = "很高兴加入大家！[MEMORY:刚进房记下的第一件事]"
        with patch.object(resident_memory, "scene_memories", spy), \
                patch.object(resident_memory, "get_embedding", AsyncMock(return_value=None)):
            await self.drain(self.cr.reply_once("A", self.cr.ReplyOnceTrigger(speaker=GUEST)))
        self.assertEqual(seen, [""], "加入前的话不作查询词")
        [(reply_id, _, text)] = await self.replies("A")
        self.assertEqual(text, "很高兴加入大家！")
        async with self.database.get_db() as db:
            notes = await (await db.execute("SELECT content, source_msg_id, source_start_ts, source_end_ts "
                                            "FROM chatroom_memories WHERE scope=?", (GUEST,))).fetchall()
        self.assertEqual([(n[0], json.loads(n[1])) for n in notes], [("刚进房记下的第一件事", [f"chatroom:{reply_id}"])])
        self.assertIsNotNone(notes[0][2])
        self.assertEqual(notes[0][2], notes[0][3])

    async def test_a_speaker_removed_mid_turn_does_not_cancel_the_others(self):
        provider = self.cr.stream_ai

        async def leaving(messages, model, meta=None, *args, **kwargs):
            actor = ((meta or {}).get("_room_log") or {}).get("actor")
            if actor == GUEST:
                await self.change(scenes.leave, "A", GUEST)
            async for chunk in provider(messages, model, meta, *args, **kwargs):
                yield chunk

        with patch.object(self.cr, "stream_ai", leaving):
            events = await self.drain(self.cr.send_message("A", self.cr.MsgSend(content="@小满 @甲 你们都说说")))
        self.assertEqual([row[1] for row in await self.replies("A")], [r.PRIMARY])
        self.assertEqual([f["actor"] for f in self.frames], [GUEST, r.PRIMARY])
        self.assertIn({"type": "resident_done", "message": None, "sender": GUEST}, events)
        async with self.database.get_db() as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "chatroom_member_revoked"):
                await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) "
                                 "VALUES ('late','A',?,'离开后补写',1)", (GUEST,))

    async def test_a_roster_change_in_an_original_pair_room_lets_the_next_speaker_continue(self):
        provider = self.cr.stream_ai

        async def joining(messages, model, meta=None, *args, **kwargs):
            if ((meta or {}).get("_room_log") or {}).get("actor") == r.PRIMARY:
                await self.change(scenes.join, "B", GUEST)
            async for chunk in provider(messages, model, meta, *args, **kwargs):
                yield chunk

        with patch.object(self.cr, "stream_ai", joining):
            events = await self.drain(self.cr.send_message("B", self.cr.MsgSend(content="你们好")))
        self.assertEqual([row[1] for row in await self.replies("B")], [r.COMPANION])
        self.assertIn({"type": "aion_done", "message": None, "sender": r.PRIMARY}, events)
        self.assertNotIn(PERCEPTION, self.frame(r.COMPANION)["prompt"], "有人加入后，后面的人按扩员房的范围回复")

    async def test_never_joined_writer_is_refused_and_old_trigger_is_refreshed(self):
        import scene_migration
        raw = "INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?, 'B', ?, '裸写', 1)"
        async with self.database.get_db() as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "chatroom_member_revoked"):
                await db.execute(raw, ("raw-1", GUEST))
            # 早先版本装的断言只拦曾入房者；已迁移的库启动时按本版刷新。
            await db.execute("DROP TRIGGER trg_chatroom_messages_revoked")
            await db.execute(scene_migration.REVOKED_TRIGGER.replace(
                "EXISTS (SELECT 1 FROM chatroom_members WHERE room_id = NEW.room_id)",
                "EXISTS (SELECT 1 FROM chatroom_members WHERE room_id = NEW.room_id AND member_id = NEW.sender)"))
            await db.commit()
            await db.execute(raw, ("raw-2", GUEST))
            await db.rollback()
            self.assertEqual((await scene_migration.migrate(db))["status"], "ready")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "chatroom_member_revoked"):
                await db.execute(raw, ("raw-3", GUEST))

