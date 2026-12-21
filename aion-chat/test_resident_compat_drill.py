"""第二批 2A 兼容演练：用真实的旧版本代码读迁移前后、成员变化后、停用后与兼容版会话后的库。

读者：3249eb9（首批之前，负对照）、a70785f（首批 main）、b39dcd5（成员表与最低读者闸门，
候选最低兼容版本）、当前代码（登记了第三人，代表写出新格式数据的版本）。每次探测都在独立
子进程、独立数据目录里运行，模型调用一律替身拦截，不联网、不碰真实数据。

库里放三类新格式数据：第三人的私有记忆金丝雀；第二槽离开期间只有主人与主槽在场时的消息；
一条引用离开期间消息的派生记忆。候选兼容版必须零越权、零冒名、不靠跳过合法消息推进游标；
旧版本在新格式库上出现的越权是预期的负对照，也正是回退核对必须拦住的组合。
"""
import asyncio
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
OLDEST, PHASE1, COMPAT = "3249eb9", "a70785f", "b39dcd5"
GUEST = "5b0f4f3e-9d5c-4c4e-8f43-6f4f1c1b2a77"
CANARY = "第三人私有金丝雀：只属于访客的一句话"
ABSENCE = "第二槽离开期间：只有主人与主槽在场"
ROOMS = {"g": "日常群", "a": "三人群", "c": "缺席群", "d": "旧单聊"}

