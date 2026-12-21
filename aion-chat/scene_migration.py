"""聊天室成员表：结构迁移、旧房成员一次性回填与旧房型建房默认成员。

旧房型推导成员的规则只留在本模块：回填既有旧房；旧房型新建时由数据库触发器在同一事务
写入默认成员（任何版本的代码按旧房型建房都会得到完整名单）。运行时成员一律读成员表。

兼容约定（见 schema_meta）：
- 回填只写与旧规则逐房等价的成员，旧读者仍可读，最低读者保持 3；
- 第一次写出偏离旧规则的成员（加入、退出）时提升到 DEVIATION_READER，
  旧代码不得再打开这份库。旧代码不认识这个标志，闸门在版本选择与恢复入口。
"""
from __future__ import annotations

import time
from pathlib import Path

import residents
import resident_scenes as scenes
import schema_meta

BACKFILL_KEY = "chatroom_members_backfill"
TRIGGERS = ("trg_chatroom_rooms_default_members", "trg_chatroom_rooms_members_cleanup",
            "trg_chatroom_messages_seq", "trg_chatroom_messages_revoked",
            "trg_chatroom_rooms_legacy_slot_writes")
LEGACY_READER = 3
DEVIATION_READER = scenes.MEMBER_CHANGE_READER
OWNER = scenes.OWNER
# 旧房型的默认成员及其顺序；只用于回填和建房触发器。
LEGACY_ROSTERS = {
    scenes.GROUP: (OWNER, residents.PRIMARY, residents.COMPANION),
    scenes.DIRECT: (OWNER, residents.COMPANION),
}
# 旧成对列只在迁移与旧版本写入翻译里出现；列名前缀就是原槽位 ID。
LEGACY_SLOT_FIELDS = ("model", "persona")


class MigrationHalted(RuntimeError):
    """回填前核对发现异常房；不写任何成员，原样列出差异。"""

    def __init__(self, anomalies: list[dict]):
        super().__init__(f"聊天室成员回填已停止：{len(anomalies)} 处异常")
        self.anomalies = anomalies


async def _columns(db, table: str) -> set[str]:
    return {row[1] for row in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()}


async def _table_exists(db, table: str) -> bool:
    row = await (await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,))).fetchone()
    return row is not None


