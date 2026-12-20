"""离线零 LLM 记忆治理评测标尺：覆盖 7 类关键召回、FTS、抗噪、模型隔离与防陈旧场景。

运行方式：
    $env:TEMP='D:\\Temp'; $env:TMP='D:\\Temp'
    D:\\AionsHome\\.venv\\Scripts\\python.exe aion-chat\\eval_memory_ruler.py
"""

from __future__ import annotations

import asyncio
import atexit
from contextlib import ExitStack
from datetime import datetime, timedelta
import hashlib
import json
import resident_scenes as scenes
import math
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import AsyncMock, patch


_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

# 若作为独立脚本启动且尚未配置隔离目录，必须在首次 import config/database 之前隔离 AIONSHOME_DATA_DIR。
_BOOT_TMP_DIR: tempfile.TemporaryDirectory | None = None
if "config" not in sys.modules and not os.environ.get("AIONSHOME_DATA_DIR"):
    _BOOT_TMP_DIR = tempfile.TemporaryDirectory(prefix="aion_ruler_boot_")
    atexit.register(_BOOT_TMP_DIR.cleanup)
    os.environ["AIONSHOME_DATA_DIR"] = _BOOT_TMP_DIR.name


_AXIS_KEYWORDS: list[tuple[str, ...]] = [
    ("龙井", "茶叶", "绿茶", "茶馆", "明前"),          # 0: 茶饮
    ("橘猫", "绝育", "猫粮", "宠物医院", "小橘"),      # 1: 宠物
    ("台球", "娱乐室", "斯诺克", "三十七杆"),          # 2: 台球
    ("胶片", "相机", "富士", "暗房", "相纸"),          # 3: 摄影
    ("香菜", "火锅", "忌口", "蘸料"),                  # 4: 饮食偏好
    ("咖啡机", "滤网", "维修", "研磨", "拿铁"),        # 5: 咖啡设备
    ("青岛", "栈桥", "赶海", "札幌", "樱花"),          # 6: 旅行见闻
    ("吉他", "尤克里里", "指弹", "和弦"),              # 7: 乐器
    ("偏头痛", "褪黑素", "热敷", "太阳穴"),            # 8: 健康
    ("迷迭香", "薄荷", "多肉", "花盆", "修剪"),        # 9: 绿植
    ("数据库", "索引", "迁移", "备份"),                # 10: 工程技术
    ("公园", "野餐", "散步", "风筝", "晚霞"),          # 11: 户外漫步
]


def _vec_for_axes(weights: dict[int, float]) -> list[float]:
    vec = [0.0] * (len(_AXIS_KEYWORDS) + 26)
    for idx, w in weights.items():
        vec[idx] = float(w)
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-9:
        vec[-1] = 1.0
        return vec
    return [v / norm for v in vec]


def bench_embed_text(text: str) -> list[float]:
    low = str(text or "").lower()
    if "跟岚聊" in low:
        return _vec_for_axes({13: 1.0})
    weights: dict[int, float] = {}
    for axis, terms in enumerate(_AXIS_KEYWORDS):
        hits = sum(1 for term in terms if term in low)
        if hits:
            weights[axis] = float(hits)
    if not weights:
        # 未知/未命中专题词：按文本散列投射到独立 24 维正交子空间 (14..37)，避免不同文本碰撞出假余弦
        base = len(_AXIS_KEYWORDS) + 2
        proj: dict[int, float] = {}
        chunks = [low[i : i + 2] for i in range(max(1, len(low) - 1))] or [low or "_"]
        for ch in chunks:
            digest = hashlib.md5(ch.encode("utf-8")).digest()
            slot = base + (digest[0] % 24)
            sign = 1.0 if (digest[1] & 1) == 0 else -1.0
            proj[slot] = proj.get(slot, 0.0) + sign
        return _vec_for_axes(proj)
    return _vec_for_axes(weights)


def _assert_path_under(path_value: str | Path, root_dir: str | Path, label: str) -> None:
    norm_path = os.path.abspath(str(path_value))
    norm_root = os.path.abspath(str(root_dir))
    if os.path.commonpath([norm_path, norm_root]) != norm_root:
        raise AssertionError(f"{label} 未隔离在临时目录内: {norm_path} not under {norm_root}")