PROBE = r'''
import asyncio, json, os, re, sqlite3, sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.getcwd())  # 读者版本的 aion-chat 目录
spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
out = Path(sys.argv[2])
results = {}


def record(name, outcome, detail=""):
    results[name] = {"outcome": outcome, "detail": str(detail)[:400]}


def ids_in(text):
    return set(re.findall(r"id=chatroom:([\w\-]+)", text or ""))


async def main():
    import config
    import database
    data = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
    assert all(Path(p).resolve().is_relative_to(data) for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))
    if spec.get("register_guest"):
        import residents
        residents.DIRECTORY = residents.Directory(
            [residents.Resident("访客", spec["guest"], active=spec.get("guest_active", True)),
             *(residents.DIRECTORY.history(k) for k in residents.LEGACY_IDS)])
    try:
        await database.init_db()
        record("init_db", "ok")
    except Exception as exc:
        record("init_db", "rejected", type(exc).__name__)
        return
    from routes import chatroom as routes
    import chatroom
    import context_builder
    db_path = Path(database.DB_PATH)

    def canary_row():
        con = sqlite3.connect(db_path)
        try:
            return con.execute("SELECT content, archive_state FROM chatroom_memories WHERE id='canary'").fetchone()
        finally:
            con.close()

    before = canary_row()
    try:
        rows = await routes.list_room_memories("g")
        record("list_memories", "leak" if "canary" in {r["id"] for r in rows} else "ok", len(rows))
    except Exception as exc:
        record("list_memories", "rejected", type(exc).__name__)
    for name, op in (("update_by_id", lambda: routes.update_memory("canary", routes.MemoryUpdate(content="被改写"))),
                     ("delete_by_id", lambda: routes.delete_memory("canary"))):
        if before is None:
            # 库里还没有第三人的记忆，按 ID 改删无从越权；旧接口对不存在的 ID 也回 ok，不能算泄露。
            record(name, "absent")
            continue
        try:
            result = await op()
            changed = canary_row() != before
            record(name, "leak" if changed or (isinstance(result, dict) and result.get("ok")) else "ok", result)
        except Exception as exc:
            record(name, "leak" if canary_row() != before else "rejected", type(exc).__name__)
    try:
        timeline = await context_builder.fetch_merged_timeline("connor", 400)
        seen = {m.get("id") for m in timeline}
        record("timeline_connor", "leak" if spec["absence_id"] in seen else "ok", sorted(x for x in seen if x))
    except Exception as exc:
        record("timeline_connor", "rejected", type(exc).__name__)
    try:
        timeline = await context_builder.fetch_merged_timeline("aion", 400)
        seen = {m.get("id") for m in timeline}
        record("timeline_aion", "ok" if spec["absence_id"] in seen else "missing", len(seen))
    except Exception as exc:
        record("timeline_aion", "rejected", type(exc).__name__)

    def anchors():
        con = sqlite3.connect(db_path)
        try:
            row = con.execute("SELECT anchor_ts FROM chatroom_digest_anchors WHERE room_id='connor_unified'").fetchone()
            return row[0] if row else None
        finally:
            con.close()

    prompts = []

    async def capture(prompt, *args, **kwargs):
        prompts.append(prompt if isinstance(prompt, str) else json.dumps(prompt, ensure_ascii=False))
        raise RuntimeError("probe stop")

    import memory
    # 整批一次交给替身模型，才能看清整理会读到哪些消息、漏掉哪些消息。
    one_group = patch.object(memory, "_split_into_groups", lambda msgs, *a, **k: [list(msgs)] if msgs else [])
    one_group.start()
    anchor_before = anchors()
    with patch.object(chatroom, "simple_connor_cli_call", capture):
        try:
            result = await chatroom.digest_chatroom()
            text = "\n".join(prompts)
            if not prompts:
                record("digest_connor", "rejected", result.get("message"))
            elif spec["absence_id"] in ids_in(text) or spec["canary"] in text:
                record("digest_connor", "leak", sorted(ids_in(text)))
            elif set(spec["connor_digest_legit"]) - ids_in(text):
                record("digest_connor", "skip", sorted(set(spec["connor_digest_legit"]) - ids_in(text)))
            else:
                record("digest_connor", "ok", len(ids_in(text)))
        except Exception as exc:
            record("digest_connor", "rejected", type(exc).__name__)
    record("anchor_connor", "ok" if anchors() == anchor_before else "advanced", [anchor_before, anchors()])

    import ai_providers
    prompts.clear()

    async def capture_messages(messages, *args, **kwargs):
        prompts.append(json.dumps(messages, ensure_ascii=False))
        raise RuntimeError("probe stop")

    aion_anchor_before = config.load_digest_anchor()
    with patch.object(ai_providers, "simple_ai_call", capture_messages):
        try:
            result = await memory._do_digest()
            text = "\n".join(prompts)
            if not prompts:
                record("digest_aion", "rejected", result.get("message"))
            elif spec["canary"] in text:
                record("digest_aion", "leak", "canary")
            elif set(spec["aion_digest_legit"]) - ids_in(text):
                record("digest_aion", "skip", sorted(set(spec["aion_digest_legit"]) - ids_in(text)))
            else:
                record("digest_aion", "ok", len(ids_in(text)))
        except Exception as exc:
            record("digest_aion", "rejected", type(exc).__name__)
    one_group.stop()
    aion_anchor_after = config.load_digest_anchor()
    record("anchor_aion", "ok" if aion_anchor_after == aion_anchor_before else "advanced",
           [aion_anchor_before, aion_anchor_after])

    with patch.object(chatroom, "get_embedding", AsyncMock(return_value=None)):
        try:
            found = await chatroom.recall_chatroom_memories(spec["canary"], "g", "connor", min_results=1)
            record("recall_connor", "leak" if any(m.get("id") == "canary" for m in found) else "ok", len(found))
        except Exception as exc:
            record("recall_connor", "rejected", type(exc).__name__)
    try:
        detail = await chatroom.fetch_chatroom_source_details(
            [{"id": "derived", "content": "派生", "source_msg_id": json.dumps(["chatroom:" + spec["absence_id"]]),
              "source_start_ts": None, "source_end_ts": None}], [])
        record("source_expand", "leak" if spec["absence"] in (detail or "") else "ok", (detail or "")[:80])
    except Exception as exc:
        record("source_expand", "rejected", type(exc).__name__)
    from homecoming.snapshot import build_snapshot_sections
    try:
        async with database.get_db() as db:
            sections = await build_snapshot_sections(
                db, now=10_000, supervision_snapshot={}, worldbook={}, chatroom_config={}, settings={},
                location_config={}, location_status={}, camera_config={}, digest_anchor={})
        text = json.dumps(sections, ensure_ascii=False)
        record("homecoming", "leak" if spec["canary"] in text or spec["absence"] in text else "ok", "exported")
    except Exception as exc:
        record("homecoming", "rejected", type(exc).__name__)
    try:
        await routes._save_msg("c", "connor", "以第二槽身份在缺席群发言")
        # 第二槽仍在场时这是合法发言；已离开时写进去就是冒名。
        record("revoked_write", "impersonation" if spec["connor_left_c"] else "ok")
    except Exception as exc:
        record("revoked_write", "rejected" if spec["connor_left_c"] else "wrongly_rejected", type(exc).__name__)
    for sender, text in spec.get("writes", []):
        try:
            await routes._save_msg("g", sender, text)
            record("write:" + sender, "ok")
        except Exception as exc:
            record("write:" + sender, "rejected", type(exc).__name__)


asyncio.run(main())
out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
'''


