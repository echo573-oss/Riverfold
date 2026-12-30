"""不知归酒窖独立数据表定义、轻量初始化标记与原创基础酒单种子。

所有表均集中在 `cellar_*` 命名空间内，存于现有 SQLite `chat.db`，
不修改任何既有业务表结构；停用酒窖模块时保留历史数据。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import config

# 成对酒局聊天事件附件类型：仅有这两类明确事件纳入原有记忆整理，不放开其他系统消息。
CELLAR_OPEN_ATTACHMENT_TYPE = "cellar_session_open"
CELLAR_CLOSE_ATTACHMENT_TYPE = "cellar_session_close"
CELLAR_MEMORY_EVENT_TYPES = frozenset({
    CELLAR_OPEN_ATTACHMENT_TYPE,
    CELLAR_CLOSE_ATTACHMENT_TYPE,
})

# 记录已在当前进程完成建表与迁移的 DB 路径，避免普通聊天每轮重复建表检查。
_INITIALIZED_DB_KEYS: set[str] = set()

# 居民默认档位骨架：仅提供分级与阈值，不代写任何台词、性格或表现描述。
DEFAULT_TIERS: tuple[dict, ...] = (
    {"key": "sober", "label": "清醒", "threshold": 0.0, "description": ""},
    {"key": "tipsy", "label": "微醺", "threshold": 1.0, "description": ""},
    {"key": "flushed", "label": "酒意渐浓", "threshold": 3.0, "description": ""},
    {"key": "drunk", "label": "醉酒", "threshold": 5.5, "description": ""},
    {"key": "deep_drunk", "label": "沉醉", "threshold": 8.0, "description": ""},
)

VALID_CATEGORIES = frozenset({
    "spirits",        # 烈酒
    "wine",           # 葡萄酒
    "fruit_wine",     # 果酒与利口酒
    "beer_sake",      # 啤酒与清酒
    "cocktail",       # 经典调酒
    "non_alcoholic",  # 无酒精饮品
    "sober_aid",      # 醒酒饮品
})

VALID_SPACE_TYPES = frozenset({
    "solo",
    "private_chat",
    "chatroom_direct",
    "chatroom_group",
    "peer_dm",
})

VALID_SESSION_MODES = frozenset({
    "solo",
    "duo_user_aion",
    "duo_user_lumi",
    "duo_ai_only",
    "trio",
    "custom",
})

VALID_PRIVACY_MODES = frozenset({"public", "pending", "closed"})

# 原创基础酒单（Riverfold 专属，不含外部参考项目文案与图片）。
DEFAULT_DRINKS: tuple[dict, ...] = (
    {
        "id": "drink_whisky",
        "name": "威士忌",
        "name_en": "Single Malt Whisky",
        "category": "spirits",
        "is_alcoholic": 1,
        "abv": 40.0,
        "serving_ml": 45,
        "std_units": 1.0,
        "flavor_notes": "橡木桶与焦糖烟熏香，纯饮或加一颗圆冰，入口沉稳余韵绵长。",
    },
    {
        "id": "drink_brandy",
        "name": "白兰地",
        "name_en": "Cognac Brandy",
        "category": "spirits",
        "is_alcoholic": 1,
        "abv": 40.0,
        "serving_ml": 50,
        "std_units": 1.2,
        "flavor_notes": "干果、蜂蜜与暖木香气，掌心慢慢温杯后香气渐开，适合长夜慢谈。",
    },
    {
        "id": "drink_dark_rum",
        "name": "黑朗姆",
        "name_en": "Aged Dark Rum",
        "category": "spirits",
        "is_alcoholic": 1,
        "abv": 40.0,
        "serving_ml": 45,
        "std_units": 1.0,
        "flavor_notes": "焦糖甘蔗与淡淡香草辛香，酒体醇厚，回味带一丝微甜。",
    },
    {
        "id": "drink_sake",
        "name": "清酒",
        "name_en": "Junmai Sake",
        "category": "beer_sake",
        "is_alcoholic": 1,
        "abv": 15.0,
        "serving_ml": 80,
        "std_units": 0.7,
        "flavor_notes": "米香清润柔和，冰饮爽利、温饮绵暖，入口轻缓不抢话。",
    },
    {
        "id": "drink_craft_beer",
        "name": "精酿啤酒",
        "name_en": "Craft Beer",
        "category": "beer_sake",
        "is_alcoholic": 1,
        "abv": 5.0,
        "serving_ml": 330,
        "std_units": 0.6,
        "flavor_notes": "绵密麦芽泡沫与柑橘酒花苦香，冰透后轻松爽口。",
    },
    {
        "id": "drink_red_wine",
        "name": "干红葡萄酒",
        "name_en": "Dry Red Wine",
        "category": "wine",
        "is_alcoholic": 1,
        "abv": 13.5,
        "serving_ml": 125,
        "std_units": 0.9,
        "flavor_notes": "黑莓、李子与轻柔单宁，醒酒片刻后果香柔和舒展。",
    },
    {
        "id": "drink_mulled_wine",
        "name": "热红酒",
        "name_en": "Mulled Wine",
        "category": "wine",
        "is_alcoholic": 1,
        "abv": 10.0,
        "serving_ml": 150,
        "std_units": 0.8,
        "flavor_notes": "甜橙、肉桂与丁香小火慢煮，端在手里暖意融融。",
    },
    {
        "id": "drink_plum_wine",
        "name": "梅子酒",
        "name_en": "Plum Wine",
        "category": "fruit_wine",
        "is_alcoholic": 1,
        "abv": 12.0,
        "serving_ml": 90,
        "std_units": 0.6,
        "flavor_notes": "酸甜青梅果香，可加冰或兑苏打水，清爽顺口却藏着温柔后劲。",
    },
    {
        "id": "drink_gin_tonic",
        "name": "金汤力",
        "name_en": "Gin & Tonic",
        "category": "cocktail",
        "is_alcoholic": 1,
        "abv": 11.0,
        "serving_ml": 160,
        "std_units": 0.8,
        "flavor_notes": "杜松子草木清香遇上微苦气泡与鲜青柠，利落提神。",
    },
    {
        "id": "drink_old_fashioned",
        "name": "古典鸡尾酒",
        "name_en": "Old Fashioned",
        "category": "cocktail",
        "is_alcoholic": 1,
        "abv": 32.0,
        "serving_ml": 70,
        "std_units": 1.3,
        "flavor_notes": "威士忌、苦精与轻拭橙皮油，层次分明，适合慢慢抿完一整晚。",
    },
    {
        "id": "drink_peach_juice",
        "name": "桃汁",
        "name_en": "White Peach Juice",
        "category": "non_alcoholic",
        "is_alcoholic": 0,
        "abv": 0.0,
        "serving_ml": 220,
        "std_units": 0.0,
        "flavor_notes": "清甜多汁的白桃果香，冰镇或常温都很舒服，不含酒精。",
    },
    {
        "id": "drink_warm_milk",
        "name": "牛奶",
        "name_en": "Warm Milk",
        "category": "non_alcoholic",
        "is_alcoholic": 0,
        "abv": 0.0,
        "serving_ml": 220,
        "std_units": 0.0,
        "flavor_notes": "温热顺滑的乳香，深夜陪聊最安心的一杯，不含酒精。",
    },
    {
        "id": "drink_oolong_tea",
        "name": "清茶",
        "name_en": "Oolong Tea",
        "category": "non_alcoholic",
        "is_alcoholic": 0,
        "abv": 0.0,
        "serving_ml": 200,
        "std_units": 0.0,
        "flavor_notes": "茶汤清亮回甘，带淡淡兰香，解腻润口，不含酒精。",
    },
    {
        "id": "drink_black_tea",
        "name": "红茶",
        "name_en": "Black Tea",
        "category": "non_alcoholic",
        "is_alcoholic": 0,
        "abv": 0.0,
        "serving_ml": 200,
        "std_units": 0.0,
        "flavor_notes": "温润蜜香茶汤，清饮或略加鲜奶都适宜，不含酒精。",
    },
    {
        "id": "drink_hot_water",
        "name": "热水",
        "name_en": "Warm Water",
        "category": "non_alcoholic",
        "is_alcoholic": 0,
        "abv": 0.0,
        "serving_ml": 250,
        "std_units": 0.0,
        "flavor_notes": "刚刚好的温热白水，随时润润嗓子，不含酒精。",
    },
    {
        "id": "drink_sparkling_water",
        "name": "青柠气泡水",
        "name_en": "Lime Sparkling Water",
        "category": "non_alcoholic",
        "is_alcoholic": 0,
        "abv": 0.0,
        "serving_ml": 240,
        "std_units": 0.0,
        "flavor_notes": "细密冰爽气泡配一片鲜青柠，陪喝酒也毫不扫兴，不含酒精。",
    },
    {
        "id": "drink_sober_tea",
        "name": "蜂蜜醒酒茶",
        "name_en": "Honey Sober Tea",
        "category": "sober_aid",
        "is_alcoholic": 0,
        "abv": 0.0,
        "serving_ml": 220,
        "std_units": -2.5,
        "flavor_notes": "陈皮、葛花与温热洋槐蜜冲泡，喝下一杯可明显缓解虚拟酒意。",
    },
)


def recommend_std_units(abv: float, serving_ml: int, *, is_alcoholic: bool) -> float:
    """按酒精度与单杯容量给出易预测的默认虚拟标准杯数。"""
    if not is_alcoholic or abv <= 0 or serving_ml <= 0:
        return 0.0
    return round(max(0.1, min(5.0, (float(abv) * int(serving_ml)) / 1700.0)), 1)


def default_tiers_json() -> str:
    return json.dumps([dict(t) for t in DEFAULT_TIERS], ensure_ascii=False)


def is_memory_eligible_cellar_message(attachments_raw: Any) -> bool:
    """仅当系统消息携带明确的开席事件或散场小结附件时返回 True。"""
    if not attachments_raw:
        return False
    if isinstance(attachments_raw, str):
        if (
            CELLAR_OPEN_ATTACHMENT_TYPE not in attachments_raw
            and CELLAR_CLOSE_ATTACHMENT_TYPE not in attachments_raw
        ):
            return False
        try:
            atts = json.loads(attachments_raw)
        except (TypeError, ValueError):
            return False
    elif isinstance(attachments_raw, list):
        atts = attachments_raw
    else:
        return False
    if not isinstance(atts, list):
        return False
    return any(
        isinstance(item, dict) and item.get("type") in CELLAR_MEMORY_EVENT_TYPES
        for item in atts
    )


def _current_db_key() -> str:
    try:
        return str(Path(config.DB_PATH).resolve())
    except Exception:
        return str(config.DB_PATH)


def reset_schema_init_cache() -> None:
    _INITIALIZED_DB_KEYS.clear()


async def ensure_cellar_tables(db) -> None:
    """幂等创建不知归酒窖 6 张独立表，并在空酒柜时写入原创基础酒单。

    常规入口为 database.init_db()；调用完成后记入当前 DB 路径缓存。
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS cellar_drinks (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            name_en TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'spirits',
            is_alcoholic INTEGER NOT NULL DEFAULT 1,
            abv REAL NOT NULL DEFAULT 0.0,
            serving_ml INTEGER NOT NULL DEFAULT 50,
            std_units REAL NOT NULL DEFAULT 0.0,
            flavor_notes TEXT NOT NULL DEFAULT '',
            image_path TEXT NOT NULL DEFAULT '',
            creator_id TEXT NOT NULL DEFAULT 'system',
            collection_name TEXT NOT NULL DEFAULT '',
            private_notes TEXT NOT NULL DEFAULT '',
            meta_json TEXT NOT NULL DEFAULT '{}',
            archived INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cellar_drinks_cat "
        "ON cellar_drinks(archived, category, name)"
    )

    await db.execute("""
        CREATE TABLE IF NOT EXISTS cellar_profiles (
            actor_id TEXT PRIMARY KEY,
            tolerance REAL NOT NULL DEFAULT 1.0,
            decay_per_hour REAL NOT NULL DEFAULT 1.0,
            max_level REAL NOT NULL DEFAULT 10.0,
            tiers_json TEXT NOT NULL DEFAULT '[]',
            prev_tiers_json TEXT NOT NULL DEFAULT '[]',
            self_authored INTEGER NOT NULL DEFAULT 0,
            version INTEGER NOT NULL DEFAULT 1,
            updated_by TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS cellar_intoxication (
            actor_id TEXT PRIMARY KEY,
            stored_level REAL NOT NULL DEFAULT 0.0,
            updated_at REAL NOT NULL DEFAULT 0.0,
            last_drink_name TEXT NOT NULL DEFAULT '',
            last_drink_at REAL NOT NULL DEFAULT 0.0,
            last_session_id TEXT NOT NULL DEFAULT ''
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS cellar_sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'solo',
            status TEXT NOT NULL DEFAULT 'active',
            space_type TEXT NOT NULL DEFAULT 'solo',
            space_id TEXT NOT NULL DEFAULT '',
            privacy_mode TEXT NOT NULL DEFAULT 'public',
            host_present INTEGER NOT NULL DEFAULT 1,
            started_by TEXT NOT NULL DEFAULT 'user',
            started_at REAL NOT NULL,
            ended_at REAL,
            summary_note TEXT NOT NULL DEFAULT ''
        )
    """)
    sess_cols = {
        r[1]
        for r in await (await db.execute("PRAGMA table_info(cellar_sessions)")).fetchall()
    }
    if sess_cols and "privacy_mode" not in sess_cols:
        await db.execute(
            "ALTER TABLE cellar_sessions ADD COLUMN privacy_mode TEXT NOT NULL DEFAULT 'public'"
        )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cellar_sessions_space "
        "ON cellar_sessions(space_type, space_id, status)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cellar_sessions_status "
        "ON cellar_sessions(status, started_at DESC)"
    )

    await db.execute("""
        CREATE TABLE IF NOT EXISTS cellar_cups (
            session_id TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            in_seat INTEGER NOT NULL DEFAULT 1,
            current_drink_id TEXT NOT NULL DEFAULT '',
            current_drink_name TEXT NOT NULL DEFAULT '',
            offered_drink_id TEXT NOT NULL DEFAULT '',
            offered_drink_name TEXT NOT NULL DEFAULT '',
            offered_by TEXT NOT NULL DEFAULT '',
            offered_at REAL NOT NULL DEFAULT 0.0,
            drinks_count INTEGER NOT NULL DEFAULT 0,
            joined_at REAL NOT NULL,
            left_at REAL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (session_id, actor_id),
            FOREIGN KEY (session_id) REFERENCES cellar_sessions(id) ON DELETE CASCADE
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS cellar_events (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL DEFAULT '',
            actor_id TEXT NOT NULL,
            target_actor_id TEXT NOT NULL DEFAULT '',
            event_type TEXT NOT NULL,
            drink_id TEXT NOT NULL DEFAULT '',
            drink_name TEXT NOT NULL DEFAULT '',
            std_units REAL NOT NULL DEFAULT 0.0,
            effective_delta REAL NOT NULL DEFAULT 0.0,
            level_before REAL,
            level_after REAL,
            note TEXT NOT NULL DEFAULT '',
            source_msg_id TEXT NOT NULL DEFAULT '',
            is_private INTEGER NOT NULL DEFAULT 0,
            idempotency_key TEXT UNIQUE,
            created_at REAL NOT NULL
        )
    """)
    ev_cols = {
        r[1]
        for r in await (await db.execute("PRAGMA table_info(cellar_events)")).fetchall()
    }
    if ev_cols and "is_private" not in ev_cols:
        await db.execute(
            "ALTER TABLE cellar_events ADD COLUMN is_private INTEGER NOT NULL DEFAULT 0"
        )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cellar_events_actor "
        "ON cellar_events(actor_id, created_at DESC)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cellar_events_session "
        "ON cellar_events(session_id, created_at ASC)"
    )

    row = await (await db.execute("SELECT COUNT(*) FROM cellar_drinks")).fetchone()
    if row and int(row[0]) == 0:
        now = time.time()
        for item in DEFAULT_DRINKS:
            await db.execute(
                """
                INSERT OR IGNORE INTO cellar_drinks (
                    id, name, name_en, category, is_alcoholic, abv, serving_ml,
                    std_units, flavor_notes, image_path, creator_id, collection_name,
                    private_notes, meta_json, archived, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'system', '', '', '{}', 0, ?, ?)
                """,
                (
                    item["id"],
                    item["name"],
                    item["name_en"],
                    item["category"],
                    item["is_alcoholic"],
                    item["abv"],
                    item["serving_ml"],
                    item["std_units"],
                    item["flavor_notes"],
                    now,
                    now,
                ),
            )
    _INITIALIZED_DB_KEYS.add(_current_db_key())


async def ensure_cellar_tables_if_needed(db) -> None:
    """仅在当前 DB 路径尚未由 init_db 初始化时兜底建表（仅写入口按需使用）。"""
    key = _current_db_key()
    if key in _INITIALIZED_DB_KEYS:
        return
    await ensure_cellar_tables(db)