async def _run_benchmark_in_isolated_dir(tmp_dir: str) -> dict:
    import active_memory_search
    import chatroom
    import config
    import database
    import memory
    import memory_fts
    import memory_vectors
    from routes.memory_library import SupersedeRequest, supersede_memories

    db_path = Path(tmp_dir) / "ruler.db"
    _assert_path_under(tmp_dir, tmp_dir, "tmp_dir")
    bench_cfg = {
        "use_openai": True,
        "base_url": "https://bench.local/v1",
        "model": "bench-emb-v1",
        "api_key": "bench-key",
    }
    current_model = memory_vectors.current_embedding_model_key(bench_cfg)

    embed_mode = {"timeout": False}

    async def fake_embed(text: str, timeout: float = 4.0):
        if embed_mode["timeout"]:
            return None
        return bench_embed_text(text)

    prev_env = os.environ.get("AIONSHOME_DATA_DIR")
    os.environ["AIONSHOME_DATA_DIR"] = tmp_dir
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(config, "DATA_DIR", Path(tmp_dir)))
            stack.enter_context(patch.object(config, "DB_PATH", db_path))
            stack.enter_context(patch.object(database, "DB_PATH", db_path))
            stack.enter_context(patch.object(memory_vectors, "get_embedding_config", return_value=bench_cfg))
            stack.enter_context(patch.object(memory, "get_embedding", side_effect=fake_embed))
            stack.enter_context(patch.object(chatroom, "get_embedding", side_effect=fake_embed))
            stack.enter_context(patch.object(active_memory_search, "get_embedding", side_effect=fake_embed))

            _assert_path_under(config.DATA_DIR, tmp_dir, "config.DATA_DIR")
            _assert_path_under(config.DB_PATH, tmp_dir, "config.DB_PATH")
            _assert_path_under(database.DB_PATH, tmp_dir, "database.DB_PATH")

            memory.clear_embedding_cache()
            memory.clear_vector_index_cache()
            await database.init_db()

            now_dt = datetime.now().replace(hour=14, minute=0, second=0, microsecond=0)
            now_ts = now_dt.timestamp()
            yesterday_ts = (now_dt - timedelta(days=1)).timestamp()
            last_month_ts = (now_dt - timedelta(days=32)).timestamp()
            last_year_ts = datetime(now_dt.year - 1, 4, 12, 15, 0).timestamp()

            # ── 1. 构建主私聊 + 聊天室混合语料库（含噪声干扰、冷替代、跨模型、缺向量） ──
            async with database.get_db() as db:
                await db.execute(
                    "INSERT OR REPLACE INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    ("conv_bench", "标尺测试对话", now_ts - 864000, now_ts),
                )
                await db.execute(
                    "INSERT OR REPLACE INTO chatroom_rooms (id, type, title, created_at, updated_at) VALUES (?, 'connor_1v1', ?, ?, ?)",
                    ("room_bench", "Lumi 标尺测试", now_ts - 864000, now_ts),
                )

                main_records = [
                    ("m_tea", "清明节前挑了半斤明前西湖龙井茶，泡茶水温和在八十五度左右最好喝。", '["龙井茶","茶叶"]', 0.7, now_ts - 600000, current_model, _vec_for_axes({0: 1.0}), "active", ""),
                    ("m_cat", "带橘猫去宠物医院做了绝育体检，医生嘱咐这两周吃低脂处方猫粮。", '["橘猫","宠物医院","绝育"]', 0.8, now_ts - 500000, current_model, _vec_for_axes({1: 1.0}), "active", ""),
                    ("m_billiard", "晚上在娱乐室和朋友打斯诺克台球连进了三十七杆。", '["台球","斯诺克"]', 0.6, now_ts - 400000, current_model, _vec_for_axes({2: 1.0}), "active", ""),
                    ("m_camera", "修好了老式富士胶片相机，打算周末去暗房洗黑白相纸。", '["胶片相机","富士","暗房"]', 0.75, now_ts - 350000, current_model, _vec_for_axes({3: 1.0}), "active", ""),
                    ("m_coffee", "拆开咖啡机清洗了堵塞的黄铜滤网，研磨粗细调回三档后拿铁油脂好多了。", '["咖啡机","滤网","拿铁"]', 0.65, now_ts - 300000, current_model, _vec_for_axes({5: 1.0}), "active", ""),
                    ("m_guitar", "晚饭后练了两个小时吉他指弹，把变调夹夹在三品扫和弦很清亮。", '["吉他","指弹","和弦"]', 0.65, now_ts - 280000, current_model, _vec_for_axes({7: 1.0}), "active", ""),
                    ("m_headache", "加班太晚引发偏头痛，吃了一粒褪黑素并配合太阳穴热敷才睡着。", '["偏头痛","褪黑素","热敷"]', 0.7, now_ts - 260000, current_model, _vec_for_axes({8: 1.0}), "active", ""),
                    ("m_plant", "给阳台上的迷迭香和薄荷换了透气陶土花盆并修剪了老枝。", '["迷迭香","薄荷","花盆"]', 0.6, now_ts - 240000, current_model, _vec_for_axes({9: 1.0}), "active", ""),
                    # RRF 双路对比样本：m_rrf_para 仅弱语义转述(无字面重合), m_rrf_exact 语义略低但关键词与正文精准共鸣
                    ("m_rrf_para", "昨天聊了一套服务持久化存储与底层版本号平滑过渡思路。", '["日常"]', 0.5, now_ts - 220000, current_model, _vec_for_axes({10: 0.85, 11: 0.52}), "active", ""),
                    ("m_rrf_exact", "写完数据库备份校验与迁移脚本的单元测试，确认索引升级不会丢表。", '["数据库","备份","迁移","索引"]', 0.6, now_ts - 210000, current_model, _vec_for_axes({10: 0.74, 11: 0.67}), "active", ""),
                    # 时间意图对照样本：内容相同维度，仅发生日期不同
                    ("m_park_yesterday", "昨天傍晚去中心公园放风筝散步看晚霞，在草坪野餐垫聊了很久。", '["公园","风筝","野餐"]', 0.6, yesterday_ts, current_model, _vec_for_axes({11: 1.0}), "active", ""),
                    ("m_park_lastmonth", "上个月去中心公园放风筝散步并铺开野餐垫喝柠檬茶。", '["公园","风筝","野餐"]', 0.6, last_month_ts, current_model, _vec_for_axes({11: 1.0}), "active", ""),
                    ("m_trip_lastyear", "去年春天去札幌看樱花，也在青岛栈桥吹海风赶海拾贝壳。", '["札幌","樱花","青岛","赶海"]', 0.6, last_year_ts, current_model, _vec_for_axes({6: 0.96, 11: 0.28}), "active", ""),
                    ("m_trip_today", "今天在青岛海边重拍了那组海鸥相册照片，风特别温柔。", '["青岛","海鸥","相册"]', 0.6, now_ts, current_model, _vec_for_axes({6: 0.95, 11: 0.31}), "active", ""),
                    # 陈旧替代链样本（v1 旧偏好冷，v2 中间冷，v3 当前活跃）
                    ("m_diet_v1", "非常讨厌吃香菜，去任何火锅店点蘸料都要叮嘱别放香菜。", '["香菜","火锅","忌口"]', 0.85, now_ts - 900000, current_model, None, "cold", "m_diet_v3"),
                    ("m_diet_v2", "偶尔能在火锅蘸料里接受一点切碎的香菜末了。", '["香菜","火锅"]', 0.7, now_ts - 500000, current_model, None, "cold", "m_diet_v3"),
                    ("m_diet_v3", "现在不仅不排斥香菜，吃火锅时还会主动多夹两勺香菜放蘸料里。", '["香菜","火锅","习惯变化"]', 0.9, now_ts - 50000, current_model, _vec_for_axes({4: 1.0}), "active", ""),
                ]
                # 补齐日常背景噪声条以激活真实规模语料显著度检查 (>=15)
                for idx in range(1, 7):
                    main_records.append((
                        f"m_bg_{idx}",
                        f"第{idx}次普通晚安问候与天气记录，窗外微风吹过树梢。",
                        '["日常"]',
                        0.4,
                        now_ts - 150000 - idx * 1000,
                        current_model,
                        _vec_for_axes({12: 0.72, idx % 10: 0.69}),
                        "active",
                        "",
                    ))

                for mid, content, kws, imp, ts, mkey, vec, state, sup in main_records:
                    blob = memory._pack_embedding(vec) if vec else None
                    await db.execute(
                        "INSERT INTO memories (id, type, content, keywords, importance, source_conv, "
                        "embedding, embedding_model, created_at, source_start_ts, source_end_ts, archive_state, superseded_by) "
                        "VALUES (?, 'important', ?, ?, ?, 'conv_bench', ?, ?, ?, ?, ?, ?, ?)",
                        (mid, content, kws, imp, blob, mkey, ts, ts, ts, state, sup),
                    )

                cr_records = [
                    ("cr_matcha", "room_bench", "connor", "Lumi 学会手打冰摇抹茶拿铁，还给杯壁画了猫爪拉花。", '["抹茶拿铁","拉花"]', 0.8, now_ts - 300000, current_model, _vec_for_axes({5: 0.92, 1: 0.39}), "active", ""),
                    ("cr_billiard_noise", "room_bench", "connor", "2026-11-10，知和 Lumi 打台球并互相调侃球技。", '["台球"]', 0.5, now_ts - 500000, current_model, _vec_for_axes({2: 0.76, 13: 0.65}), "active", ""),
                    ("cr_cold_drink_old", "room_bench", "connor", "以前 Lumi 坚持黑咖啡绝不加奶，只点冰美式。", '["黑咖啡","绝不加奶"]', 0.75, now_ts - 800000, current_model, None, "cold", "cr_cold_drink_new"),
                    ("cr_cold_drink_new", "room_bench", "connor", "最近 Lumi 迷上了燕麦拿铁，口味比以前柔和多了。", '["燕麦拿铁"]', 0.85, now_ts - 60000, current_model, _vec_for_axes({5: 0.75, 12: 0.66}), "active", ""),
                ]
                for cid, rid, sc, content, kws, imp, ts, mkey, vec, state, sup in cr_records:
                    blob = memory._pack_embedding(vec) if vec else None
                    await db.execute(
                        "INSERT INTO chatroom_memories (id, room_id, scope, memory_kind, content, keywords, "
                        "importance, embedding, embedding_model, created_at, source_start_ts, source_end_ts, archive_state, superseded_by) "
                        "VALUES (?, ?, ?, 'long_term', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (cid, rid, sc, content, kws, imp, blob, mkey, ts, ts, ts, state, sup),
                    )

                # 私聊与聊天室原文消息：验证 FTS5 分词命中 + 自动附带上一条前文邻接
                priv_msgs = [
                    ("pm_1", "conv_bench", "user", "你记得那把雕花黄铜老钥匙我塞在哪里了吗？怕明天出门翻半天找不到。", now_ts - 9000),
                    ("pm_2", "conv_bench", "assistant", "我盯着你收起来的：就在书桌最下面带暗扣的松木盒子里，用牛皮纸包着玄关备用串。", now_ts - 8990),
                    ("pm_3", "conv_bench", "user", "顺便记一下快递柜取件码是 482910，门口右转第三排格子。", now_ts - 7000),
                    ("pm_4", "conv_bench", "assistant", "记下了，蓝色铁皮柜右下角格口，下午回来顺路取。", now_ts - 6990),
                ]
                for pid, cid, role, content, ts in priv_msgs:
                    await db.execute(
                        "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                        (pid, cid, role, content, ts),
                    )

                cr_msgs = [
                    ("cm_1", "room_bench", "user", "Lumi 我把阳台防风衣架搬进玻璃房角落啦，免得台风天吹倒。", now_ts - 6000),
                    ("cm_2", "room_bench", "connor", "收到！正好那里挨着北向百叶窗，晾羊绒围巾也不会被太阳晒褪色。", now_ts - 5990),
                ]
                for mid, rid, sender, content, ts in cr_msgs:
                    await scenes.check_room(db, rid, sender)
                    await db.execute(
                        "INSERT INTO chatroom_messages (id, room_id, sender, content, created_at) VALUES (?, ?, ?, ?, ?)",
                        (mid, rid, sender, content, ts),
                    )

                # 预埋 1 组待在标尺内触发的 API 替代测试记录
                await db.execute(
                    "INSERT INTO memories (id, type, content, keywords, importance, embedding, embedding_model, created_at, archive_state) "
                    "VALUES (?, 'important', ?, '[\"吉他\",\"旧琴弦\"]', 0.6, ?, ?, ?, 'active')",
                    ("m_guitar_str_old", "吉他一直用极硬张力的尼龙弦，按久了手指痛。", _vec_for_axes({7: 0.9}) and memory._pack_embedding(_vec_for_axes({7: 0.9})), current_model, now_ts - 450000),
                )
                await db.commit()

            # 用正式替代接口把 m_guitar_str_old 标为被 m_guitar 替代（顺带实测接口闭环）
            sup_res = await supersede_memories("main", "m_guitar", SupersedeRequest(old_ids=["m_guitar_str_old"]))
            assert sup_res["ok"] and sup_res["superseded_ids"] == ["m_guitar_str_old"]

            async with database.get_db() as db:
                await memory_fts.ensure_fts_ready(db, scope="all", batch_size=500, time_budget_s=10.0)
                await db.commit()

            # ── 2. 定义并逐条运行 >= 25 条评测用例（7 大治理维度） ──
            cases: list[tuple[str, str, callable]] = []

            def add_case(category: str, name: str, coro_fn):
                cases.append((category, name, coro_fn))

            # (A) exact_recall (5)
            async def c_exact_tea():
                matched, _ = await memory.recall_memories("最近想喝明前龙井茶", ["龙井茶"], top_k=3)
                return bool(matched and matched[0]["id"] == "m_tea"), f"top={matched[:1]}"

            async def c_exact_cat():
                matched, _ = await memory.recall_memories("橘猫做完绝育要吃什么猫粮", top_k=3)
                return bool(matched and matched[0]["id"] == "m_cat"), f"top={matched[:1]}"

            async def c_exact_camera():
                matched, _ = await memory.recall_memories("富士胶片相机修好没，什么时候去暗房", top_k=3)
                return bool(matched and matched[0]["id"] == "m_camera"), f"top={matched[:1]}"

            async def c_exact_headache():
                matched, _ = await memory.recall_memories("偏头痛睡不着该吃褪黑素还是热敷", top_k=3)
                return bool(matched and matched[0]["id"] == "m_headache"), f"top={matched[:1]}"

            async def c_exact_plant():
                matched, _ = await memory.recall_memories("阳台迷迭香和薄荷换花盆了", top_k=3)
                return bool(matched and matched[0]["id"] == "m_plant"), f"top={matched[:1]}"

            add_case("exact_recall", "主库茶饮精确召回", c_exact_tea)
            add_case("exact_recall", "主库宠物健康自然句召回", c_exact_cat)
            add_case("exact_recall", "主库胶片相机主题召回", c_exact_camera)
            add_case("exact_recall", "主库偏头痛方案召回", c_exact_headache)
            add_case("exact_recall", "主库绿植养护召回", c_exact_plant)

            # (B) rrf_fusion (4)
            async def c_rrf_dual_wins():
                matched, _ = await memory.recall_memories("数据库备份迁移脚本和索引升级", ["数据库", "备份", "迁移"], top_k=5)
                return bool(matched and matched[0]["id"] == "m_rrf_exact" and matched[0]["rrf_boost"] > 0), f"top={matched[:2]}"

            async def c_rrf_chatroom_matcha():
                matched = await chatroom.recall_chatroom_memories("Lumi上次做的抹茶拿铁和拉花", scope="connor", top_k=3)
                return bool(matched and matched[0]["id"] == "cr_matcha" and matched[0]["rrf_boost"] > 0), f"top={matched[:1]}"

            async def c_rrf_no_lumi_boost():
                matched = await chatroom.recall_chatroom_memories("Lumi~你今天跟岚聊了感觉怎么样呀？", scope="connor", min_results=0)
                return matched == [], f"unexpected={matched}"

            async def c_rrf_no_bg_false_positive():
                matched, _ = await memory.recall_memories("晚安好梦哈哈今天挺开心", top_k=3)
                return matched == [], f"unexpected={matched}"

            add_case("rrf_fusion", "RRF 双路命中反超单路弱泛语义", c_rrf_dual_wins)
            add_case("rrf_fusion", "聊天室抹茶拉花 RRF 精准置顶", c_rrf_chatroom_matcha)
            add_case("rrf_fusion", "聊天室点名 Lumi 寒暄不误加分", c_rrf_no_lumi_boost)
            add_case("rrf_fusion", "纯日常晚安闲聊保持零误召回", c_rrf_no_bg_false_positive)

            # (C) timeout_degraded (4)
            async def c_timeout_camera():
                embed_mode["timeout"] = True
                try:
                    matched, _ = await memory.recall_memories("那台富士胶片相机和暗房相纸", top_k=3)
                    return bool(matched and matched[0]["id"] == "m_camera" and matched[0]["degraded_recall"]), f"matched={matched}"
                finally:
                    embed_mode["timeout"] = False

            async def c_timeout_coffee():
                embed_mode["timeout"] = True
                try:
                    matched, _ = await memory.recall_memories("咖啡机滤网和拿铁研磨怎么样", top_k=3)
                    return bool(matched and matched[0]["id"] == "m_coffee" and matched[0]["degraded_recall"]), f"matched={matched}"
                finally:
                    embed_mode["timeout"] = False

            async def c_timeout_chatroom():
                embed_mode["timeout"] = True
                try:
                    matched = await chatroom.recall_chatroom_memories("抹茶拿铁猫爪拉花", scope="connor", top_k=3, min_results=0)
                    return bool(matched and matched[0]["id"] == "cr_matcha" and matched[0]["degraded_recall"]), f"matched={matched}"
                finally:
                    embed_mode["timeout"] = False

            async def c_timeout_noise_empty():
                embed_mode["timeout"] = True
                try:
                    matched, _ = await memory.recall_memories("随便问问今晚天气怎么样", top_k=3)
                    return matched == [], f"unexpected={matched}"
                finally:
                    embed_mode["timeout"] = False

            add_case("timeout_degraded", "Embedding 超时后胶片相机降级召回", c_timeout_camera)
            add_case("timeout_degraded", "Embedding 超时后咖啡机词法召回", c_timeout_coffee)
            add_case("timeout_degraded", "聊天室 Embedding 超时降级召回", c_timeout_chatroom)
            add_case("timeout_degraded", "Embedding 超时下闲聊不误触发", c_timeout_noise_empty)

            # (D) model_isolation (4)：现插现测，避免被前面在线查询的懒加载补算提前消化
            async def _ensure_d_rows():
                async with database.get_db() as db:
                    await db.execute(
                        "INSERT OR REPLACE INTO memories (id, type, content, keywords, importance, source_conv, "
                        "embedding, embedding_model, created_at, source_start_ts, source_end_ts, archive_state, superseded_by) "
                        "VALUES (?, 'important', ?, ?, 0.5, 'conv_bench', ?, 'openai:legacy:old-model-v0', ?, ?, ?, 'active', '')",
                        (
                            "m_stale_model",
                            "旧向量模型时代记录的加密口令规则，如今已被混淆向量错绑在饮品维上。",
                            '["旧规则","口令"]',
                            memory._pack_embedding(_vec_for_axes({0: 0.99, 10: 0.1})),
                            now_ts - 700000,
                            now_ts - 700000,
                            now_ts - 700000,
                        ),
                    )
                    await db.execute(
                        "INSERT OR REPLACE INTO memories (id, type, content, keywords, importance, source_conv, "
                        "embedding, embedding_model, created_at, source_start_ts, source_end_ts, archive_state, superseded_by) "
                        "VALUES (?, 'important', ?, ?, 0.7, 'conv_bench', NULL, '', ?, ?, ?, 'active', '')",
                        (
                            "m_pending_vec",
                            "还没来得及生成向量的记忆：整理完尤克里里曲谱合集和指弹教学视频。",
                            '["尤克里里","曲谱"]',
                            now_ts - 100000,
                            now_ts - 100000,
                            now_ts - 100000,
                        ),
                    )
                    await db.commit()
                memory.clear_vector_index_cache()

            async def c_model_missing_detector():
                await _ensure_d_rows()
                async with database.get_db() as db:
                    rows = await memory_vectors.find_missing_vector_rows(db, "main", current_model, limit=10)
                    ids = {r["id"] for r in rows}
                return "m_pending_vec" in ids and "m_stale_model" in ids and "m_tea" not in ids, f"missing={ids}"

            async def c_model_pending_lexical_rescue():
                # 关闭本次懒加载补算以观测未补向量前“词法救援 + pending_vector 标记”的真实行为
                with patch.object(memory, "backfill_missing_vectors", new=AsyncMock(return_value={"checked": 0, "filled": 0, "failed": 0})):
                    matched, _ = await memory.recall_memories("尤克里里曲谱和指弹视频", ["尤克里里", "曲谱"], top_k=3)
                return bool(matched and matched[0]["id"] == "m_pending_vec" and matched[0]["pending_vector"]), f"matched={matched[:1]}"

            async def c_model_stale_ignored():
                with patch.object(memory, "backfill_missing_vectors", new=AsyncMock(return_value={"checked": 0, "filled": 0, "failed": 0})):
                    matched, debug = await memory.recall_memories("喝龙井茶了吗", ["龙井茶"], top_k=5)
                stale_debug = next((d for d in debug if d["id"] == "m_stale_model"), None)
                ok = bool(matched and matched[0]["id"] == "m_tea") and all(m["id"] != "m_stale_model" for m in matched)
                if stale_debug is not None:
                    ok = ok and stale_debug["vec_sim"] == 0.0
                return ok, f"matched={[m['id'] for m in matched]}, stale={stale_debug}"

            async def c_model_backfill_clears_stale():
                res = await memory_vectors.backfill_missing_vectors(
                    database.get_db, "main", embed_fn=fake_embed, current_model=current_model, max_items=4, time_budget_s=2.0
                )
                async with database.get_db() as db:
                    left = await memory_vectors.find_missing_vector_rows(db, "main", current_model, limit=10)
                return res["filled"] >= 2 and len(left) == 0, f"backfill={res}, left={left}"

            add_case("model_isolation", "精确识别缺失与跨模型待补算清单", c_model_missing_detector)
            add_case("model_isolation", "换向量模型后隔离旧模型误导向量", c_model_stale_ignored)
            add_case("model_isolation", "未生成向量的记忆凭强词法仍可上浮", c_model_pending_lexical_rescue)
            add_case("model_isolation", "有界后台补算同步更新模型指纹", c_model_backfill_clears_stale)

            # (E) time_intent (4)
            async def c_time_yesterday():
                matched, _ = await memory.recall_memories("昨天去公园放风筝发生了什么", ["公园", "风筝"], top_k=3)
                return bool(matched and matched[0]["id"] == "m_park_yesterday" and matched[0]["time_bonus"] > 0), f"top={matched[:2]}"

            async def c_time_last_month():
                matched, _ = await memory.recall_memories("上个月去公园放风筝野餐那次", ["公园", "风筝"], top_k=3)
                return bool(matched and matched[0]["id"] == "m_park_lastmonth" and matched[0]["time_bonus"] > 0), f"top={matched[:2]}"

            async def c_time_last_year():
                matched, _ = await memory.recall_memories("去年去青岛赶海和札幌看樱花", ["青岛", "樱花"], top_k=3)
                return bool(matched and matched[0]["id"] == "m_trip_lastyear" and matched[0]["time_bonus"] > 0), f"top={matched[:2]}"

            async def c_time_today():
                matched, _ = await memory.recall_memories("今天在青岛相册看到海鸥照片", top_k=3)
                return bool(matched and matched[0]["id"] == "m_trip_today" and matched[0]["time_bonus"] > 0), f"top={matched[:2]}"

            add_case("time_intent", "相对时间「昨天」优先匹配昨日公园记忆", c_time_yesterday)
            add_case("time_intent", "相对时间「上个月」反超昨日同主题公园", c_time_last_month)
            add_case("time_intent", "跨年查询「去年」命中去年旅行记忆", c_time_last_year)
            add_case("time_intent", "当日查询「今天」加权命中今日新记忆", c_time_today)

            # (F) fts_neighbor (4)
            async def c_fts_private_neighbor():
                res = await active_memory_search.search_chat_history(
                    "aion", [active_memory_search.MemorySearchRequest("松木盒子")], now=now_dt
                )
                joined = "\n".join(r.sources[0] for r in res if r.sources)
                ok = bool(res) and ("松木盒子" in res[0].content) and any("黄铜老钥匙" in s and "前文上下文" in s for r in res for s in r.sources)
                return ok, f"sources={joined[:120]}"

            async def c_fts_pickup_code():
                res = await active_memory_search.search_chat_history(
                    "aion", [active_memory_search.MemorySearchRequest("蓝色铁皮柜")], now=now_dt
                )
                ok = bool(res) and any("482910" in s for r in res for s in r.sources)
                return ok, f"sources={[r.sources for r in res]}"

            async def c_fts_chatroom_neighbor():
                res = await active_memory_search.search_chat_history(
                    "connor", [active_memory_search.MemorySearchRequest("羊绒围巾")], now=now_dt
                )
                ok = bool(res) and any("防风衣架" in s and "前文上下文" in s for r in res for s in r.sources)
                return ok, f"sources={[r.sources for r in res]}"

            async def c_fts_records_phrase():
                async with database.get_db() as db:
                    hits = await memory_fts.search_records_fts(db, "main", "取件码 迷迭香", archive_state="active")
                return "m_plant" in hits and hits["m_plant"] > 0, f"hits={hits}"

            add_case("fts_neighbor", "私聊 FTS 检索松木盒子自动带上文钥匙提问", c_fts_private_neighbor)
            add_case("fts_neighbor", "私聊 FTS 检索铁皮柜自动带出取件码上文", c_fts_pickup_code)
            add_case("fts_neighbor", "聊天室 FTS 检索围巾自动带上文防风衣架", c_fts_chatroom_neighbor)
            add_case("fts_neighbor", "CJK bigram 词组索引命中摘要卡正文", c_fts_records_phrase)

            # (G) supersede_staleness (3)
            async def c_sup_recall_skips_cold():
                matched, _ = await memory.recall_memories("还讨厌香菜和旧琴弦吗", ["香菜", "旧琴弦"], top_k=5)
                ids = [m["id"] for m in matched]
                ok = "m_diet_v3" in ids and "m_diet_v1" not in ids and "m_diet_v2" not in ids and "m_guitar_str_old" not in ids
                return ok, f"ids={ids}"

            async def c_sup_cold_search_warns_main():
                res = await active_memory_search.search_actor_memories(
                    "aion", [active_memory_search.MemorySearchRequest("极硬张力")], now=now_dt
                )
                ctx = active_memory_search.format_memory_search_context(res, "吉他以前用的什么琴弦")
                ok = (
                    bool(res)
                    and res[0].memory_id == "m_guitar_str_old"
                    and bool(res[0].raw.get("superseded"))
                    and "已被新记忆替代" in res[0].hit_reasons[0]
                    and "已过期旧事实" in ctx
                    and "memory:m_guitar" in ctx
                )
                return ok, f"ctx={ctx[:220]}"

            async def c_sup_cold_search_warns_chatroom():
                res = await active_memory_search.search_actor_memories(
                    "connor", [active_memory_search.MemorySearchRequest("绝不加奶")], now=now_dt
                )
                ok = (
                    bool(res)
                    and res[0].memory_id == "cr_cold_drink_old"
                    and bool(res[0].raw.get("superseded"))
                    and any("memory:cr_cold_drink_new" in s for s in res[0].sources)
                )
                return ok, f"res={res[:1]}"

            add_case("supersede_staleness", "常规召回自动避开被替代的冷记忆", c_sup_recall_skips_cold)
            add_case("supersede_staleness", "回溯主库已替代冷记忆自动标过期并指路新卡", c_sup_cold_search_warns_main)
            add_case("supersede_staleness", "回溯聊天室已替代冷记忆自动挂接最新事实", c_sup_cold_search_warns_chatroom)

            started = time.perf_counter()
            cat_stats: dict[str, dict] = {}
            failures: list[dict] = []
            passed = 0
            for cat, name, fn in cases:
                st = cat_stats.setdefault(cat, {"total": 0, "passed": 0, "failed": 0})
                st["total"] += 1
                try:
                    ok, detail = await fn()
                except Exception as exc:
                    ok, detail = False, f"{type(exc).__name__}: {exc}"
                if ok:
                    passed += 1
                    st["passed"] += 1
                else:
                    st["failed"] += 1
                    failures.append({"category": cat, "name": name, "detail": detail})

            memory.clear_vector_index_cache()
            return {
                "total": len(cases),
                "passed": passed,
                "failed": len(cases) - passed,
                "pass_rate": round(passed / max(1, len(cases)), 4),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                "categories": cat_stats,
                "failures": failures,
            }
    finally:
        memory.clear_vector_index_cache()
        if prev_env is None:
            os.environ.pop("AIONSHOME_DATA_DIR", None)
        else:
            os.environ["AIONSHOME_DATA_DIR"] = prev_env


async def run_ruler() -> dict:
    """在完全隔离的临时目录中运行离线记忆治理评测标尺。"""
    with tempfile.TemporaryDirectory(prefix="aion_memory_ruler_") as tmp_dir:
        return await _run_benchmark_in_isolated_dir(tmp_dir)


def main() -> int:
    report = asyncio.run(run_ruler())
    print(f"=== AionsHome 离线记忆治理标尺 ({report['elapsed_ms']} ms) ===")
    for cat, st in report["categories"].items():
        mark = "PASS" if st["failed"] == 0 else "FAIL"
        print(f"  [{mark}] {cat:<20} {st['passed']}/{st['total']}")
    print(f"总计：{report['passed']}/{report['total']} 通过 (pass_rate={report['pass_rate']:.2%})")
    if report["failures"]:
        print("失败详情：")
        for f in report["failures"]:
            print(f"  - [{f['category']}] {f['name']}: {f['detail']}")
        return 1
    return 0


if __name__ == "__main__":
    code = main()
    if _BOOT_TMP_DIR is not None:
        _BOOT_TMP_DIR.cleanup()
    sys.exit(code)