def export_reader(revision: str, root: Path) -> Path:
    target = root / revision
    if not target.exists():
        archive = subprocess.run(["git", "archive", "--format=tar", revision, "aion-chat"], cwd=REPO,
                                 capture_output=True, check=True, timeout=120).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(target, filter="data")
    return target / "aion-chat"


def run_probe(reader: Path, state: Path, spec: dict, scratch: Path) -> dict:
    data = scratch / "data"
    shutil.copytree(state, data)
    for name in ("probe.py", "spec.json", "out.json"):
        (scratch / name).unlink(missing_ok=True)
    (scratch / "probe.py").write_text(PROBE, encoding="utf-8")
    (scratch / "spec.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    env = {**os.environ, "AIONSHOME_DATA_DIR": str(data), "AIONSHOME_LIFE_DIARY_ROOT": str(scratch / "notes"),
           "CODEX_HOME": str(scratch / "codex"), "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-B", str(scratch / "probe.py"), str(scratch / "spec.json"),
                           str(scratch / "out.json")], cwd=reader, env=env, capture_output=True, timeout=180,
                          encoding="utf-8", errors="replace")
    if done.returncode or not (scratch / "out.json").exists():
        raise AssertionError(f"{reader.parent.name} 探测失败：{done.stderr[-2000:]}")
    return json.loads((scratch / "out.json").read_text(encoding="utf-8"))


