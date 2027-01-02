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
from types import SimpleNamespace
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
        from cellar.schema import reset_schema_init_cache

        agent_delegation.agent_delegation_mgr._db_path = self._orig_delegation_db
        config.DATA_DIR = self._orig_data_dir
        config.DB_PATH = self._orig_db_path
        database.DB_PATH = self._orig_db_mod_path
        config.SETTINGS["ai_prompt_capabilities"] = self._orig_caps
        reset_schema_init_cache()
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

        # 本用例核对发言中的动作入账和离席保留，不模拟真实时间流逝；代谢由专项用例覆盖。
        now = time.time()
        clock = SimpleNamespace(time=lambda: now, localtime=time.localtime, strftime=time.strftime)
        self.enterContext(patch("cellar.state.time", clock))
        self.enterContext(patch("cellar.service.time", clock))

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

        async def _fake_ask(actor, messages, room, *, model=None, meta=None):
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

    async def test_profile_param_change_settles_old_intoxication_and_clamps_max_level(self):
        """复审#1：修改代谢速度前先按旧参数结算当前醉意防回算；下调上限立即截断当前读数。"""
        from cellar.service import consume_drink, start_session
        from cellar.state import get_actor_intoxication, update_actor_profile

        solo = await start_session(mode="solo", space_type="solo", participants=["connor"])
        t0 = 1_800_000_000.0
        for idx in range(3):
            await consume_drink(
                solo["id"], actor_id="connor", drink_name="威士忌",
                idempotency_key=f"r2a:{idx}", now=t0,
            )
        # 3 小时后按旧代谢率 1.0 已彻底清醒
        sober_before = await get_actor_intoxication("connor", now=t0 + 3.0 * 3600)
        self.assertEqual(sober_before["level"], 0.0)
        self.assertTrue(sober_before["is_sober"])

        # 改慢代谢速度为 0.2，绝不能把已醒的 3 杯酒回算回 2.4（微醺）
        await update_actor_profile("connor", updated_by="connor", decay_per_hour=0.2, now=t0 + 3.0 * 3600)
        after_slow = await get_actor_intoxication("connor", now=t0 + 3.0 * 3600)
        self.assertEqual(after_slow["level"], 0.0)
        self.assertTrue(after_slow["is_sober"])

        # 尚未完全醒时改代谢速度：按旧参数先结算到 0.5，再按新参数 0.2 继续慢速代谢
        t1 = t0 + 4.0 * 3600
        await update_actor_profile("connor", updated_by="connor", decay_per_hour=1.0, now=t1)
        await consume_drink(solo["id"], actor_id="connor", drink_name="威士忌", idempotency_key="r2mid", now=t1)
        await update_actor_profile("connor", updated_by="connor", decay_per_hour=0.2, now=t1 + 0.5 * 3600)
        mid_now = await get_actor_intoxication("connor", now=t1 + 0.5 * 3600)
        self.assertAlmostEqual(mid_now["level"], 0.5, places=2)
        mid_later = await get_actor_intoxication("connor", now=t1 + 1.5 * 3600)
        self.assertAlmostEqual(mid_later["level"], 0.3, places=2)

        # 下调醉意上限到 4.0 时，当前读数立即截断至 <= 4.0
        t2 = t1 + 10.0 * 3600
        for idx in range(8):
            await consume_drink(
                solo["id"], actor_id="connor", drink_name="威士忌",
                idempotency_key=f"r2b:{idx}", now=t2,
            )
        self.assertEqual((await get_actor_intoxication("connor", now=t2))["level"], 8.0)
        await update_actor_profile("connor", updated_by="connor", max_level=4.0, now=t2)
        clamped = await get_actor_intoxication("connor", now=t2)
        self.assertEqual(clamped["max_level"], 4.0)
        self.assertLessEqual(clamped["level"], 4.0)
        self.assertEqual(clamped["level"], 4.0)

    async def test_read_paths_zero_schema_checks_and_zero_writes(self):
        """复审#6：普通聊天与只读查询路径不重复建表检查，也不触发写库。"""
        import chatroom
        from cellar import schema as cellar_schema
        from cellar.protocol import build_space_context_blocks
        from cellar.state import build_actor_intoxication_prompt, get_actor_intoxication, get_actor_profile
        from database import get_db
        from routes import chat as chat_routes

        spaces = await self._seed_chat_spaces()
        async with get_db() as db:
            p_before = (await (await db.execute("SELECT COUNT(*) FROM cellar_profiles")).fetchone())[0]
            i_before = (await (await db.execute("SELECT COUNT(*) FROM cellar_intoxication")).fetchone())[0]

        schema_calls = 0
        orig_ensure = cellar_schema.ensure_cellar_tables

        async def _counted_ensure(conn):
            nonlocal schema_calls
            schema_calls += 1
            return await orig_ensure(conn)

        with patch("cellar.schema.ensure_cellar_tables", side_effect=_counted_ensure):
            await get_actor_intoxication("aion")
            await get_actor_profile("aion")
            await build_actor_intoxication_prompt("aion")
            await build_space_context_blocks("aion", space_type="private_chat", space_id=spaces["conv_id"])
            await chat_routes._build_private_context_messages(
                user_name="知", ai_name="岚", model_key="gemini-3-flash",
                conv_id=spaces["conv_id"], query_text="今天天气不错",
            )
            await chatroom.build_aion_group_context(
                spaces["group_room_id"], [], query_text="大家早安", participants=("aion", "connor")
            )

        self.assertEqual(schema_calls, 0)
        async with get_db() as db:
            p_after = (await (await db.execute("SELECT COUNT(*) FROM cellar_profiles")).fetchone())[0]
            i_after = (await (await db.execute("SELECT COUNT(*) FROM cellar_intoxication")).fetchone())[0]
        self.assertEqual(p_after, p_before)
        self.assertEqual(i_after, i_before)

    async def test_keywords_in_normal_chat_do_not_reset_hot_session(self):
        """复审#3 & 产品裁决#5：未开酒局时提到喝酒/微醺/醉意不改变能力提示词，不打断 CLI 热会话。"""
        import ai_providers
        from cellar.protocol import build_space_context_blocks
        from context_blocks import apply_prompt_cache_layout
        from routes import chat as chat_routes

        spaces = await self._seed_chat_spaces()
        ab, rt = await build_space_context_blocks(
            "aion", space_type="private_chat", space_id=spaces["conv_id"],
            query_text="今晚想喝酒微醺一下，顺便改改你的醉态设定",
        )
        self.assertEqual((ab, rt), ("", ""))

        base_m1 = await chat_routes._build_private_context_messages(
            user_name="知", ai_name="岚", model_key="gpt-5.6-sol",
            conv_id=spaces["conv_id"], query_text="晚上吃点什么好",
        )
        m1 = apply_prompt_cache_layout(
            [*base_m1, {"role": "user", "content": "当前用户消息 - 知：晚上吃点什么好\n<meta>发送时间：20:00</meta>", "_timeline_sender": "user"}],
            enabled=True, stabilize_window=False,
        )
        res1 = ai_providers._build_codex_thread_resolver(
            m1, full_prompt=ai_providers._build_cli_prompt(m1, include_image_refs=False),
            full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
        )
        _, _, reused1, s1 = res1(None)
        self.assertFalse(reused1)

        base_m2 = await chat_routes._build_private_context_messages(
            user_name="知", ai_name="岚", model_key="gpt-5.6-sol",
            conv_id=spaces["conv_id"], query_text="你平时喝酒会微醺吗？酒窖和醉意是什么感觉",
        )
        for msg in base_m2:
            self.assertNotIn("【不知归酒窖", str(msg.get("content") or ""))
            self.assertNotIn("CELLAR_PROFILE_UPDATE", str(msg.get("content") or ""))

        m2 = apply_prompt_cache_layout(
            [
                *base_m2,
                {"role": "user", "content": "历史消息 - 知：晚上吃点什么好\n<meta>发送时间：20:00</meta>", "_timeline_sender": "user"},
                {"role": "user", "content": "历史消息 - 岚：煮碗热汤面吧。\n<meta>发送时间：20:01</meta>", "_timeline_sender": "aion"},
                {"role": "user", "content": "当前用户消息 - 知：你平时喝酒会微醺吗？酒窖和醉意是什么感觉\n<meta>发送时间：20:02</meta>", "_timeline_sender": "user"},
            ],
            enabled=True, stabilize_window=False,
        )
        res2 = ai_providers._build_codex_thread_resolver(
            m2, full_prompt=ai_providers._build_cli_prompt(m2, include_image_refs=False),
            full_image_paths=(), model="gpt-5.6-sol", effort="medium", verbosity="medium", reasoning_summary="auto",
        )
        _, _, reused2, s2 = res2({**s1, "last_reply_text": "煮碗热汤面吧。"})
        self.assertTrue(reused2, f"普通聊到喝酒不应打断热会话：{s2.get('cache_miss_reason')}")

    async def test_peer_dm_start_ordering_opener_context_and_no_orphan_on_failure(self):
        """复审#5：正式 peer_dm 开局先落酒局再启动任务、保留开场说明，且首轮失败不留孤儿活跃酒局。"""
        import peer_dm
        from cellar.service import start_session
        from database import get_db

        # 1) 正常正式开局：首轮必然拿到酒桌上下文与非自主开场说明
        seen_turn0: list[str] = []
        turns = [
            {"mode": "open", "message": "来一杯吧。", "cellar_actions": ["drink|清酒"]},
            {"message": "干杯。", "end": True, "cellar_actions": []},
        ]

        async def _fake_ask_ok(actor, messages, room, *, model=None, meta=None):
            if not seen_turn0:
                seen_turn0.append("\n".join(str(m.get("content") or "") for m in messages))
            return turns.pop(0)

        with patch("peer_dm._ask", side_effect=_fake_ask_ok), \
             patch("chatroom.recall_main_chat_memories", new=AsyncMock(return_value=[])), \
             patch("chatroom.recall_chatroom_memories", new=AsyncMock(return_value=[])):
            sess = await start_session(
                mode="duo_ai_only",
                space_type="peer_dm",
                opener_context="不知归开场语_OPENER_CTX_42",
            )
            if peer_dm._running is not None:
                await asyncio.wait_for(peer_dm._running, timeout=10)

        self.assertEqual(len(seen_turn0), 1)
        self.assertIn("不知归酒窖", seen_turn0[0])
        self.assertIn("不知归开场语_OPENER_CTX_42", seen_turn0[0])
        async with get_db() as db:
            row = await (await db.execute("SELECT status, privacy_mode FROM cellar_sessions WHERE id = ?", (sess["id"],))).fetchone()
            self.assertEqual(row[0], "ended")
            self.assertEqual(row[1], "public")

        # 2) 首轮返回空对象或直接抛错：绝不残留 status='active' 的孤儿酒局
        for fail_side_effect in (AsyncMock(return_value={}), AsyncMock(side_effect=RuntimeError("model down"))):
            with patch("peer_dm._ask", side_effect=fail_side_effect), \
                 patch("chatroom.recall_main_chat_memories", new=AsyncMock(return_value=[])), \
                 patch("chatroom.recall_chatroom_memories", new=AsyncMock(return_value=[])):
                bad_sess = await start_session(mode="duo_ai_only", space_type="peer_dm")
                if peer_dm._running is not None:
                    await asyncio.wait_for(peer_dm._running, timeout=10)
            async with get_db() as db:
                row = await (await db.execute("SELECT status FROM cellar_sessions WHERE id = ?", (bad_sess["id"],))).fetchone()
                self.assertEqual(row[0], "ended")

    async def test_closed_peer_dm_hides_interactions_while_preserving_intoxication(self):
        """复审#2 & 产品裁决#4：闭门对饮隐藏递酒/拒绝/碰杯/杯中饮品与广播，且不生成公开小结，同时保留醉意延续。"""
        import peer_dm
        from cellar.service import get_session, list_sessions, overview_payload, start_session
        from cellar.state import build_actor_intoxication_prompt, get_actor_intoxication
        from database import get_db

        ws_broadcasts: list[dict] = []
        turn_prompts: list[str] = []
        turns = [
            {
                "mode": "closed",
                "sign": "闭门小酌",
                "message": "给你点了杯白兰地，我自己先喝两杯威士忌。",
                "cellar_actions": ["offer|Lumi|白兰地", "drink|威士忌", "drink|威士忌"],
            },
            {
                "message": "白兰地我先不喝了，来杯清酒碰一杯吧。",
                "end": True,
                "cellar_actions": ["decline|今晚不想喝烈酒", "toast|岚", "drink|清酒"],
            },
        ]

        async def _fake_ask(actor, messages, room, *, model=None, meta=None):
            if turns:
                turn_prompts.append("\n".join(str(m.get("content") or "") for m in messages))
                return turns.pop(0)
            return {"save": False, "confirm": peer_dm.DECLINE_TAKEAWAY}

        with patch("peer_dm._ask", side_effect=_fake_ask), \
             patch("ws.manager.broadcast", new=AsyncMock(side_effect=lambda p: ws_broadcasts.append(p))), \
             patch("chatroom.recall_main_chat_memories", new=AsyncMock(return_value=[])), \
             patch("chatroom.recall_chatroom_memories", new=AsyncMock(return_value=[])):
            sess = await start_session(mode="duo_ai_only", space_type="peer_dm", opener="aion")
            if peer_dm._running is not None:
                await asyncio.wait_for(peer_dm._running, timeout=10)

        # 闭门当场第 2 轮仅通过内存提示感知第 1 轮递酒，但结束后完全清除。
        self.assertGreaterEqual(len(turn_prompts), 2)
        self.assertIn("白兰地", turn_prompts[1])

        # 公开查询接口与总览必须彻底脱敏（无 events、无酒名、无杯数）
        pub_sess = await get_session(sess["id"])
        self.assertEqual(pub_sess["privacy_mode"], "closed")
        self.assertEqual(pub_sess["events"], [])
        for cup in pub_sess["cups"]:
            self.assertEqual(cup["current_drink_name"], "")
            self.assertEqual(cup["offered_drink_name"], "")
            self.assertEqual(cup["drinks_count"], 0)

        ended_list = await list_sessions(status="ended", limit=10)
        listed = next(s for s in ended_list if s["id"] == sess["id"])
        self.assertEqual(listed["events"], [])
        ov = await overview_payload()
        ov_state_str = json.dumps(
            {
                "residents": ov["residents"],
                "active_sessions": ov["active_sessions"],
                "recent_sessions": ov["recent_sessions"],
            },
            ensure_ascii=False,
        )
        for forbidden in ("白兰地", "今晚不想喝烈酒", "decline", "toast"):
            self.assertNotIn(forbidden, ov_state_str)

        # WS 实时广播不得泄露任何闭门酒窖事件
        cellar_ws = [p for p in ws_broadcasts if isinstance(p, dict) and p.get("type") == "cellar_updated"]
        self.assertEqual(cellar_ws, [])

        # SQLite 原始表不得残留闭门 offer/decline/toast 或饮品名/婉拒理由
        async with get_db() as db:
            bad_rows = await (
                await db.execute(
                    "SELECT COUNT(*) FROM cellar_events "
                    "WHERE session_id = ? AND (event_type IN ('offer','decline','toast') OR drink_name != '' OR note != '' OR source_msg_id != '')",
                    (sess["id"],),
                )
            ).fetchone()
            self.assertEqual(int(bad_rows[0]), 0)
            # 闭门酒局不写入任何公开聊天开席/散场消息
            priv_sys = await (await db.execute("SELECT COUNT(*) FROM messages WHERE attachments LIKE '%cellar_session_%'")).fetchone()
            cr_sys = await (await db.execute("SELECT COUNT(*) FROM chatroom_messages WHERE attachments LIKE '%cellar_session_%'")).fetchone()
            self.assertEqual(int(priv_sys[0]), 0)
            self.assertEqual(int(cr_sys[0]), 0)

        # 居民自身醉意仍正常延续，且不包含闭门酒名
        aion_intox = await get_actor_intoxication("aion", include_recent_drinks=True)
        lumi_intox = await get_actor_intoxication("connor", include_recent_drinks=True)
        self.assertAlmostEqual(aion_intox["level"], 2.0, places=2)
        self.assertAlmostEqual(lumi_intox["level"], 0.7, places=2)
        self.assertEqual(aion_intox["last_drink_name"], "")
        self.assertEqual(lumi_intox["last_drink_name"], "")
        self.assertEqual(aion_intox["recent_drinks"], [])
        self.assertIn("微醺", await build_actor_intoxication_prompt("aion"))

    async def test_paired_open_close_notices_and_selective_memory_digest_inclusion(self):
        """复审#4 & 产品裁决#3：公开酒局写入成对开席+散场小结，且仅此两类事件进入记忆整理，不放开其他系统消息。"""
        import chatroom
        import group_memory_reflect
        import memory
        import profile_audience
        from cellar.service import consume_drink, end_session, offer_drink, start_session
        from database import get_db

        spaces = await self._seed_chat_spaces()
        now = time.time()

        # 1) 私聊公开酒局：写入开席+散场成对事件，并插入一条普通无关系统消息作对照
        p_sess = await start_session(mode="duo_user_aion", space_type="private_chat", space_id=spaces["conv_id"])
        await consume_drink(p_sess["id"], actor_id="user", drink_name="桃汁")
        await consume_drink(p_sess["id"], actor_id="aion", drink_name="清酒")
        await consume_drink(p_sess["id"], actor_id="aion", drink_name="梅子酒", event_type="swap")
        await end_session(p_sess["id"])

        async with get_db() as db:
            await db.execute(
                "INSERT INTO messages(id, conv_id, role, content, attachments, created_at) VALUES (?, ?, 'system', ?, '[]', ?)",
                ("sys_unrelated_priv", spaces["conv_id"], "无关系统噪音_SHOULD_NOT_DIGEST", now + 1),
            )
            await db.execute(
                "INSERT INTO messages(id, conv_id, role, content, attachments, created_at) VALUES (?, ?, 'user', ?, '[]', ?)",
                ("u_priv_1", spaces["conv_id"], "今晚微醺聊得很开心。", now + 2),
            )
            await db.commit()
            priv_cellar_rows = await (
                await db.execute(
                    "SELECT id, content, attachments FROM messages WHERE conv_id = ? AND role = 'system' AND attachments LIKE '%cellar_session_%' ORDER BY created_at ASC",
                    (spaces["conv_id"],),
                )
            ).fetchall()

        self.assertEqual(len(priv_cellar_rows), 2)
        open_atts = json.loads(priv_cellar_rows[0][2])
        close_atts = json.loads(priv_cellar_rows[1][2])
        self.assertEqual(open_atts[0]["type"], "cellar_session_open")
        self.assertEqual(close_atts[0]["type"], "cellar_session_close")
        self.assertEqual(open_atts[0]["session_id"], p_sess["id"])
        self.assertEqual(close_atts[0]["session_id"], p_sess["id"])
        self.assertIn("清酒", priv_cellar_rows[1][1])
        self.assertIn("梅子酒", priv_cellar_rows[1][1])

        # 验证 profile_audience：user_only=False 能识别酒局事件受众，user_only=True 不把系统事件当用户证据
        async with get_db() as db:
            sids = {f"private:{priv_cellar_rows[0][0]}", f"private:{priv_cellar_rows[1][0]}", "private:u_priv_1"}
            aud_all = await profile_audience.source_audiences(db, sids, user_only=False)
            aud_user = await profile_audience.source_audiences(db, sids, user_only=True)
        self.assertEqual(set(aud_all.keys()), sids)
        self.assertEqual(set(aud_user.keys()), {"private:u_priv_1"})

        # 验证主记忆整理（memory._do_digest）把开席/散场小结送给模型，同时排除无关系统消息
        captured_prompts: list[str] = []

        class _Captured(BaseException):
            pass

        async def _fake_digest_call(messages, *args, **kwargs):
            captured_prompts.append("\n".join(str(m.get("content") or "") for m in messages))
            raise _Captured()

        with patch("memory.load_digest_anchor", return_value=0.0), \
             patch("memory.save_digest_anchor"), \
             patch("ai_providers.simple_ai_call", side_effect=_fake_digest_call), \
             patch("memory._get_active_model_and_conv", new=AsyncMock(return_value=("gemini-3-flash", spaces["conv_id"]))), \
             patch("profile_digest.prepare", new=AsyncMock(return_value=None)):
            try:
                await memory._do_digest(min_messages=1)
            except _Captured:
                pass

        self.assertTrue(captured_prompts)
        merged_main_prompt = "\n".join(captured_prompts)
        self.assertIn("不知归酒窖", merged_main_prompt)
        self.assertIn("不知归酒窖 · 开席", merged_main_prompt)
        self.assertIn("不知归酒窖 · 散场小结", merged_main_prompt)
        self.assertNotIn("无关系统噪音_SHOULD_NOT_DIGEST", merged_main_prompt)

        # 2) Lumi 单聊 + 群聊公开酒局：验证 chatroom.digest_chatroom 与 group_memory_reflect 仅纳入酒局成对事件
        d_sess = await start_session(mode="duo_user_lumi", space_type="chatroom_direct", space_id=spaces["direct_room_id"])
        await consume_drink(d_sess["id"], actor_id="connor", drink_name="黑朗姆")
        await end_session(d_sess["id"])

        g_sess = await start_session(mode="trio", space_type="chatroom_group", space_id=spaces["group_room_id"])
        await offer_drink(g_sess["id"], from_actor="user", target_actor="connor", drink_name="威士忌")
        await consume_drink(g_sess["id"], actor_id="connor", drink_name="威士忌")
        await end_session(g_sess["id"])

        from room_messages import insert_room_message
        async with get_db() as db:
            await insert_room_message(db, {
                "id": "sys_unrelated_grp",
                "room_id": spaces["group_room_id"],
                "sender": "system",
                "content": "群聊无关系统噪音_SHOULD_NOT_REFLECT",
                "created_at": time.time() + 1,
                "attachments": [],
            })
            # 补充足够条数以触发 chatroom.digest_chatroom（门槛 40 条）
            base_ts = time.time() + 2
            for idx in range(38):
                await insert_room_message(db, {
                    "id": f"cr_pad_{idx}",
                    "room_id": spaces["direct_room_id"],
                    "sender": "user" if idx % 2 == 0 else "connor",
                    "content": f"闲聊第{idx}句",
                    "created_at": base_ts + idx * 0.01,
                    "attachments": [],
                })
            await db.commit()
            loaded_msgs, _ = await group_memory_reflect._load_room_messages_in_range(
                db, spaces["group_room_id"], scope_mode="since_last",
                last_reflect_seq=0, recent_count=50,
            )

        cr_digest_prompts: list[str] = []

        async def _fake_cr_digest_call(prompt_text, *args, **kwargs):
            cr_digest_prompts.append(str(prompt_text or ""))
            raise _Captured()

        with patch("chatroom.simple_connor_cli_call", side_effect=_fake_cr_digest_call), \
             patch("profile_digest.prepare", new=AsyncMock(return_value=None)):
            try:
                await chatroom.digest_chatroom(spaces["direct_room_id"], "gemini-3-flash")
            except _Captured:
                pass

        self.assertTrue(cr_digest_prompts)
        merged_cr_prompt = "\n".join(cr_digest_prompts)
        self.assertIn("不知归酒窖", merged_cr_prompt)
        self.assertIn("黑朗姆", merged_cr_prompt)
        self.assertIn("威士忌", merged_cr_prompt)
        self.assertNotIn("群聊无关系统噪音_SHOULD_NOT_REFLECT", merged_cr_prompt)

        loaded_texts = [m["content"] for m in loaded_msgs]
        self.assertTrue(any("不知归酒窖 · 开席" in t for t in loaded_texts))
        self.assertTrue(any("不知归酒窖 · 散场小结" in t and "威士忌" in t for t in loaded_texts))
        self.assertFalse(any("群聊无关系统噪音_SHOULD_NOT_REFLECT" in t for t in loaded_texts))
        sys_item = next(m for m in loaded_msgs if m["sender"] == "system")
        self.assertEqual(
            group_memory_reflect._format_speaker_for_reflect("aion", sys_item, {}, {"aion": "岚"}),
            "不知归酒窖",
        )

    async def test_admin_sober_boundary_swap_summary_and_failure_logging(self):
        """产品裁决#2 + 顺手修两项：管理醒酒不记为喝醒酒茶、swap 纳入近期饮酒摘要、失败动作记录 error 并给反馈。"""
        from cellar.protocol import format_cellar_failure_notices, process_reply_commands
        from cellar.routes import install as install_cellar
        from cellar.service import consume_drink, start_session
        from cellar.state import build_actor_intoxication_prompt, get_actor_intoxication
        from database import get_db
        from fastapi import FastAPI
        from routes import chatroom as chatroom_routes
        from text_command_logging import extract_text_protocol_commands, finalize_text_command_records

        spaces = await self._seed_chat_spaces()
        sess = await start_session(mode="trio", space_type="chatroom_group", space_id=spaces["group_room_id"])

        # 1) swap 饮用必须纳入近期饮酒摘要
        cleaned, swap_res = await process_reply_commands(
            "换一杯清酒慢慢喝。[CELLAR:swap|清酒]",
            actor_id="aion",
            space_type="chatroom_group",
            space_id=spaces["group_room_id"],
            source_msg_id="msg_swap_1",
        )
        self.assertEqual(cleaned, "换一杯清酒慢慢喝。")
        self.assertTrue(swap_res[0]["ok"])
        aion_intox = await get_actor_intoxication("aion", include_recent_drinks=True)
        self.assertEqual(len(aion_intox["recent_drinks"]), 1)
        self.assertEqual(aion_intox["recent_drinks"][0]["drink_name"], "清酒")
        self.assertEqual(aion_intox["recent_drinks"][0]["event_type"], "swap")
        await consume_drink(sess["id"], actor_id="aion", drink_name="威士忌")
        self.assertIn("清酒", await build_actor_intoxication_prompt("aion"))

        # 2) 主人管理醒酒接口：记为 admin_sober 且 drink_id/drink_name 为空，不记为居民喝醒酒茶
        app = FastAPI()
        install_cellar(app)
        client = TestClient(app)
        r_admin = client.post("/api/cellar/residents/aion/sober", json={"session_id": sess["id"]})
        self.assertEqual(r_admin.status_code, 200)
        self.assertEqual((await get_actor_intoxication("aion"))["level"], 0.0)
        async with get_db() as db:
            ev = await (
                await db.execute(
                    "SELECT event_type, drink_id, drink_name, note FROM cellar_events WHERE actor_id = 'aion' ORDER BY created_at DESC LIMIT 1"
                )
            ).fetchone()
        self.assertEqual(ev[0], "admin_sober")
        self.assertEqual(ev[1], "")
        self.assertEqual(ev[2], "")
        self.assertIn("主人调整", ev[3])

        # 3) 失败酒窖动作：系统日志准确标为 error（绝不误记 success），且聊天室产生失败反馈
        raw_fail = "我喝一杯神奇水。[CELLAR:drink|不存在的神奇水]"
        extracted, _ = extract_text_protocol_commands(raw_fail, log_id="log_1", msg_id="m_1", turn_id="t_1")
        _, fail_results = await process_reply_commands(
            raw_fail,
            actor_id="connor",
            space_type="chatroom_group",
            space_id=spaces["group_room_id"],
            source_msg_id="m_1",
        )
        finalized = finalize_text_command_records(extracted, cellar_results=fail_results)
        self.assertEqual(len(finalized), 1)
        self.assertEqual(finalized[0]["status"], "error")
        self.assertIn("不存在的神奇水", finalized[0]["error"])
        self.assertTrue(format_cellar_failure_notices(fail_results))

        q = asyncio.Queue()
        rejected: list[str] = []
        await chatroom_routes._process_chatroom_commands(
            raw_fail,
            spaces["group_room_id"],
            "connor",
            "m_2",
            q,
            user_text="喝点什么",
            rejected_actions=rejected,
        )
        self.assertTrue(any("酒窖动作未执行" in item for item in rejected))

    async def test_memory_source_trace_finds_cellar_events_but_not_other_system_messages(self):
        """记忆原文追溯：酒局开席/散场小结可被精确追溯与保留，其他系统消息仍被排除。"""
        import aiosqlite
        import chatroom
        import memory
        import residents
        from cellar.service import consume_drink, end_session, start_session
        from database import get_db
        from memory_store import insert_actor_memory, legacy_source_selection
        from room_messages import insert_room_message
        from routes import chatroom as chatroom_routes
        from routes import memories as memories_routes

        spaces = await self._seed_chat_spaces()
        p_sess = await start_session(mode="duo_user_aion", space_type="private_chat", space_id=spaces["conv_id"])
        await consume_drink(p_sess["id"], actor_id="aion", drink_name="清酒")
        await end_session(p_sess["id"])
        d_sess = await start_session(mode="duo_user_lumi", space_type="chatroom_direct", space_id=spaces["direct_room_id"])
        await consume_drink(d_sess["id"], actor_id="connor", drink_name="黑朗姆")
        await end_session(d_sess["id"])

        now = time.time()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO messages(id, conv_id, role, content, attachments, created_at) VALUES (?, ?, 'system', ?, '[]', ?)",
                ("sys_noise_priv", spaces["conv_id"], "无关系统噪音_PRIV", now),
            )
            await insert_room_message(db, {
                "id": "sys_noise_room", "room_id": spaces["direct_room_id"], "sender": "system",
                "content": "无关系统噪音_ROOM", "created_at": now, "attachments": [],
            })
            priv_close = (await (await db.execute(
                "SELECT id FROM messages WHERE conv_id=? AND attachments LIKE '%cellar_session_close%'",
                (spaces["conv_id"],),
            )).fetchone())[0]
            room_close = (await (await db.execute(
                "SELECT id FROM chatroom_messages WHERE room_id=? AND attachments LIKE '%cellar_session_close%'",
                (spaces["direct_room_id"],),
            )).fetchone())[0]
            await insert_actor_memory(
                db, residents.PRIMARY, memory_id="mem_cellar_main", room_id="", content="和知在楼下喝了清酒",
                created_at=now, source_msg_id=json.dumps([f"private:{priv_close}", "private:sys_noise_priv"]),
            )
            await insert_actor_memory(
                db, residents.COMPANION, memory_id="mem_cellar_lumi", room_id=spaces["direct_room_id"],
                content="和知喝了黑朗姆", created_at=now,
                source_msg_id=json.dumps([f"chatroom:{room_close}", "chatroom:sys_noise_room"]),
            )
            await db.commit()

        main_src = await memories_routes.get_memory_source("mem_cellar_main")
        main_texts = [m["content"] for m in main_src["messages"]]
        self.assertTrue(any("散场小结" in t and "清酒" in t for t in main_texts))
        self.assertFalse(any("无关系统噪音" in t for t in main_texts))
        self.assertEqual(next(m["name"] for m in main_src["messages"] if "散场小结" in m["content"]), "不知归酒窖")

        lumi_src = await chatroom_routes.get_memory_source("mem_cellar_lumi")
        lumi_texts = [m["content"] for m in lumi_src["messages"]]
        self.assertTrue(any("散场小结" in t and "黑朗姆" in t for t in lumi_texts))
        self.assertFalse(any("无关系统噪音" in t for t in lumi_texts))

        main_rows = await memory._fetch_source_rows_by_ids(
            [f"private:{priv_close}", "private:sys_noise_priv"], "知", "岚")
        self.assertEqual([r["name"] for r in main_rows], ["不知归酒窖"])
        lumi_rows = await chatroom._fetch_chatroom_source_rows(
            [f"chatroom:{room_close}", "chatroom:sys_noise_room"], {"user": "知", "aion": "岚", "connor": "Lumi"})
        self.assertEqual([r["name"] for r in lumi_rows], ["不知归酒窖"])

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            ids, _, _ = await legacy_source_selection(db, "main", [f"private:{priv_close}"])
            self.assertEqual(ids, [f"private:{priv_close}"])
            ids, _, _ = await legacy_source_selection(db, "chatroom", [f"chatroom:{room_close}"])
            self.assertEqual(ids, [f"chatroom:{room_close}"])
            with self.assertRaises(residents.IdentityError):
                await legacy_source_selection(db, "main", ["private:sys_noise_priv"])

    async def test_close_summary_marks_host_without_order_as_unrecorded(self):
        """散场小结：主人没有点单记录时写“未记录饮品”，不断言主人没喝酒。"""
        from cellar.service import actor_labels, consume_drink, end_session, start_session
        from database import get_db

        spaces = await self._seed_chat_spaces()
        sess = await start_session(mode="duo_user_aion", space_type="private_chat", space_id=spaces["conv_id"])
        await consume_drink(sess["id"], actor_id="aion", drink_name="清酒")
        await end_session(sess["id"])

        async with get_db() as db:
            row = await (
                await db.execute(
                    "SELECT content FROM messages WHERE conv_id = ? AND role = 'system' AND content LIKE '%散场小结%'",
                    (spaces["conv_id"],),
                )
            ).fetchone()
        labels = actor_labels()
        self.assertIsNotNone(row)
        self.assertIn(f"{labels['aion']}喝了清酒", row[0])
        self.assertIn(f"{labels['user']}未记录饮品", row[0])
        self.assertNotIn(f"{labels['user']}未饮酒", row[0])


if __name__ == "__main__":
    unittest.main()
