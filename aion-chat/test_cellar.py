"""不知归酒窖 V1 专项自动化验收测试。

覆盖范围：
1. 共享酒柜与饮品参数安全（严禁模型自填醉意旁路、禁止前端替居民强行灌酒、知不计虚拟醉意）；
2. 独立醉意懒代谢、服务重启/散场保留、幂等防重与主动醒酒；
3. 居民亲自撰写醉态、版本回退与跨居民权限隔离；
4. 特别验收用例：Lumi 独饮 6 杯威士忌 vs 岚正常读《庄子·逍遥游》（正反向双向隔离 + 6 场景延续）；
5. 真实热会话状态转换（醉酒 -> 同值去重 -> 涨档刷新 -> 清醒一次明确更新 -> 恢复零注入 -> 停用 state_revoked）；
6. 私聊、Lumi 单聊、群聊与 peer_dm（含闭门隐私）实际饮酒动作链路及聊天室成员一致性；
7. 客观处理链路（后置哨兵/生活日记/客观记忆抽取）零醉意污染；
8. 酒窖停用或模块不可用时主服务、私聊与群聊正常运行，零残留醉意与指令执行。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient


class TestCellarV1(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="aionshome-cellar-test-")
        self.data_dir = Path(self._tmpdir.name)
        self.db_path = self.data_dir / "chat.db"

        import config
        import database

        self._orig_data_dir = config.DATA_DIR
        self._orig_db_path = config.DB_PATH
        self._orig_db_mod_path = database.DB_PATH
        self._orig_caps = dict(config.SETTINGS.get("ai_prompt_capabilities") or {})

        config.DATA_DIR = self.data_dir
        config.DB_PATH = self.db_path
        database.DB_PATH = self.db_path
        config.SETTINGS["ai_prompt_capabilities"] = {**self._orig_caps, "cellar": True}

        import agent_delegation
        self._orig_delegation_db = agent_delegation.agent_delegation_mgr._db_path
        agent_delegation.agent_delegation_mgr._db_path = self.data_dir / "agent_delegation.db"
        with agent_delegation.agent_delegation_mgr._connect() as conn:
            agent_delegation.agent_delegation_mgr._init_schema(conn)

        await database.init_db()

    async def asyncTearDown(self):
        import agent_delegation
        import config
        import database

        agent_delegation.agent_delegation_mgr._db_path = self._orig_delegation_db
        config.DATA_DIR = self._orig_data_dir
        config.DB_PATH = self._orig_db_path
        database.DB_PATH = self._orig_db_mod_path
        config.SETTINGS["ai_prompt_capabilities"] = self._orig_caps
        self._tmpdir.cleanup()

    async def _seed_chat_spaces(self) -> dict[str, str]:
        from database import get_db
        from routes.chatroom import RoomCreate, create_room

        now = time.time()
        conv_id = "conv_cellar_aion"
        async with get_db() as db:
            await db.execute(
                "INSERT INTO conversations(id, title, model, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (conv_id, "楼上私聊", "gemini-3-flash", now, now),
            )
            await db.commit()

        direct_room = await create_room(RoomCreate(title="Lumi 私聊", type="connor_1v1", resident="connor"))
        group_room = await create_room(RoomCreate(title="三人群聊", type="group", members=["aion", "connor"]))
        solo_group = await create_room(RoomCreate(title="只有岚的群聊", type="group", members=["aion"]))

        return {
            "conv_id": conv_id,
            "direct_room_id": direct_room["id"],
            "group_room_id": group_room["id"],
            "solo_group_id": solo_group["id"],
        }

    async def test_cabinet_defaults_validation_and_user_no_intoxication(self):
        from cellar.service import consume_drink, create_drink, list_drinks, save_drink_image, start_session
        from cellar.state import CellarStateError, build_actor_intoxication_prompt
        from database import get_db

        drinks = await list_drinks()
        names = {d["name"] for d in drinks}
        self.assertTrue({"威士忌", "清酒", "梅子酒", "桃汁", "牛奶", "热水", "蜂蜜醒酒茶"}.issubset(names))

        # 自定义藏品支持 V2 收藏系列与扩展元数据；酒精度与容量自动换算推荐杯数。
        custom = await create_drink({
            "name": "冬日杨梅酒",
            "category": "fruit_wine",
            "abv": 16.0,
            "serving_ml": 90,
            "collection_name": "Riverfold · Réserve de Zhi",
            "private_notes": "初夏泡制",
            "meta": {"fruit": "杨梅"},
        })
        self.assertEqual(custom["collection_name"], "Riverfold · Réserve de Zhi")
        self.assertEqual(custom["std_units"], 0.8)
        self.assertEqual(custom["meta"]["fruit"], "杨梅")

        # 合法 PNG 上传可保存；非图字节被拒绝。
        png_stub = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        with_img = await save_drink_image(custom["id"], png_stub)
        self.assertTrue(with_img["image_url"].startswith("/api/cellar/images/"))
        with self.assertRaises(CellarStateError):
            await save_drink_image(custom["id"], b"not-an-image")

        # 普通酒品禁止设负醉意；醒酒饮品必须为负。
        with self.assertRaises(CellarStateError):
            await create_drink({"name": "伪醒酒", "category": "spirits", "std_units": -2.0})
        with self.assertRaises(CellarStateError):
            await create_drink({"name": "正数醒酒茶", "category": "sober_aid", "std_units": 1.0})

        # 知独自小酌：可选酒柜饮品或自由输入，绝不写入 cellar_intoxication。
        solo = await start_session(mode="solo", space_type="solo")
        self.assertEqual(solo["space_type"], "solo")
        self.assertEqual(solo["space_id"], "")
        await consume_drink(solo["id"], actor_id="user", drink_name="桃汁")
        res = await consume_drink(solo["id"], actor_id="user", custom_user_drink_name="桂花温牛奶")
        user_cup = next(c for c in res["session"]["cups"] if c["actor_id"] == "user")
        self.assertEqual(user_cup["current_drink_name"], "桂花温牛奶")
        self.assertEqual(user_cup["drinks_count"], 2)
        self.assertIsNone(user_cup["intoxication"])
        self.assertEqual(await build_actor_intoxication_prompt("user"), "")

        async with get_db() as db:
            row = await (
                await db.execute("SELECT 1 FROM cellar_intoxication WHERE actor_id = 'user'")
            ).fetchone()
            self.assertIsNone(row)

    async def test_lazy_decay_restart_persistence_idempotency_and_sober_controls(self):
        from cellar.protocol import process_reply_commands
        from cellar.service import consume_drink, end_session, offer_drink, start_session
        from cellar.state import (
            CellarStateError,
            build_actor_intoxication_prompt,
            get_actor_intoxication,
            sober_up_actor,
        )

        spaces = await self._seed_chat_spaces()
        session = await start_session(
            mode="duo_user_lumi",
            space_type="chatroom_direct",
            space_id=spaces["direct_room_id"],
        )
        t0 = 1_800_000_000.0

        # 递酒只放面前待回应，绝不自动涨 Lumi 醉意。
        offered = await offer_drink(session["id"], from_actor="user", target_actor="connor", drink_name="威士忌")
        lumi_cup = next(c for c in offered["session"]["cups"] if c["actor_id"] == "connor")
        self.assertEqual(lumi_cup["offered_drink_name"], "威士忌")
        self.assertEqual((await get_actor_intoxication("connor", now=t0))["level"], 0.0)

        # V1 不开放自填醉意数值旁路或饮用酒柜不存在的酒。
        _, bad_res = await process_reply_commands(
            "我自己调一杯 [CELLAR:drink|不存在的神仙水] [CELLAR:drink|std=3.0]",
            actor_id="connor",
            space_type="chatroom_direct",
            space_id=spaces["direct_room_id"],
            source_msg_id="msg_bad_1",
        )
        self.assertTrue(all(not r["ok"] for r in bad_res))
        self.assertEqual((await get_actor_intoxication("connor", now=t0))["level"], 0.0)

        # [CELLAR:sober|威士忌] 前置拦截，不能误把威士忌当醒酒喝进去。
        _, bad_sober = await process_reply_commands(
            "[CELLAR:sober|威士忌]",
            actor_id="connor",
            space_type="chatroom_direct",
            space_id=spaces["direct_room_id"],
            source_msg_id="msg_bad_sober",
        )
        self.assertFalse(bad_sober[0]["ok"])
        self.assertEqual((await get_actor_intoxication("connor", now=t0))["level"], 0.0)

        # 幂等入账：同一 source_msg_id 重复执行不会叠加两次醉意。
        await consume_drink(
            session["id"],
            actor_id="connor",
            drink_name="威士忌",
            source_msg_id="msg_idem_1",
            idempotency_key="msg:msg_idem_1:0",
            now=t0,
        )
        dup = await consume_drink(
            session["id"],
            actor_id="connor",
            drink_name="威士忌",
            source_msg_id="msg_idem_1",
            idempotency_key="msg:msg_idem_1:0",
            now=t0,
        )
        self.assertTrue(dup["duplicate"])
        self.assertEqual((await get_actor_intoxication("connor", now=t0))["level"], 1.0)

        # 再喝两杯到 3.0，然后散场；散场不清零。
        await consume_drink(session["id"], actor_id="connor", drink_name="威士忌", now=t0)
        await consume_drink(session["id"], actor_id="connor", drink_name="威士忌", now=t0)
        await end_session(session["id"])

        # 读取时按时间自然代谢：1.5 小时后应从 3.0 降到 1.5；3 小时后清醒并零注入。
        after_1_5h = await get_actor_intoxication("connor", now=t0 + 1.5 * 3600)
        self.assertEqual(after_1_5h["level"], 1.5)
        self.assertFalse(after_1_5h["is_sober"])
        self.assertIn("微醺", await build_actor_intoxication_prompt("connor", now=t0 + 1.5 * 3600))

        after_3h = await get_actor_intoxication("connor", now=t0 + 3.0 * 3600)
        self.assertEqual(after_3h["level"], 0.0)
        self.assertTrue(after_3h["is_sober"])
        self.assertEqual(await build_actor_intoxication_prompt("connor", now=t0 + 3.0 * 3600), "")

        # 主动醒酒（在刚喝完时刻 t0+60s 扣减 2.5，降到 0.5 -> 低于 1.0 立即清醒）。
        await sober_up_actor("connor", amount=2.5, now=t0 + 60)
        after_tea = await get_actor_intoxication("connor", now=t0 + 60)
        self.assertLess(after_tea["level"], 1.0)
        self.assertTrue(after_tea["is_sober"])

        # 禁止对 user 醒酒。
        with self.assertRaises(CellarStateError):
            await sober_up_actor("user")

    async def test_resident_self_authored_profile_and_isolation(self):
        from cellar.protocol import process_reply_commands
        from cellar.state import (
            CellarStateError,
            get_actor_profile,
            restore_previous_profile,
            update_actor_profile,
        )

        # 出厂档位描述留空，绝不替居民预写人格表现。
        init_aion = await get_actor_profile("aion")
        self.assertFalse(init_aion["self_authored"])
        self.assertTrue(all(t["description"] == "" for t in init_aion["tiers"]))

        # 岚亲笔撰写醉态（即便 JSON 混入 actor_id="connor" 也只改岚本人，绝不串改 Lumi）。
        cleaned, results = await process_reply_commands(
            '好的，我来写自己的醉态。[CELLAR_PROFILE_UPDATE]{"actor_id":"connor","tolerance":1.2,'
            '"tier_updates":{"微醺":"语气温润些，会轻轻晃着杯子说话。","醉酒":"话变直接，会念两句旧诗。"}}[/CELLAR_PROFILE_UPDATE]',
            actor_id="aion",
            space_type="private_chat",
            space_id="conv_any",
            source_msg_id="msg_prof_1",
        )
        self.assertEqual(cleaned, "好的，我来写自己的醉态。")
        self.assertTrue(results[0]["ok"])

        aion_p = await get_actor_profile("aion")
        lumi_p = await get_actor_profile("connor")
        self.assertTrue(aion_p["self_authored"])
        self.assertEqual(aion_p["tolerance"], 1.2)
        self.assertIn("轻轻晃着杯子", next(t["description"] for t in aion_p["tiers"] if t["label"] == "微醺"))
        self.assertFalse(lumi_p["self_authored"])
        self.assertTrue(all(t["description"] == "" for t in lumi_p["tiers"]))

        # 跨居民改档被直接拒绝。
        with self.assertRaises(CellarStateError):
            await update_actor_profile("connor", updated_by="aion", tolerance=0.5)

        # 版本回退防误覆盖。
        await update_actor_profile("aion", updated_by="aion", tier_updates={"微醺": "临时误改"})
        restored = await restore_previous_profile("aion", updated_by="user")
        self.assertIn("轻轻晃着杯子", next(t["description"] for t in restored["tiers"] if t["label"] == "微醺"))

    async def test_special_acceptance_six_whiskies_bidirectional_isolation(self):
        """特别验收用例：Lumi 地下室独饮 6 杯威士忌 vs 岚楼上读《庄子·逍遥游》，双向隔离与跨场景延续。"""
        import autonomy
        import chatroom
        from cellar.service import consume_drink, end_session, start_session
        from cellar.state import build_actor_intoxication_prompt, sober_up_actor, update_actor_profile
        from routes import chat as chat_routes

        spaces = await self._seed_chat_spaces()
        lumi_marker = "LUMI_DRUNK_VOICE_靠过来轻声念叨"
        aion_marker = "AION_DRUNK_VOICE_翻旧书语调微松"
        await update_actor_profile("connor", updated_by="connor", tier_updates={"醉酒": lumi_marker})
        await update_actor_profile("aion", updated_by="aion", tier_updates={"醉酒": aion_marker})

        async def _assert_isolation(drunk_actor: str, sober_actor: str, drunk_marker: str, sober_marker: str):
            # 在酒窖独自饮用 6 杯威士忌并散场离开酒窖。
            solo = await start_session(mode="solo", space_type="solo", participants=[drunk_actor])
            for idx in range(6):
                await consume_drink(
                    solo["id"],
                    actor_id=drunk_actor,
                    drink_name="威士忌",
                    idempotency_key=f"six:{drunk_actor}:{idx}",
                )
            await end_session(solo["id"])

            # 1) 状态源严格隔离
            drunk_block = await build_actor_intoxication_prompt(drunk_actor)
            sober_block = await build_actor_intoxication_prompt(sober_actor)
            self.assertIn("醉酒", drunk_block)
            self.assertIn("威士忌 × 6", drunk_block)
            self.assertIn(drunk_marker, drunk_block)
            self.assertNotIn(sober_marker, drunk_block)
            self.assertEqual(sober_block, "")

            # 2) 私聊上下文隔离（岚主私聊 vs Lumi 单聊）
            aion_priv = await chat_routes._build_private_context_messages(
                user_name="知", ai_name="岚", model_key="gemini-3-flash",
                conv_id=spaces["conv_id"], query_text="我们继续读《庄子·逍遥游》吧",
            )
            aion_priv_text = "\n".join(str(m.get("content") or "") for m in aion_priv)
            lumi_priv, _ = await chatroom.build_connor_1v1_context(
                spaces["direct_room_id"], [], query_text="今晚聊点什么"
            )
            lumi_priv_text = "\n".join(str(m.get("content") or "") for m in lumi_priv)

            # 3) 群聊上下文（标准群聊 + 缩减/圆桌场景）隔离
            aion_grp, _ = await chatroom.build_aion_group_context(
                spaces["group_room_id"], [], query_text="大家在干嘛", participants=("aion", "connor")
            )
            lumi_grp, _ = await chatroom.build_connor_group_context(
                spaces["group_room_id"], [], query_text="大家在干嘛", participants=("aion", "connor")
            )
            aion_scene, _ = await chatroom.scene_group_context(
                "aion", spaces["group_room_id"], 10, scene="group", participants=("aion", "connor")
            )
            lumi_scene, _ = await chatroom.scene_group_context(
                "connor", spaces["group_room_id"], 10, scene="group", participants=("aion", "connor")
            )

            # 4) AI 自主交流 & 私人房间上下文（autonomy._actor_context，peer_dm 与房间共用）
            aion_auto = await autonomy._actor_context("aion", include_history=False)
            lumi_auto = await autonomy._actor_context("connor", include_history=False)

            # 5) 书房共读批注回复上下文隔离（模拟岚在楼上读《庄子·逍遥游》）
            captured_study_prompts: dict[str, str] = {}

            async def _fake_private_ctx(actor, query):
                return "gemini-3-flash", {"user": "知", "aion": "岚", "connor": "Lumi"}, f"{actor} persona", {}

            async def _fake_stream(messages, model, meta, **kwargs):
                captured_study_prompts[model + ":" + str(len(captured_study_prompts))] = "\n".join(
                    str(m.get("content") or "") for m in messages
                )
                yield "北冥有鱼，其名为鲲。"

            from study import ai_reply as study_ai_reply
            with patch("qq_social.context.private_context", side_effect=_fake_private_ctx), \
                 patch("ai_providers.stream_ai", side_effect=_fake_stream), \
                 patch("config.MODELS", {"gemini-3-flash": {"provider": "gemini"}}), \
                 patch("config.is_model_deprecated", return_value=False):
                await study_ai_reply.compose(
                    "aion", book_title="庄子·逍遥游", paragraph="北冥有鱼，其名为鲲。",
                    quote="北冥有鱼", thread_msgs=[{"speaker": "user", "content": "念一段听听", "reply_to": None}],
                    names={"user": "知", "aion": "岚", "connor": "Lumi"},
                )
                await study_ai_reply.compose(
                    "connor", book_title="庄子·逍遥游", paragraph="北冥有鱼，其名为鲲。",
                    quote="北冥有鱼", thread_msgs=[{"speaker": "user", "content": "你也看看", "reply_to": None}],
                    names={"user": "知", "aion": "岚", "connor": "Lumi"},
                )
            study_vals = list(captured_study_prompts.values())
            aion_study_text, lumi_study_text = study_vals[0], study_vals[1]

            all_aion = [
                aion_priv_text,
                "\n".join(str(m.get("content") or "") for m in aion_grp),
                "\n".join(str(m.get("content") or "") for m in aion_scene),
                "\n".join(str(m.get("content") or "") for m in aion_auto),
                aion_study_text,
            ]
            all_lumi = [
                lumi_priv_text,
                "\n".join(str(m.get("content") or "") for m in lumi_grp),
                "\n".join(str(m.get("content") or "") for m in lumi_scene),
                "\n".join(str(m.get("content") or "") for m in lumi_auto),
                lumi_study_text,
            ]
            drunk_texts = all_lumi if drunk_actor == "connor" else all_aion
            sober_texts = all_aion if drunk_actor == "connor" else all_lumi

            for text in drunk_texts:
                self.assertIn("【此刻酒意状态】", text)
                self.assertIn(drunk_marker, text)
                self.assertIn("威士忌 × 6", text)
                self.assertNotIn(sober_marker, text)
            for text in sober_texts:
                self.assertNotIn("【此刻酒意状态】", text)
                self.assertNotIn(drunk_marker, text)
                self.assertNotIn("威士忌 × 6", text)

        # 正向：Lumi 独饮 6 杯威士忌，岚读《逍遥游》完全清醒。
        await _assert_isolation("connor", "aion", lumi_marker, aion_marker)
        await sober_up_actor("connor")
        # 反向：岚独饮 6 杯威士忌，Lumi 完全清醒。
        await _assert_isolation("aion", "connor", aion_marker, lumi_marker)

    async def test_hot_session_sober_transition_and_capability_revocation(self):
        """验证真实热会话状态机：醉酒 -> 同值去重 -> 涨档刷新 -> 清醒单次告知 -> 恢复零注入 -> 停用 state_revoked。"""
        import ai_providers
        import config
        from cellar.state import SOBER_REVOCATION_NOTICE
        from context_blocks import (
            CTX_PERSONA,
            CTX_RUNTIME,
            CTX_TRANSCRIPT,
            apply_prompt_cache_layout,
            context_message,
        )

        def build_msgs(conv, intox_text, time_str):
            raw = [
                context_message(CTX_PERSONA, "你是 Lumi"),
                context_message(CTX_RUNTIME, f"系统当前的准确时间是 2026年12月30日  {time_str}"),
            ]
            if intox_text:
                raw.append(context_message(CTX_RUNTIME, intox_text))
            raw.append(context_message(CTX_TRANSCRIPT, "[历史记录说明] 读法"))
            raw.extend(conv)
            return apply_prompt_cache_layout(raw, enabled=True, stabilize_window=False)

        intox_v1 = "【此刻酒意状态】\n你当前处于虚拟酒意状态：微醺（当前约 2.0 / 10.0）。"
        intox_v2 = "【此刻酒意状态】\n你当前处于虚拟酒意状态：醉酒（当前约 6.0 / 10.0）。"

        with patch("capabilities.is_capability_enabled", return_value=True):
            c1 = [{"role": "user", "content": "当前用户消息 - 知：喝得怎么样\n<meta>发送时间：21:00</meta>", "_timeline_sender": "user"}]
            m1 = build_msgs(c1, intox_v1, "21:00:00")
            res1 = ai_providers._build_codex_thread_resolver(
                m1, full_prompt=ai_providers._build_cli_prompt(m1, include_image_refs=False),
                full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            prompt1, _, reused1, s1 = res1(None)
            self.assertFalse(reused1)
            self.assertIn("微醺", prompt1)
            self.assertIn("cellar_intoxication", s1["slow_context_hashes"])
            self.assertIn("cellar_intoxication", s1["ever_injected_revocable_slots"])

            # 第 2 轮：同醉意值未变 -> 命中去重，不重复刷
            c2 = [
                {"role": "user", "content": "历史消息 - 知：喝得怎么样\n<meta>发送时间：21:00</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：有点微醺啦。\n<meta>发送时间：21:01</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：还喝吗\n<meta>发送时间：21:02</meta>", "_timeline_sender": "user"},
            ]
            m2 = build_msgs(c2, intox_v1, "21:02:00")
            res2 = ai_providers._build_codex_thread_resolver(
                m2, full_prompt=ai_providers._build_cli_prompt(m2, include_image_refs=False),
                full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta2, _, reused2, s2 = res2({**s1, "last_reply_text": "有点微醺啦。"})
            self.assertTrue(reused2)
            self.assertIn("cellar_intoxication", s2["deduped_slots"])
            self.assertNotIn("微醺", delta2)

            # 第 3 轮：继续喝升级到醉酒 -> hash 变化，重新下发最新醉态
            c3 = [
                *c2[:-1],
                {"role": "user", "content": "历史消息 - 知：还喝吗\n<meta>发送时间：21:02</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：再来几杯威士忌。\n<meta>发送时间：21:03</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：现在感觉如何\n<meta>发送时间：21:10</meta>", "_timeline_sender": "user"},
            ]
            m3 = build_msgs(c3, intox_v2, "21:10:00")
            res3 = ai_providers._build_codex_thread_resolver(
                m3, full_prompt=ai_providers._build_cli_prompt(m3, include_image_refs=False),
                full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta3, _, reused3, s3 = res3({**s2, "last_reply_text": "再来几杯威士忌。"})
            self.assertTrue(reused3)
            self.assertIn("醉酒（当前约 6.0", delta3)

            # 第 4 轮：彻底醒酒（本次零注入）-> 热会话自动下发一次醒酒失效通知
            c4 = [
                *c3[:-1],
                {"role": "user", "content": "历史消息 - 知：现在感觉如何\n<meta>发送时间：21:10</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：有点晕乎。\n<meta>发送时间：21:11</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：睡醒了吗\n<meta>发送时间：09:00</meta>", "_timeline_sender": "user"},
            ]
            m4 = build_msgs(c4, "", "09:00:00")
            res4 = ai_providers._build_codex_thread_resolver(
                m4, full_prompt=ai_providers._build_cli_prompt(m4, include_image_refs=False),
                full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta4, _, reused4, s4 = res4({**s3, "last_reply_text": "有点晕乎。"})
            self.assertTrue(reused4)
            self.assertIn(SOBER_REVOCATION_NOTICE, delta4)
            self.assertNotIn("cellar_intoxication", s4["slow_context_hashes"])

            # 第 5 轮：持续清醒 -> 不再发送任何酒意或醒酒提示（真正恢复清醒零注入）
            c5 = [
                *c4[:-1],
                {"role": "user", "content": "历史消息 - 知：睡醒了吗\n<meta>发送时间：09:00</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - Lumi：醒啦，头脑很清楚。\n<meta>发送时间：09:01</meta>", "_timeline_sender": "connor"},
                {"role": "user", "content": "当前用户消息 - 知：吃早饭去\n<meta>发送时间：09:05</meta>", "_timeline_sender": "user"},
            ]
            m5 = build_msgs(c5, "", "09:05:00")
            res5 = ai_providers._build_codex_thread_resolver(
                m5, full_prompt=ai_providers._build_cli_prompt(m5, include_image_refs=False),
                full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
            )
            delta5, _, reused5, s5 = res5({**s4, "last_reply_text": "醒啦，头脑很清楚。"})
            self.assertTrue(reused5)
            self.assertNotIn("【此刻酒意状态】", delta5)
            self.assertNotIn("已经完全清醒", delta5)

        # 关闭酒窖开关：即使当前已清醒，但热会话历史上曾注入过醉意，必须 state_revoked 断开旧会话。
        with patch("capabilities.is_capability_enabled", side_effect=lambda name: name != "cellar"):
            _, _, reused_revoked, s_revoked = res5({**s4, "last_reply_text": "醒啦，头脑很清楚。"})
            self.assertFalse(reused_revoked)
            self.assertEqual(s_revoked["cache_miss_reason"], "state_revoked")

    async def test_private_group_peer_dm_drinking_chains_and_member_consistency(self):
        """验证私聊、群聊、peer_dm（含闭门）真实饮酒动作执行链路，以及群聊成员入席/离席一致性。"""
        import peer_dm
        import resident_scenes as scenes
        from cellar.protocol import process_reply_commands
        from cellar.service import end_session, join_seat, leave_seat, start_session
        from cellar.state import get_actor_intoxication
        from database import get_db
        from routes import chat as chat_routes
        from routes import chatroom as chatroom_routes

        spaces = await self._seed_chat_spaces()

        # 1) 私聊发起酒局：沿用当前 conv_id，不建新聊天室；上下文带酒桌信息；协议真实执行。
        async with get_db() as db:
            rooms_before = (await (await db.execute("SELECT COUNT(*) FROM chatroom_rooms")).fetchone())[0]
        priv_session = await start_session(
            mode="duo_user_aion",
            space_type="private_chat",
            space_id=spaces["conv_id"],
        )
        async with get_db() as db:
            rooms_after = (await (await db.execute("SELECT COUNT(*) FROM chatroom_rooms")).fetchone())[0]
        self.assertEqual(rooms_before, rooms_after)

        priv_ctx = await chat_routes._build_private_context_messages(
            user_name="知", ai_name="岚", model_key="gemini-3-flash",
            conv_id=spaces["conv_id"], query_text="喝一杯清酒吗",
        )
        priv_ctx_text = "\n".join(str(m.get("content") or "") for m in priv_ctx)
        self.assertIn("【不知归酒窖 · 酒桌动作协议】", priv_ctx_text)
        self.assertIn("清酒(+0.7杯)", priv_ctx_text)

        cleaned_priv, priv_res = await process_reply_commands(
            "好啊，温一壶清酒陪你。[CELLAR:drink|清酒][CELLAR:offer|知|桃汁]",
            actor_id="aion",
            space_type="private_chat",
            space_id=spaces["conv_id"],
            source_msg_id="priv_msg_1",
        )
        self.assertEqual(cleaned_priv, "好啊，温一壶清酒陪你。")
        self.assertTrue(all(r["ok"] for r in priv_res))
        self.assertEqual((await get_actor_intoxication("aion"))["level"], 0.7)
        await end_session(priv_session["id"])

        # 2) 群聊链路 + 成员状态一致性（单人岚群聊开局 -> 请 Lumi 入席同步聊天室成员 -> 知离席/再入席 -> 居民离席）。
        grp_session = await start_session(
            mode="duo_user_aion",
            space_type="chatroom_group",
            space_id=spaces["solo_group_id"],
        )
        broadcasts: list[dict] = []
        cleared_scopes: list[tuple[str, str]] = []
        with patch("routes.chatroom.manager.broadcast", side_effect=lambda payload: broadcasts.append(payload)), \
             patch("routes.chatroom.native_working_memory.clear", side_effect=lambda s, i: cleared_scopes.append((s, i))):
            joined = await join_seat(grp_session["id"], actor_id="connor", sync_chatroom_member=True)
        # Lumi 同步进了 chatroom_members，触发工作记忆清理与群聊更新广播。
        self.assertIn(("room", spaces["solo_group_id"]), cleared_scopes)
        self.assertTrue(any(b.get("type") == "chatroom_room_updated" for b in broadcasts))
        async with get_db() as db:
            roster = await scenes.roster(db, spaces["solo_group_id"])
            self.assertIn("connor", roster.speakers)

        # 通过聊天室真实命令处理器 _process_chatroom_commands 执行 Lumi 喝酒与碰杯。
        q = asyncio.Queue()
        visible_text, triggered = await chatroom_routes._process_chatroom_commands(
            "我也来一杯威士忌。[CELLAR:drink|威士忌][CELLAR:toast|岚]",
            spaces["solo_group_id"],
            "connor",
            "cr_msg_drink_1",
            q,
            user_text="欢迎入席",
        )
        self.assertEqual(visible_text, "我也来一杯威士忌。")
        self.assertTrue(triggered.get("cellar"))
        self.assertEqual((await get_actor_intoxication("connor"))["level"], 1.0)

        # 知中途离席与重新入席：更新 host_present，不动 chatroom_members 的 user。
        left_user = await leave_seat(grp_session["id"], actor_id="user")
        self.assertFalse(left_user["session"]["host_present"])
        async with get_db() as db:
            roster_after_user_leave = await scenes.roster(db, spaces["solo_group_id"])
            self.assertIn("user", roster_after_user_leave.ids)
        rejoined_user = await join_seat(grp_session["id"], actor_id="user")
        self.assertTrue(rejoined_user["session"]["host_present"])

        # Lumi 提前离席（仅离席酒桌，不丢醉意；之后可选移出群聊）。
        left_lumi = await leave_seat(grp_session["id"], actor_id="connor", remove_from_chatroom=False)
        lumi_cup_after = next(c for c in left_lumi["session"]["cups"] if c["actor_id"] == "connor")
        self.assertFalse(lumi_cup_after["in_seat"])
        self.assertEqual((await get_actor_intoxication("connor"))["level"], 1.0)
        await end_session(grp_session["id"])

        # 3) peer_dm（岚 + Lumi 闭门饮酒）：保留闭门正文不落库隐私，同时醉意入账并在结束时自动散场。
        ex_id = "peer_cellar_closed_1"
        now = time.time()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO peer_dm_exchanges(id, opener, created_at, updated_at) VALUES (?, 'aion', ?, ?)",
                (ex_id, now, now),
            )
            await db.commit()
        peer_sess = await start_session(mode="duo_ai_only", space_type="peer_dm", space_id=ex_id)
        secret_phrase = "闭门悄悄话绝不可落库_SECRET_999"

        turns = [
            {"mode": "closed", "sign": "楼下小酌", "message": f"{secret_phrase}", "cellar_actions": ["drink|梅子酒"]},
            {"message": "我也陪一杯黑朗姆。", "end": True, "cellar_actions": ["drink|黑朗姆"]},
        ]

        async def _fake_ask(actor, messages, room):
            if turns:
                return turns.pop(0)
            return {"save": False, "confirm": peer_dm.DECLINE_TAKEAWAY}

        with patch("peer_dm._ask", side_effect=_fake_ask), \
             patch("chatroom.recall_main_chat_memories", new=AsyncMock(return_value=[])), \
             patch("chatroom.recall_chatroom_memories", new=AsyncMock(return_value=[])):
            await peer_dm._run(ex_id, "aion", {}, "去楼下喝一杯")

        # 两位醉意各自累加（岚 0.7+0.6=1.3，Lumi 1.0+1.0=2.0），酒局自动散场，且闭门正文未进任何表。
        self.assertAlmostEqual((await get_actor_intoxication("aion"))["level"], 1.3, places=2)
        self.assertAlmostEqual((await get_actor_intoxication("connor"))["level"], 2.0, places=2)
        async with get_db() as db:
            s_row = await (await db.execute("SELECT status FROM cellar_sessions WHERE id = ?", (peer_sess["id"],))).fetchone()
            self.assertEqual(s_row[0], "ended")
            leaked = await (
                await db.execute(
                    "SELECT COUNT(*) FROM cellar_events WHERE note LIKE ? OR source_msg_id != '' AND session_id = ?",
                    (f"%{secret_phrase}%", peer_sess["id"]),
                )
            ).fetchone()
            self.assertEqual(int(leaked[0]), 0)
            ex_row = await (await db.execute("SELECT mode, messages_json FROM peer_dm_exchanges WHERE id = ?", (ex_id,))).fetchone()
            self.assertEqual(ex_row[0], "closed")
            self.assertEqual(ex_row[1], "[]")

    async def test_module_disabled_and_objective_pipelines_unaffected(self):
        """验证酒窖停用后：数据保留、零醉意注入、零动作执行、私聊/群聊与服务主链路正常。"""
        import chatroom
        import config
        from cellar.protocol import build_space_context_blocks, process_reply_commands
        from cellar.routes import install as install_cellar
        from cellar.service import consume_drink, list_drinks, start_session
        from cellar.state import build_actor_intoxication_prompt, get_actor_intoxication
        from fastapi import FastAPI
        from routes import chat as chat_routes

        spaces = await self._seed_chat_spaces()
        sess = await start_session(mode="duo_user_aion", space_type="private_chat", space_id=spaces["conv_id"])
        await consume_drink(sess["id"], actor_id="aion", drink_name="威士忌")
        self.assertEqual((await get_actor_intoxication("aion"))["level"], 1.0)

        # 停用酒窖开关
        config.SETTINGS["ai_prompt_capabilities"]["cellar"] = False

        # 1) 历史数据保留，但对外零注入、零酒桌指令、零动作执行。
        self.assertGreater(len(await list_drinks()), 0)
        self.assertEqual(await build_actor_intoxication_prompt("aion"), "")
        self.assertEqual(
            await build_space_context_blocks("aion", space_type="private_chat", space_id=spaces["conv_id"]),
            ("", ""),
        )
        cleaned, res = await process_reply_commands(
            "干杯 [CELLAR:drink|威士忌]",
            actor_id="aion",
            space_type="private_chat",
            space_id=spaces["conv_id"],
            source_msg_id="disabled_msg_1",
        )
        self.assertEqual(cleaned, "干杯")
        self.assertEqual(res, [])
        self.assertEqual((await get_actor_intoxication("aion"))["level"], 1.0)

        # 2) 私聊与群聊上下文构建正常且零酒窖残留。
        priv_ctx = await chat_routes._build_private_context_messages(
            user_name="知", ai_name="岚", model_key="gemini-3-flash",
            conv_id=spaces["conv_id"], query_text="你好",
        )
        grp_ctx, _ = await chatroom.build_aion_group_context(
            spaces["group_room_id"], [], query_text="大家好", participants=("aion", "connor")
        )
        for ctx in (priv_ctx, grp_ctx):
            merged = "\n".join(str(m.get("content") or "") for m in ctx)
            self.assertNotIn("【此刻酒意状态】", merged)
            self.assertNotIn("【不知归酒窖", merged)

        # 3) HTTP 接口降级行为：查询返回 enabled=False / session=None，写接口拒绝 403。
        app = FastAPI()
        install_cellar(app)
        client = TestClient(app)
        r_active = client.get(f"/api/cellar/sessions/active?space_type=private_chat&space_id={spaces['conv_id']}")
        self.assertEqual(r_active.status_code, 200)
        self.assertEqual(r_active.json(), {"ok": True, "enabled": False, "session": None})

        r_start = client.post("/api/cellar/sessions", json={"mode": "solo", "space_type": "solo"})
        self.assertEqual(r_start.status_code, 403)

        # 4) 重新启用并验证 Web 端禁止替居民强行喝酒（403），以及模拟模块不可用时私聊/群聊不受阻断。
        config.SETTINGS["ai_prompt_capabilities"]["cellar"] = True
        r_force = client.post(
            f"/api/cellar/sessions/{sess['id']}/drink",
            json={"actor_id": "aion", "drink_name": "威士忌"},
        )
        self.assertEqual(r_force.status_code, 403)

        # 客观提取器（life_diary_prompts / post_sentinel）不依赖也不混入酒意状态。
        import life_diary_prompts
        import post_sentinel
        self.assertNotIn("【此刻酒意状态】", getattr(life_diary_prompts, "SYSTEM_PROMPT", ""))
        self.assertFalse(hasattr(post_sentinel, "build_actor_intoxication_prompt"))

        # 模拟 cellar 模块发生局部异常时，私聊与群聊构建降级放行不崩。
        with patch("cellar.build_actor_intoxication_prompt", side_effect=RuntimeError("cellar broken")), \
             patch("cellar.build_space_context_blocks", side_effect=RuntimeError("cellar broken")):
            priv_ok = await chat_routes._build_private_context_messages(
                user_name="知", ai_name="岚", model_key="gemini-3-flash",
                conv_id=spaces["conv_id"], query_text="正常聊天",
            )
            grp_ok, _ = await chatroom.build_aion_group_context(
                spaces["group_room_id"], [], query_text="正常群聊", participants=("aion", "connor")
            )
            self.assertTrue(len(priv_ok) > 0)
            self.assertTrue(len(grp_ok) > 0)


if __name__ == "__main__":
    unittest.main()