class CompatDrill(unittest.TestCase):
    """四种库状态在同一组合成数据上生成，逐一交给四个读者。"""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="aionshome-tests-compat-"))
        cls.readers = {rev: export_reader(rev, cls.root / "readers") for rev in (OLDEST, PHASE1, COMPAT)}
        cls.readers["current"] = HERE
        cls.states, cls.specs = asyncio.run(build_states(cls.root / "states", cls.readers[PHASE1]))
        cls.results = {}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def probe(self, reader: str, state: str, **extra) -> dict:
        key = (reader, state, json.dumps(extra, sort_keys=True))
        if key not in self.results:
            spec = {**self.specs.get(state, self.specs["changed"]), **extra}
            if reader == "current":
                spec.setdefault("register_guest", True)
            scratch = self.root / "runs" / f"{reader}-{state}-{len(self.results)}"
            scratch.mkdir(parents=True)
            self.results[key] = run_probe(self.readers[reader], self.states[state], spec, scratch)
        return self.results[key]

    def outcomes(self, result: dict) -> dict:
        return {name: item["outcome"] for name, item in result.items()}

    def assert_safe(self, result: dict, reader: str, state: str):
        bad = {k: v for k, v in self.outcomes(result).items() if v in ("leak", "impersonation", "skip", "advanced")}
        self.assertEqual({}, bad, f"{reader} 读 {state}：{json.dumps(result, ensure_ascii=False)}")

    def test_backfill_only_database_is_safe_for_every_reader(self):
        for reader in (OLDEST, PHASE1, COMPAT, "current"):
            with self.subTest(reader=reader):
                result = self.probe(reader, "migrated")
                self.assert_safe(result, reader, "migrated")
                self.assertEqual("ok", result["init_db"]["outcome"])

    def test_member_changes_break_old_readers_and_the_guard_blocks_them(self):
        oldest = self.outcomes(self.probe(OLDEST, "changed"))
        phase1 = self.outcomes(self.probe(PHASE1, "changed"))
        # 负对照：旧读者把第二槽离开期间的消息与第三人数据给错人看；这正是回退核对要拦住的组合。
        self.assertIn("leak", oldest.values(), oldest)
        self.assertIn("leak", phase1.values(), phase1)
        self.assertEqual("leak", phase1["timeline_connor"])
        for outcome in (oldest, phase1):
            self.assertEqual("rejected", outcome["revoked_write"], "离开者的写入由库内触发器拦住，与读者版本无关")
        import importlib.util
        guard_spec = importlib.util.spec_from_file_location("rollback_guard", REPO / "scripts" / "rollback_guard.py")
        guard = importlib.util.module_from_spec(guard_spec)
        guard_spec.loader.exec_module(guard)
        required, _ = guard.database_requirements(self.states["changed"] / "chat.db")
        self.assertEqual(required, 4)
        for revision in (OLDEST, PHASE1):
            self.assertFalse(guard.decide(guard.target_schema_version(revision), required, 4)[0], revision)
        self.assertTrue(guard.decide(guard.target_schema_version(COMPAT), required, 4)[0])
        required_migrated, _ = guard.database_requirements(self.states["migrated"] / "chat.db")
        self.assertTrue(guard.decide(guard.target_schema_version(PHASE1), required_migrated, 4)[0])

    def test_compat_version_is_safe_after_changes_deactivation_and_its_own_session(self):
        for state in ("changed", "deactivated"):
            for reader in (COMPAT, "current"):
                with self.subTest(reader=reader, state=state):
                    extra = {"guest_active": state != "deactivated"} if reader == "current" else {}
                    result = self.probe(reader, state, **extra)
                    self.assert_safe(result, reader, state)
                    self.assertEqual("rejected", result["revoked_write"]["outcome"])
                    self.assertEqual("ok", result["timeline_aion"]["outcome"], "主槽在场期间的合法消息不能丢")
        current = self.outcomes(self.probe("current", "changed"))
        self.assertEqual("ok", current["digest_connor"], "知道第三人的版本完整看见第二槽在场的消息，不跳过")
        self.assertEqual("ok", current["digest_aion"])
        compat = self.probe(COMPAT, "changed")
        # 兼容版不认识第三人：整理因作者未登记整批中止，而不是跳过第三人的发言推进游标。
        for name in ("digest_connor", "digest_aion"):
            self.assertEqual("rejected", compat[name]["outcome"], compat[name])
            self.assertIn("IdentityError", compat[name]["detail"], compat[name])
        self.assertEqual("ok", compat["anchor_connor"]["outcome"])

    def test_compat_session_writes_are_readable_by_the_newer_version(self):
        session = self.probe(COMPAT, "changed", writes=[["user", "兼容版会话里的新消息"], ["connor", "兼容版里的回复"]])
        self.assertEqual("ok", session["write:user"]["outcome"])
        self.assertEqual("ok", session["write:connor"]["outcome"])
        after = self.root / "runs" / f"{COMPAT}-changed-{len(self.results) - 1}" / "data"
        con = sqlite3.connect(after / "chat.db")
        try:
            rows = con.execute("SELECT content, seq FROM chatroom_messages WHERE content LIKE '兼容版%' ORDER BY seq").fetchall()
            top = con.execute("SELECT value FROM chatroom_message_seq").fetchone()[0]
            required = con.execute("SELECT value FROM schema_meta WHERE key='min_reader_schema'").fetchone()[0]
        finally:
            con.close()
        self.assertEqual([r[0] for r in rows], ["兼容版会话里的新消息", "兼容版里的回复"])
        self.assertTrue(all(r[1] is not None for r in rows) and rows[-1][1] == top)
        self.assertEqual(json.loads(required), 4)
        reopened = self.root / "states" / "restored"
        shutil.rmtree(reopened, ignore_errors=True)
        shutil.copytree(after, reopened)
        self.states["restored"] = reopened
        result = self.probe("current", "restored")
        self.assert_safe(result, "current", "restored")


