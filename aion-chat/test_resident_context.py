"""基线 cb0bf63：独立进程运行真实入口，只有外部输入与线路使用合成替身。"""
import asyncio
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

GOLD = Path(__file__).with_name("test_resident_context.golden.json")


class ResidentContextTest(unittest.TestCase):
    def test_model_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "actual.json"
            subprocess.run([sys.executable, "-B", __file__, str(target)], check=True, timeout=90)
            self.assertEqual(GOLD.read_text(encoding="utf-8"), target.read_text(encoding="utf-8"))


async def capture(target):
    root = target.parent.resolve()
    os.environ.update(AIONSHOME_DATA_DIR=str(root / "data"), AIONSHOME_LIFE_DIARY_ROOT=str(root / "notes"),
                      CODEX_HOME=str(root / "cli"), HOME=str(root), USERPROFILE=str(root))
    import config
    import database
    assert all(Path(p).resolve().is_relative_to(root)
               for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))
    import ai_providers as ai
    import autonomy
    import chatroom
    import context_builder
    from routes import chat, chatroom as cr
    from context_blocks import ContextSegment, CTX_RULES, CTX_MEMORY

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(stamp, tz)

        @classmethod
        def fromtimestamp(cls, value, tz=None):
            dt = super().fromtimestamp(value, tz or timezone.utc)
            return dt if tz else dt.replace(tzinfo=None)

    random.seed(723)
    stamp = 1700000000
    world = dict(ai_name="甲", user_name="读者", ai_persona="折纸", user_persona="看海",
                 system_prompt="短句", system_prompt_enabled=True)
    settings = dict(connor_name="乙", connor_persona="画画", aion_model="red",
                    connor_model="blue", reply_order="aion")
    frames = []

    async def provider(messages, model, meta, *args, **kwargs):
        frames.append(dict(model=model, messages=json.loads(json.dumps(messages)),
                           prompt=ai._build_cli_prompt(messages),
                           scope=ai._codex_session_scope_key(meta),
                           persistent=ai._should_use_persistent_cli_session(meta)))
        nonlocal stamp
        stamp += 1
        yield "纸船"

    async def run(request, count):
        nonlocal stamp
        stamp += 60
        start = len(frames)
        response = await request
        async for _ in response.body_iterator:
            pass
        assert len(frames) == start + count, (start, len(frames))

    await database.init_db()
    async with database.get_db() as db:
        await db.execute("INSERT INTO conversations(id,title,model,created_at,updated_at) VALUES('p','P','red',1,1)")
        await db.executemany("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,1,1)",
                             [('g','G','group'), ('d','D','connor_1v1')])
        await db.execute("INSERT INTO messages(id,conv_id,role,content,created_at) VALUES('m','p','user','旧信',?)",
                         (stamp - 10,))
        await db.commit()

    with ExitStack() as stack:
        def fix(obj, name, value):
            stack.enter_context(patch.object(obj, name, value))

        fix(sys.modules["time"], "time", lambda: stamp)
        for module in [context_builder, chat]:
            fix(module, "datetime", Clock)
        for module in [context_builder, chat, chatroom, autonomy]:
            fix(module, "load_worldbook", lambda: world)
        for module in [cr, chatroom]:
            fix(module, "load_chatroom_config", lambda: settings)
        for module in [chat, chatroom]:
            fix(module, "load_codex_custom_instructions", lambda: "合成指令")
            fix(module, "build_context_segments", AsyncMock(return_value=[
                ContextSegment(CTX_RULES, "工具：仅纸笔"), ContextSegment(CTX_MEMORY, "资料：潮汐")]))
        for module in [chat, cr, autonomy, ai]:
            fix(module, "stream_ai", provider)
        fix(chatroom, "_read_connor_persona", lambda: "画画")
        fix(chatroom, "append_now_playing_state", AsyncMock())
        fix(chatroom, "get_embedding", AsyncMock(return_value=[1.0, 0.0]))
        fix(chatroom, "build_memory_blocks", AsyncMock(return_value=dict(runtime_block="正午", memory_block="海风")))
        digest = chat.instant_digest

        async def timed_digest(*args, **kw):
            nonlocal stamp
            stamp += 1
            return await digest(*args, **kw)

        fix(chat, "instant_digest", timed_digest)
        fix(chat, "build_health_summary", AsyncMock(return_value=""))
        fix(chat, "build_now_playing_block", AsyncMock(return_value=""))
        fix(chat, "build_surfacing_memories", AsyncMock(return_value=([], set())))
        fix(chat, "recall_memories", AsyncMock(return_value=([], [])))
        fix(chat, "export_conversation", AsyncMock())
        fix(chat.manager, "broadcast", AsyncMock())
        fix(chat, "resolve_model_key", lambda *a, **k: "red")
        for module in [chat, cr]:
            fix(module, "resolve_model_transport_mode", lambda *a: "buffered")
        fix(cr.cam, "reset_patrol_timer", lambda *a: None)
        await run(chat.send_message("p", chat.MsgCreate(content="来信")), 1)
        await run(chat.edit_resend_message("m", chat.MsgEditResend(content="改信")), 1)
        await run(chat.regenerate_message("p"), 1)
        await run(cr.send_message("d", cr.MsgSend(content="星星")), 1)
        async with database.get_db() as db:
            row = await (await db.execute("SELECT id FROM chatroom_messages WHERE sender='connor'")).fetchone()
        await cr._process_chatroom_commands("[MEMORY:蓝色风车]", "d", "connor", row[0], asyncio.Queue())
        result = await chatroom.digest_chatroom()
        assert result["ok"] and result["new_memories_count"] == 0, result
        matches = await chatroom.recall_chatroom_memories("蓝色风车", scope="connor")
        assert [m["content"] for m in matches] == ["蓝色风车"], matches
        await run(cr.send_message("g", cr.MsgSend(content="@乙 你好")), 1)
        async with database.get_db() as db:
            await db.execute("UPDATE chatroom_rooms SET include_cross_messages=0 WHERE id='g'")
            await db.commit()
        await run(cr.send_message("g", cr.MsgSend(content="一起折船")), 2)
        for actor in ("aion", "connor"):
            await autonomy._call_actor(actor, await autonomy._actor_context(actor))
        assert len(frames) == 9
        assert "折纸" in frames[0]["prompt"] and "折纸" not in frames[3]["prompt"]
        assert "星星" in frames[4]["prompt"] and "星星" not in frames[6]["prompt"]
        assert [x["model"] for x in frames[5:7]] == ["red", "blue"]
        assert all(not x["persistent"] for x in frames[-2:])
        world["ai_persona"] = "变更人格"
        assert "变更人格" in ai._build_cli_prompt(await autonomy._actor_context("aion"))
        target.write_text(json.dumps(frames, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) == 2 and Path(sys.argv[1]).name == "actual.json":
        target = Path(sys.argv[1]).resolve()
        if not target.is_relative_to(Path(tempfile.gettempdir()).resolve()) or any(target.parent.iterdir()):
            raise ValueError("只允许在空的临时目录生成合成快照")
        with asyncio.Runner() as loop, patch("socket.socket.connect", side_effect=AssertionError("禁止联网")), \
             patch("subprocess.Popen", side_effect=AssertionError("禁止启动外部进程")):
            loop.run(capture(Path(sys.argv[1])))
    else:
        unittest.main()