async def ensure_schema(db) -> None:
    """幂等结构：成员表、全局消息序号、成员版本与兼容元数据。不写成员。"""
    await schema_meta.ensure(db)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS chatroom_members (
            room_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            joined_seq INTEGER NOT NULL,
            left_seq INTEGER,
            persona TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (room_id, member_id, joined_seq),
            CHECK (left_seq IS NULL OR left_seq >= joined_seq)
        )
    """)
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_chatroom_members_current "
        "ON chatroom_members(room_id, member_id) WHERE left_seq IS NULL")
    await db.execute(
        "CREATE TABLE IF NOT EXISTS chatroom_message_seq ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), value INTEGER NOT NULL)")
    # 只挂了部分聊天表的旧库（离线工具、测试夹具）没有消息表时不建消息序号。
    if await _table_exists(db, "chatroom_messages"):
        if "seq" not in await _columns(db, "chatroom_messages"):
            await db.execute("ALTER TABLE chatroom_messages ADD COLUMN seq INTEGER")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chatroom_msg_seq ON chatroom_messages(room_id, seq)")
    if "member_version" not in await _columns(db, "chatroom_rooms"):
        await db.execute("ALTER TABLE chatroom_rooms ADD COLUMN member_version INTEGER NOT NULL DEFAULT 0")


def _now_sql() -> str:
    return "((julianday('now') - 2440587.5) * 86400.0)"


def _slot_value(columns: set[str], member: str, field: str, row: str = "NEW") -> str:
    column = f"{member}_{field}"
    return f"COALESCE({row}.{column}, '')" if column in columns else "''"


REVOKED_TRIGGER = (
    "CREATE TRIGGER trg_chatroom_messages_revoked BEFORE INSERT ON chatroom_messages "
    "WHEN NEW.sender <> 'system' AND EXISTS (SELECT 1 FROM chatroom_members WHERE room_id = NEW.room_id) "
    "AND NOT EXISTS (SELECT 1 FROM chatroom_members WHERE room_id = NEW.room_id "
    "AND member_id = NEW.sender AND left_seq IS NULL) "
    "BEGIN SELECT RAISE(ABORT, 'chatroom_member_revoked'); END"
)


async def _refresh_revoked_trigger(db) -> None:
    """已迁移的库：早先版本装的撤权断言只拦曾入房者，启动时按本版条件刷新；没装过的不动。"""
    row = await (await db.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='trg_chatroom_messages_revoked'")).fetchone()
    if row is None or row[0] == REVOKED_TRIGGER:
        return
    await db.execute("BEGIN IMMEDIATE")
    try:
        await db.execute("DROP TRIGGER IF EXISTS trg_chatroom_messages_revoked")
        await db.execute(REVOKED_TRIGGER)
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


async def _install_triggers(db) -> None:
    """按当前列结构生成触发器；最小化的旧表没有成对列时按空覆盖处理。"""
    room_cols = await _columns(db, "chatroom_rooms")
    has_messages = await _table_exists(db, "chatroom_messages")
    created = "NEW.created_at" if "created_at" in room_cols else _now_sql()
    kinds = ",".join(f"'{kind}'" for kind in LEGACY_ROSTERS)
    inserts = []
    for kind, roster in LEGACY_ROSTERS.items():
        for position, member in enumerate(roster):
            persona = "''" if member == OWNER else _slot_value(room_cols, member, "persona")
            model = "''" if member == OWNER else _slot_value(room_cols, member, "model")
            inserts.append(
                "INSERT OR IGNORE INTO chatroom_members(room_id, member_id, position, joined_seq, left_seq, "
                f"persona, model, created_at, updated_at) SELECT NEW.id, '{member}', {position}, 0, NULL, "
                f"{persona}, {model}, {created}, {created} WHERE NEW.type = '{kind}';")
    statements = [
        "DROP TRIGGER IF EXISTS trg_chatroom_rooms_default_members",
        "CREATE TRIGGER trg_chatroom_rooms_default_members AFTER INSERT ON chatroom_rooms "
        f"WHEN NEW.type IN ({kinds}) BEGIN " + " ".join(inserts) + " END",
        "DROP TRIGGER IF EXISTS trg_chatroom_rooms_members_cleanup",
        "CREATE TRIGGER trg_chatroom_rooms_members_cleanup AFTER DELETE ON chatroom_rooms "
        "BEGIN DELETE FROM chatroom_members WHERE room_id = OLD.id; END",
    ]
    if has_messages:
        statements += [
            "DROP TRIGGER IF EXISTS trg_chatroom_messages_seq",
            "CREATE TRIGGER trg_chatroom_messages_seq AFTER INSERT ON chatroom_messages WHEN NEW.seq IS NULL "
            "BEGIN UPDATE chatroom_message_seq SET value = value + 1 WHERE id = 1; "
            "UPDATE chatroom_messages SET seq = (SELECT value FROM chatroom_message_seq WHERE id = 1) "
            "WHERE rowid = NEW.rowid; END",
            # 运行时断言：有成员名单的房间里，已经离开或从未加入的人（撤权后重放、旧版本回退后的写入、
            # 绕过业务核对的裸写）都不能署名落库。
            "DROP TRIGGER IF EXISTS trg_chatroom_messages_revoked",
            REVOKED_TRIGGER,
        ]
    slot_columns = [f"{member}_{field}" for member in residents.LEGACY_IDS for field in LEGACY_SLOT_FIELDS
                    if f"{member}_{field}" in room_cols]
    statements.append("DROP TRIGGER IF EXISTS trg_chatroom_rooms_legacy_slot_writes")
    if slot_columns:
        # 本版起成对列冻结、只读成员表；这里只把旧版本代码写入的成对列翻译进成员表。
        updates = []
        for member in residents.LEGACY_IDS:
            for field in LEGACY_SLOT_FIELDS:
                column = f"{member}_{field}"
                if column in room_cols:
                    updates.append(
                        f"UPDATE chatroom_members SET {field} = COALESCE(NEW.{column}, ''), updated_at = {_now_sql()} "
                        f"WHERE room_id = NEW.id AND member_id = '{member}' AND left_seq IS NULL "
                        f"AND NEW.{column} IS NOT OLD.{column};")
        statements.append(
            f"CREATE TRIGGER trg_chatroom_rooms_legacy_slot_writes AFTER UPDATE OF {', '.join(slot_columns)} "
            "ON chatroom_rooms BEGIN " + " ".join(updates) + " END")
    for statement in statements:
        await db.execute(statement)


def _legacy_visible_sql(reader: str) -> str:
    """回填核对用的旧可见规则：按房型推导的成员即读者与作者。只在本模块出现。"""
    branches = []
    for kind, roster in LEGACY_ROSTERS.items():
        if reader in roster:
            senders = ",".join(f"'{value}'" for value in (*roster, "system"))
            branches.append(f"(r.type='{kind}' AND m.sender IN ({senders}))")
    return "(" + " OR ".join(branches) + ")" if branches else "0"


async def plan(db) -> tuple[list[dict], list[dict]]:
    """逐房核对：房型可识别、尚无成员行、每条消息作者都在旧规则名单内。"""
    room_cols = await _columns(db, "chatroom_rooms")
    pick = ["id", "type"] + [f"{m}_{f}" for m in residents.LEGACY_IDS for f in LEGACY_SLOT_FIELDS
                             if f"{m}_{f}" in room_cols]
    rows = await (await db.execute(f"SELECT {', '.join(pick)} FROM chatroom_rooms ORDER BY id")).fetchall()
    has_messages = await _table_exists(db, "chatroom_messages")
    rooms, anomalies = [], []
    for row in rows:
        room = dict(zip(pick, row))
        roster = LEGACY_ROSTERS.get(room["type"])
        if roster is None:
            anomalies.append({"room_id": room["id"], "issue": "unknown_type", "detail": str(room["type"])})
            continue
        existing = await (await db.execute(
            "SELECT COUNT(*) FROM chatroom_members WHERE room_id=?", (room["id"],))).fetchone()
        if existing[0]:
            anomalies.append({"room_id": room["id"], "issue": "partial_members", "detail": str(existing[0])})
            continue
        senders = [r[0] for r in await (await db.execute(
            "SELECT DISTINCT sender FROM chatroom_messages WHERE room_id=? ORDER BY sender", (room["id"],))).fetchall()
                   ] if has_messages else []
        foreign = [s for s in senders if s != "system" and s not in roster]
        if foreign:
            anomalies.append({"room_id": room["id"], "issue": "foreign_sender", "detail": ",".join(map(str, foreign))})
            continue
        room["members"] = [
            {"member_id": member, "position": position,
             "model": "" if member == OWNER else str(room.get(f"{member}_model") or ""),
             "persona": "" if member == OWNER else str(room.get(f"{member}_persona") or "")}
            for position, member in enumerate(roster)
        ]
        rooms.append(room)
    return rooms, anomalies


async def _assign_sequence(db) -> int:
    if not await _table_exists(db, "chatroom_messages"):
        await db.execute("INSERT OR REPLACE INTO chatroom_message_seq(id, value) VALUES (1, 0)")
        return 0
    message_cols = await _columns(db, "chatroom_messages")
    order = "created_at, rowid" if "created_at" in message_cols else "rowid"
    await db.execute(
        "UPDATE chatroom_messages SET seq = o.n FROM (SELECT rowid AS rid, "
        f"ROW_NUMBER() OVER (ORDER BY {order}) AS n FROM chatroom_messages) AS o "
        "WHERE o.rid = chatroom_messages.rowid")
    top = (await (await db.execute("SELECT COALESCE(MAX(seq), 0) FROM chatroom_messages")).fetchone())[0]
    await db.execute("INSERT OR REPLACE INTO chatroom_message_seq(id, value) VALUES (1, ?)", (int(top),))
    return int(top)


async def _verify(db, rooms: list[dict]) -> None:
    """写完立即在同一事务里复核：名单、顺序、覆盖，以及每位旧读者逐房可见条数与旧规则一致。"""
    for room in rooms:
        current = await scenes.roster(db, room["id"])
        expected = [(m["member_id"], m["position"], m["model"], m["persona"]) for m in room["members"]]
        actual = [(s.member, s.position, s.model, s.persona) for s in current.current]
        if actual != expected or len(current.stints) != len(expected):
            raise RuntimeError(f"成员回填核对不一致：{room['id']}")
        for reader in current.speakers if await _table_exists(db, "chatroom_messages") else ():
            new = (await (await db.execute(
                "SELECT COUNT(*) FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
                f"WHERE m.room_id=? AND {scenes.history_filter(reader)}", (room["id"],))).fetchone())[0]
            old = (await (await db.execute(
                "SELECT COUNT(*) FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
                f"WHERE m.room_id=? AND {_legacy_visible_sql(reader)}", (room["id"],))).fetchone())[0]
            if new != old:
                raise RuntimeError(f"成员回填可见范围不一致：{room['id']}")
    if not await _table_exists(db, "chatroom_messages"):
        return
    missing = (await (await db.execute("SELECT COUNT(*) FROM chatroom_messages WHERE seq IS NULL")).fetchone())[0]
    duplicate = (await (await db.execute(
        "SELECT COUNT(*) FROM (SELECT seq FROM chatroom_messages GROUP BY seq HAVING COUNT(*) > 1)")).fetchone())[0]
    if missing or duplicate:
        raise RuntimeError("消息序号回填不完整")


async def migrate(db, *, fault=None) -> dict:
    """幂等：已完成直接返回；有异常房不写任何成员；成功时名单、序号、触发器与完成标记同事务提交。

    fault 只供测试在写入中途注入故障，验证失败回滚不留半套。
    """
    await ensure_schema(db)
    await db.commit()
    if await schema_meta.read(db, BACKFILL_KEY):
        await _refresh_revoked_trigger(db)
        return {"status": "ready"}
    await db.execute("BEGIN IMMEDIATE")
    try:
        if await schema_meta.read(db, BACKFILL_KEY):
            await db.rollback()
            return {"status": "ready"}
        rooms, anomalies = await plan(db)
        if anomalies:
            await db.rollback()
            return {"status": "halted", "anomalies": anomalies}
        top = await _assign_sequence(db)
        now = time.time()
        for room in rooms:
            for member in room["members"]:
                await db.execute(
                    "INSERT INTO chatroom_members(room_id, member_id, position, joined_seq, left_seq, persona, model, "
                    "created_at, updated_at) VALUES (?,?,?,0,NULL,?,?,?,?)",
                    (room["id"], member["member_id"], member["position"], member["persona"], member["model"], now, now))
            if fault:
                fault(room["id"])
        await _install_triggers(db)
        await _verify(db, rooms)
        summary = {"rooms": len(rooms), "messages": top, "completed_at": now}
        await schema_meta.write(db, BACKFILL_KEY, summary)
        await schema_meta.raise_min_reader(db, LEGACY_READER)
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return {"status": "migrated", **summary}


_ROOMS_SQL = "SELECT id, type FROM chatroom_rooms ORDER BY id"
_STINTS_SQL = "SELECT room_id, member_id, joined_seq, left_seq FROM chatroom_members"


def _deviations(rooms, stints) -> list[str]:
    by_room: dict[str, list] = {}
    for room_id, member, joined, left in stints:
        by_room.setdefault(room_id, []).append((member, joined, -1 if left is None else left))
    result = []
    for room_id, kind in rooms:
        default = LEGACY_ROSTERS.get(kind)
        if default is not None and sorted(by_room.get(room_id, [])) != sorted((m, 0, -1) for m in default):
            result.append(room_id)
    return result


async def deviates(db, room_id: str) -> bool:
    rooms = await (await db.execute("SELECT id, type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchall()
    stints = await (await db.execute(_STINTS_SQL + " WHERE room_id=?", (room_id,))).fetchall()
    return bool(_deviations(rooms, stints))


async def deviating_rooms(db) -> list[str]:
    """成员与旧房型默认名单不一致的旧房型房间（有人加入、离开或重进）；旧协议无法表达它们。"""
    rooms = await (await db.execute(_ROOMS_SQL)).fetchall()
    return _deviations(rooms, await (await db.execute(_STINTS_SQL)).fetchall())


def deviating_rooms_sync(conn) -> list[str]:
    """离线维护工具（按月归档等）用：迁移前的旧库没有成员表，也就没有偏离。"""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatroom_members'").fetchone():
        return []
    return _deviations(conn.execute(_ROOMS_SQL).fetchall(), conn.execute(_STINTS_SQL).fetchall())


def default_roster(room_id: str, kind: str, *, version: int = 0) -> scenes.Roster:
    """旧房型新建时的默认成员投影；供只替身了房间读取的测试使用，运行时成员一律读表。"""
    members = LEGACY_ROSTERS.get(kind)
    if members is None:
        raise residents.IdentityError()
    return scenes.Roster(room_id, kind, version, tuple(
        scenes.Stint(member, position, 0) for position, member in enumerate(members)))


async def migrate_file(path) -> dict:
    """测试或离线核对时对一份独立库执行同样的迁移；不接触配置里的正式库。"""
    from db_connection import connect_db
    async with connect_db(Path(path)) as db:
        return await migrate(db)