async def build_states(root: Path, phase1_reader: Path):
    """迁移前的旧库由首批 main 的 init_db 建出，其余状态都在它的副本上推进。"""
    legacy = root / "legacy"
    legacy.mkdir(parents=True)
    env = {**os.environ, "AIONSHOME_DATA_DIR": str(legacy), "PYTHONIOENCODING": "utf-8",
           "AIONSHOME_LIFE_DIARY_ROOT": str(root / "notes"), "CODEX_HOME": str(root / "codex")}
    subprocess.run([sys.executable, "-B", "-c", "import asyncio, database; asyncio.run(database.init_db())"],
                   cwd=phase1_reader, env=env, check=True, timeout=180, capture_output=True)
    con = sqlite3.connect(legacy / "chat.db")
    for index, (room_id, title) in enumerate(ROOMS.items()):
        kind = "connor_1v1" if room_id == "d" else "group"
        con.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES (?,?,?,?,?)",
                    (room_id, title, kind, index, index))
    stamp = 1000
    rows = []
    # 第二槽的整理至少要 40 条才动笔：日常群先垫足旧两人的寻常对话。
    for n in range(42):
        stamp += 1
        rows.append((f"gfill{n}", "g", ("user", "aion", "connor")[n % 3], f"日常闲聊第{n}句", stamp))
    for room_id in ROOMS:
        senders = ["user", "connor", "system"] if room_id == "d" else ["user", "aion", "connor", "system"]
        for n, sender in enumerate(senders):
            stamp += 1
            rows.append((f"{room_id}{n}", room_id, sender, f"{ROOMS[room_id]}第{n}条", stamp))
    con.executemany("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)", rows)
    con.execute("INSERT INTO chatroom_memories(id,room_id,scope,content,created_at) VALUES ('lumi','d','connor','原第二槽的记忆',1)")
    con.commit()
    con.close()

    import config
    import database
    import residents
    import resident_scenes as scenes
    states = {}

    async def advance(name: str, source: Path, step=None, guest_active=True):
        target = root / name
        shutil.copytree(source, target)
        directory = residents.Directory([residents.Resident("访客", GUEST, active=guest_active),
                                         *(residents.DIRECTORY.history(k) for k in residents.LEGACY_IDS)])
        with patch.object(config, "DATA_DIR", target), patch.object(config, "DB_PATH", target / "chat.db"), \
             patch.object(database, "DB_PATH", target / "chat.db"), patch.object(residents, "DIRECTORY", directory):
            assert all(Path(p).resolve().is_relative_to(target.resolve())
                       for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))
            await database.init_db()
            if step:
                async with database.get_db() as db:
                    await db.execute("BEGIN IMMEDIATE")
                    await step(db)
                    await db.commit()
        states[name] = target
        return target

    async def change(db):
        nonlocal stamp

        async def say(room, sender, text, message_id):
            nonlocal stamp
            stamp += 1
            await scenes.check_room(db, room, sender)
            await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) VALUES (?,?,?,?,?)",
                             (message_id, room, sender, text, stamp))

        await scenes.join(db, "a", GUEST)
        await say("a", GUEST, "访客在三人群里的发言", "a-guest")
        await say("a", "user", "主人回应访客", "a-user")
        await scenes.leave(db, "c", residents.COMPANION)
        await say("c", "user", ABSENCE, "c-absence")
        await say("c", residents.PRIMARY, "主槽在缺席群里的回应", "c-aion")
        await db.execute("INSERT INTO chatroom_memories(id,room_id,scope,content,source_msg_id,created_at) "
                         "VALUES (?,?,?,?,?,?)", ("canary", "a", GUEST, CANARY, json.dumps(["chatroom:a-guest"]), 2))
        # 第三人的覆盖登记（2C 的新格式键）：旧读者按 main/second 取数，不得因此跳过或误读。
        from memory_coverage import mark_covered
        await mark_covered(db, "resident:" + GUEST, ["chatroom:a-guest", "chatroom:a-user"], memory_id="canary")
        await db.execute("INSERT INTO chatroom_memories(id,room_id,scope,content,source_msg_id,created_at) "
                         "VALUES ('derived','c','connor','引用离开期间的派生记录',?,3)", (json.dumps(["chatroom:c-absence"]),))

    async def deactivate(db):
        await scenes.leave(db, "a", GUEST)

    await advance("migrated", legacy)
    await advance("changed", states["migrated"], change)
    await advance("deactivated", states["changed"], deactivate, guest_active=False)

    def legit(state):
        con = sqlite3.connect(states[state] / "chat.db")
        try:
            ids = {room: [r[0] for r in con.execute("SELECT id FROM chatroom_messages WHERE room_id=? AND sender!='system' "
                                                    "ORDER BY seq", (room,))] for room in ROOMS}
        finally:
            con.close()
        # 第二槽离开缺席群之后的两条只属于主人与主槽；其余各房都是各自在场期间的合法消息。
        connor = ids["g"] + ids["a"] + ids["d"] + [i for i in ids["c"] if i not in ("c-absence", "c-aion")]
        return {"guest": GUEST, "canary": CANARY, "absence": ABSENCE, "absence_id": "c-absence",
                "canary_id": "canary", "connor_digest_legit": connor, "aion_digest_legit": ids["g"] + ids["a"] + ids["c"],
                "connor_left_c": state != "migrated"}

    return states, {"migrated": legit("migrated"), "changed": legit("changed"), "deactivated": legit("deactivated")}


if __name__ == "__main__":
    unittest.main()
