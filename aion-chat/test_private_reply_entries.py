"""岚私聊三个回复入口（发送、编辑重发、重新生成）的接线金样。

B1 把三条回复流水线收成一个回复核心。B0 金样（test_chat_behavior_golden）录的是客户端看得到的结果，
test_resident_context 录的是模型完整输入；这里补它们碰不到的一层：入口参数有没有送到该去的地方，
每个标签处理器和工具二次回复是否照常接线、带什么来源参数。处理器本身用记录替身代替，只看“谁被调用、
带了什么”，不重复测处理器的行为。

覆盖 B0 说明第四节列为未覆盖的部分：剧场、快速模式、MCP、通话、猜拳回合，以及玩具、手环、抱枕、
HOME、瑞幸、微信、会客厅、未来信、日程、小组件、生图、生歌、文档、地点、动态、摄像头等标签的接线。

跑测试：scripts/run-tests.ps1 -Name test_private_reply_entries
重录金样（只在接线变化已获批准时）：python -B test_private_reply_entries.py --update-golden
"""
import asyncio
import collections
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

GOLD = Path(__file__).with_name("test_private_reply_entries.golden.json")
CAPTURE_TIMEOUT = 110

PLAIN = "好。"
# 一条回复里放齐所有在回复核心里接线的标签。处理器是记录替身、原样返回正文，
# 这里的标签只为让核心里按正文识别的那几步（点歌、桌宠、摄像头、二次回复、生图、生歌、剧场等）真的走到。
ALL_TAGS = ("好的。[MUSIC:晴天][TOY:3][PET:wave][CAM_CHECK][查看动态:4]"
            "[WEB_SEARCH:潮汐][WEB_EXTRACT:https://example.invalid/a][DOC_READ:doc_1|info]"
            "[WEATHER:北京][POI_SEARCH:咖啡][视频电话][SELFIE:海边]"
            "[SONG]海风[/SONG][MOMENT:折了纸船|true][MEMORY:蓝色风车][转账:5元]"
            "[剧场属性：力量 +2][剧场道具：火把]")
THEATER_TAGS = "好，帮你一把。[剧场属性：力量 +2][剧场属性：hp -5][剧场道具：火把]"
THEATER_ID = "b1-theater"
FAULT_REPLY = "先说一句。[MEMORY:不会被记下]"
FAULT_SCENARIOS = ("send-fault", "edit-fault", "regen-fault")
MCP_MARK = "[MCP 回执标记]"
VOICE_MARK = "[通话运行时标记]"
WORLD = dict(ai_name="甲", user_name="读者", ai_persona="折纸", user_persona="看海",
             system_prompt="短句", system_prompt_enabled=True)
ROUTES = {"red": {"provider": "deepseek", "model": "legacy-r"}}

_ID_RE = re.compile(r"(?<![A-Za-z0-9])([a-z][a-z0-9]*)_(\d{12,20})((?:_[A-Za-z0-9]+)*)")
_UUID_RE = re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32})(?![0-9a-f])")
_DROP_KEYS = {"created_at", "updated_at", "timestamp", "ts", "sync_seq", "expires_at", "started_at",
              "finished_at", "duration_ms", "elapsed_ms"}


class Normalizer:
    """消息 ID 等按场景内首次出现编号，时间戳不录。"""

    def __init__(self):
        self.ids: dict[str, str] = {}
        self.counts: collections.Counter = collections.Counter()

    def reset(self):
        self.ids.clear()
        self.counts.clear()

    def _token(self, match):
        full = match.group(0)
        if full not in self.ids:
            prefix = match.group(1)
            self.counts[prefix] += 1
            self.ids[full] = f"{prefix}#{self.counts[prefix]}{match.group(3) or ''}"
        return self.ids[full]

    def _uuid(self, match):
        full = match.group(0)
        if full not in self.ids:
            self.counts["uuid"] += 1
            self.ids[full] = f"uuid#{self.counts['uuid']}"
        return self.ids[full]

    def value(self, value):
        if isinstance(value, dict):
            return {k: self.value(v) for k, v in value.items() if k not in _DROP_KEYS and not k.endswith("_at")}
        if isinstance(value, (list, tuple)):
            return [self.value(v) for v in value]
        if isinstance(value, str):
            return _ID_RE.sub(self._token, _UUID_RE.sub(self._uuid, value))
        if isinstance(value, float) and value > 1_600_000_000:
            return "<ts>"
        return value


class _FakeSocket:
    """登记在连接管理器里的假客户端：广播帧与处理器调用记在同一条时间线上，先后顺序也算接线。"""

    def __init__(self, timeline):
        self.timeline = timeline
        self.headers = {"origin": "http://test"}

    async def send_text(self, text):
        self.timeline.append(["ws", _slim(json.loads(text))])

    async def close(self, *args, **kwargs):
        return None


def _patch_alias(stack, original, replacement):
    """把所有模块里指向同一对象的名字都换掉，不依赖谁从哪里导入。"""
    hit = 0
    for module in list(sys.modules.values()):
        namespace = getattr(module, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        for name, value in list(namespace.items()):
            if value is original:
                stack.enter_context(patch.object(module, name, replacement))
                hit += 1
    if not hit:
        raise AssertionError(f"没有找到要替换的对象：{original!r}")


def _slim(event):
    if event.get("type") == "debug":
        data = event.get("data") if isinstance(event.get("data"), dict) else event
        tools = data.get("tool_executions") or []
        return {"type": "debug", "has_error": bool(data.get("has_error")),
                "tools": sorted(f"{t.get('tool_name')}:{t.get('status')}" for t in tools if isinstance(t, dict))}
    return event


def _collapse(events):
    out = []
    for event in events:
        if out and event.get("type") == "chunk" and out[-1].get("type") == "chunk":
            out[-1] = {**out[-1], "content": out[-1]["content"] + event.get("content", "")}
        else:
            out.append(dict(event))
    return out


# ───────────────────────── 子进程：录制 ─────────────────────────

async def capture(target: Path) -> dict:
    root = target.parent.resolve()
    os.environ.update(AIONSHOME_DATA_DIR=str(root / "data"), AIONSHOME_LIFE_DIARY_ROOT=str(root / "notes"),
                      CODEX_HOME=str(root / "cli"), HOME=str(root), USERPROFILE=str(root))
    import config
    import database
    assert all(Path(p).resolve().is_relative_to(root)
               for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH)), "数据目录没有隔离到临时目录"
    import ankni_ai
    import autonomy_state
    import cacl
    import context_builder
    import ghost_forest
    import memory
    import native_working_memory
    import proactive_companionship
    import sentinel_dispatch
    import svakom_ai
    import toy_profiles
    import tts
    import window_toc
    import ws
    from future_letters import aionshome_adapter
    from routes import chat, moments
    from study import chat_context
    from ai_providers import CLI_STATUS_PREFIX
    from context_blocks import ContextSegment, CTX_RULES, CTX_MEMORY

    class Clock:
        now = 1_700_000_000.0

        def time(self):
            self.now += 0.001
            return self.now

    clock = Clock()
    random.seed(723)
    norm = Normalizer()
    timeline: list = []
    sock = _FakeSocket(timeline)
    script: list = []
    state = {"voice_runtime": "", "fault": False}

    def rec(name, **fields):
        timeline.append(["call", name, fields])

    def text_of(messages):
        return "\n".join(str(m.get("content") or "") for m in messages if isinstance(m, dict))

    async def provider(messages, model, meta=None, temperature=None, *args, **kwargs):
        prompt = text_of(messages)
        rec("stream_ai", model=model, temperature=temperature, max_tokens=kwargs.get("max_tokens"),
            cancel_event=kwargs.get("cancel_event") is not None,
            theater_block="[剧场·场外求助]" in prompt, voice_runtime=VOICE_MARK in prompt,
            mcp_context=MCP_MARK in prompt)
        if not script:
            raise AssertionError("脚本之外的模型调用")
        text = script.pop(0)
        # 命令行线路先报一段进度：客户端要收到 cli_status，正文里不能出现。
        yield CLI_STATUS_PREFIX + "整理思路"
        half = max(1, len(text) // 2)
        yield text[:half]
        yield text[half:]

    def fields_of(args, kwargs):
        fields = {"args": list(args)} if args else {}
        for key, value in kwargs.items():
            if callable(value):
                fields[f"{key}_callable"] = True
            elif key == "call_id":
                # 文字指令的调用号是随机串，只记有没有带上。
                fields[key] = bool(value)
            else:
                fields[key] = value
        return fields

    def text_stub(name, *, pair=False, result=None):
        """标签处理器替身：记下来源参数，原样返回正文；pair 时与真实函数一样返回（正文, 结果）。"""
        async def stub(text, *args, **kwargs):
            rec(name, **fields_of(args, kwargs))
            return (text, result) if pair else text
        return stub

    def followup_stub(name):
        """工具二次回复与延迟任务替身：在被安排时记下参数，任务本身什么都不做。"""
        def stub(*args, **kwargs):
            rec(name, **fields_of(args, kwargs))
            return asyncio.sleep(0)
        return stub

    def wrap(name, original, pick):
        """记下入口相关参数后照常调用原函数。"""
        async def spy(*args, **kwargs):
            rec(name, **pick(*args, **kwargs))
            return await original(*args, **kwargs)
        return spy

    class FakeTTS:
        def __init__(self, msg_id, voice, manager_obj, *, low_latency_first_chunk=False, paced_by_playback=False):
            rec("TTSStreamer", msg_id=msg_id, voice=voice, low_latency_first_chunk=low_latency_first_chunk,
                paced_by_playback=paced_by_playback)

        async def feed_async(self, text):
            return None

        async def flush(self):
            rec("tts.flush")

        async def abort(self):
            rec("tts.abort")

    def working_memory_begin(meta, model_key, timeline_rows, recalled, surfaced, *, whisper=False, reset=False):
        rec("working_memory.begin", timeline=bool(timeline_rows), whisper=whisper, reset=reset)

    def working_memory_commit(meta, reply):
        rec("working_memory.commit", reply=reply)

    async def cacl_turn(history, meta, msg_id, query, recalled, skip):
        rec("cacl.turn", msg_id=msg_id, query=query, skip=skip)

    async def shared_post(history, text, *, meta=None, room_messages=None):
        rec("add_shared_post", text=text)

    async def mcp_context(history, text, model_key, *, conv_id=""):
        rec("inject_private_mcp_context", text=text, conv_id=conv_id)
        history.append({"role": "user", "content": MCP_MARK})
        return True

    async def digest(actual_recent):
        rec("instant_digest", recent=len(actual_recent))
        return {"keywords": ["风车"], "topic": "", "is_search_needed": False, "status": ""}

    def voice_block(scope, conv_id, *, prosody=None):
        rec("consume_voice_call_runtime_block", scope=scope, prosody=prosody)
        return state["voice_runtime"]

    async def memory_search(text, **kwargs):
        rec("memory_search_check", **{k: kwargs[k] for k in ("original_question", "whisper_mode", "profile_query")})
        return False

    async def faulty_pat(text, **kwargs):
        rec("process_pat_commands", **kwargs)
        if state["fault"]:
            raise RuntimeError("b1 注入：后处理出错")
        return text

    async def round_aware_rps(text, **kwargs):
        rec("process_rps_commands", round=chat.reply_round_id.get(), **kwargs)
        return text

    async def finalize_tools(**kwargs):
        rec("finalize_turn_tools", supervision_command=kwargs.get("supervision_command"),
            has_error=kwargs.get("has_error"))
        return await real_finalize(**kwargs)

    async def link_previews(content, attachments):
        return chat._dedupe_attachments(list(attachments or []))

    with ExitStack() as stack:
        fix = lambda obj, name, value: stack.enter_context(patch.object(obj, name, value))
        fix(sys.modules["time"], "time", clock.time)
        stack.enter_context(patch.dict(config.MODELS, ROUTES))
        stack.enter_context(patch.dict(config.SETTINGS, {"pet_enabled": True}))
        _patch_alias(stack, config.load_worldbook, lambda: dict(WORLD))
        _patch_alias(stack, config.load_codex_custom_instructions, lambda: "合成指令")
        _patch_alias(stack, context_builder.build_context_segments, AsyncMock(return_value=[
            ContextSegment(CTX_RULES, "工具：仅纸笔"), ContextSegment(CTX_MEMORY, "资料：潮汐")]))
        _patch_alias(stack, context_builder.build_memory_blocks,
                     AsyncMock(return_value=dict(runtime_block="正午", memory_block="海风")))
        _patch_alias(stack, memory.get_embedding, AsyncMock(return_value=[1.0, 0.0]))
        _patch_alias(stack, memory.recall_memories, AsyncMock(return_value=([], [])))
        _patch_alias(stack, memory.build_surfacing_memories, AsyncMock(return_value=([], set())))
        _patch_alias(stack, config.resolve_model_transport_mode, lambda *a, **k: "buffered")
        _patch_alias(stack, sentinel_dispatch.observe_message_event, lambda event: None)
        _patch_alias(stack, proactive_companionship.process_visible_message_event,
                     AsyncMock(side_effect=lambda event, **k: (event, False)))
        _patch_alias(stack, autonomy_state.process_persona_message_event,
                     AsyncMock(side_effect=lambda event: (event, False)))
        _patch_alias(stack, ws._offer_wechat_mode_event, lambda payload: False)
        _patch_alias(stack, tts.synthesize_message_tts_later, lambda *a, **k: None)
        fix(ws.manager, "active", [sock])
        fix(ws.manager, "pet_clients", {sock: True})
        fix(ws.manager, "set_tts_fallback", lambda enabled, voice: rec("set_tts_fallback", enabled=enabled, voice=voice))
        fix(ws.manager, "set_last_sender", lambda client_id: rec("set_last_sender", client_id=client_id))
        fix(chat.cam, "reset_patrol_timer", lambda *a, **k: rec("reset_patrol_timer"))
        fix(chat, "record_aion_private_active", AsyncMock(side_effect=lambda *a, **k: rec("record_active")))
        fix(chat, "stream_ai", provider)
        fix(chat, "build_health_summary", AsyncMock(return_value=""))
        fix(chat, "build_now_playing_block", AsyncMock(return_value=""))
        fix(chat, "TTSStreamer", FakeTTS)
        fix(chat, "instant_digest", digest)
        fix(chat, "consume_voice_call_runtime_block", voice_block)
        fix(chat, "inject_private_mcp_context", mcp_context)
        fix(chat, "add_shared_post", shared_post)
        fix(chat, "_with_link_previews", link_previews)
        fix(chat, "fill_shared_preview", AsyncMock(side_effect=lambda content, atts: atts))
        fix(chat, "_is_pet_available", lambda: True)
        fix(chat, "allow_legacy_toy", lambda: True)
        fix(chat, "toy_selection_state", lambda: {"epoch": 3})
        fix(toy_profiles, "state", lambda: {"epoch": 3})
        fix(chat, "search_songs", lambda keyword, limit=5: [{"id": 1, "name": keyword, "artist": "合成歌手"}])
        fix(chat, "get_audio_url", lambda song_id: f"/static/b1/{song_id}.mp3")
        fix(cacl, "turn", cacl_turn)
        fix(native_working_memory, "begin", working_memory_begin)
        fix(native_working_memory, "commit", working_memory_commit)
        fix(chat, "_build_private_context_messages", wrap(
            "build_context", chat._build_private_context_messages,
            # 剧场场外求助的规则原文整段录下：收敛时搬动这段代码，文字一个字都不能变。
            lambda **kw: dict(whisper_mode=kw.get("whisper_mode"), query_text=kw.get("query_text"),
                              extra_rules=list(kw.get("extra_rules") or ()),
                              voice_runtime_text=kw.get("voice_runtime_text", ""))))
        fix(chat, "_build_recall_query", (lambda original: lambda *a, **kw: (
            rec("build_recall_query", query_text=kw.get("query_text")), original(*a, **kw))[1])(chat._build_recall_query))
        fix(chat, "kitchen_stream", (lambda original: lambda history, generate, **kw: (
            rec("kitchen_stream", query=kw.get("query"), scope=kw.get("scope")),
            original(history, generate, **kw))[1])(chat.kitchen_stream))
        real_study = chat_context.stream_with_study_reference
        fix(chat_context, "stream_with_study_reference", lambda ready, text, actors, meta, factory: (
            rec("study_reference", text=text, actors=list(actors)), real_study(ready, text, actors, meta, factory))[1])
        fix(chat, "_start_private_memory_search_if_requested", memory_search)
        fix(chat, "_prepare_private_memory_records", wrap(
            "prepare_memory_records", chat._prepare_private_memory_records,
            lambda text, user_text="": dict(user_text=user_text)))
        fix(chat, "_remember_song_turn", AsyncMock(side_effect=lambda user_text, reply, conv_id, user_id, ai_id: (
            rec("remember_song_turn", user_text=user_text, user_msg_id=user_id, ai_msg_id=ai_id), [])[1]))
        fix(chat, "export_conversation", AsyncMock(side_effect=lambda conv_id, *a, **k: rec("export", conv_id=conv_id)))
        fix(window_toc, "schedule_check", lambda scope, conv_id, **kw: rec("toc.schedule_check", scope=scope, **kw))
        real_finalize = chat._finalize_private_turn_tools
        fix(chat, "_finalize_private_turn_tools", finalize_tools)
        # 后处理一旦抛错就会被兜底存正文吞掉；记下来，接线替身写错时不会静悄悄地“通过”。
        fix(chat, "_save_reply_after_postprocess_error", wrap(
            "postprocess_error_fallback", chat._save_reply_after_postprocess_error, lambda *a, **k: {}))
        # 标签处理器：全部换成记录替身。
        fix(chat, "process_pat_commands", faulty_pat)
        for name in ("process_game_invites", "process_compositions",
                     "process_delegation_commands", "process_band_vibration", "process_hug_pillow_commands",
                     "process_schedule_commands", "_process_home_commands", "_process_private_wechat_commands",
                     "_process_wish_commands", "process_widget_control_commands"):
            fix(chat, name, text_stub(name))
        fix(chat, "process_rps_commands", round_aware_rps)
        fix(chat, "handle_luckin_commands", text_stub("handle_luckin_commands", pair=True, result=[]))
        fix(chat, "handle_lounge_visit_commands", text_stub("handle_lounge_visit_commands", pair=True, result=[]))
        fix(chat, "process_chat_room_note_commands", text_stub("process_chat_room_note_commands", pair=True))
        fix(chat, "finish_kitchen_reply", text_stub("finish_kitchen_reply", pair=True, result=[]))
        fix(chat, "queue_app_supervision_reply_command", text_stub(
            "queue_app_supervision_reply_command", pair=True, result={"commandId": "cmd-b1", "action": "come_home"}))
        # 与真实函数一致：没有指令时什么都不发，只记真正发出的那次。
        fix(chat, "broadcast_app_supervision_command", AsyncMock(side_effect=lambda command: rec(
            "broadcast_app_supervision_command", command=command) if command else None))
        fix(chat, "with_band_vibration_attachment", AsyncMock(side_effect=lambda msg_id, atts: (
            rec("with_band_vibration_attachment", msg_id=msg_id), atts)[1]))
        fix(svakom_ai, "process_commands", text_stub("svakom.process_commands"))
        fix(ankni_ai, "process_commands", text_stub("ankni.process_commands"))
        fix(aionshome_adapter, "process_formal_chat_letter_requests",
            text_stub("process_formal_chat_letter_requests", pair=True))
        fix(moments, "_trigger_ai_replies", followup_stub("moments._trigger_ai_replies"))
        for name in ("_delayed_cam_check", "perform_poi_check", "perform_web_search_check",
                     "perform_document_read_check", "perform_weather_check", "perform_activity_check",
                     "_delayed_video_call", "_do_image_gen", "_do_song_gen"):
            fix(chat, name, followup_stub(name))

        await database.init_db()
        # 与启动流程一致的表结构（只建表，不启动后台工作）。
        import post_sentinel
        await post_sentinel.ensure_schema()
        async with database.get_db() as db:
            await db.execute("INSERT INTO conversations(id,title,model,created_at,updated_at) "
                             "VALUES('p','P','red',1,1)")
            await db.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) "
                             "VALUES('g','G','group',1,1)")
            await db.commit()
        ghost_forest.save_session({
            "id": THEATER_ID, "title": "合成冒险", "status": "playing", "current_round": 1, "max_rounds": 20,
            "player": {"hp": 80, "max_hp": 100, "stats": {"str": 3, "dex": 3, "int": 3, "cha": 3, "lck": 3}},
            "inventory": [{"name": "火把", "count": 1, "description": "原有"}],
            "story": [{"round": 1, "narration": "林间起雾。",
                       "options": [{"key": "A", "text": "点火", "stat": "int", "dc": 8}]}],
        })
        baseline_tasks = set(asyncio.all_tasks())

        async def drain():
            current = asyncio.current_task()
            for _ in range(200):
                pending = [t for t in asyncio.all_tasks()
                           if t is not current and not t.done() and t not in baseline_tasks]
                if not pending:
                    return
                await asyncio.wait(pending, timeout=0.1)
            raise AssertionError(f"后台任务没有结束：{pending}")

        async def read(response):
            events = []
            async for chunk in response.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                for line in text.splitlines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[6:]))
            return events

        async def last(role):
            async with database.get_db() as db:
                row = await (await db.execute(
                    "SELECT id FROM messages WHERE conv_id='p' AND role=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (role,))).fetchone()
            return row[0]

        result = {}

        async def scenario(name, replies, request, *, voice_runtime="", fault=False):
            clock.now += 60
            norm.reset()
            timeline.clear()
            script[:] = list(replies)
            state.update(voice_runtime=voice_runtime, fault=fault)
            try:
                response = await request()
                sse = await read(response)
                await drain()
            finally:
                state["fault"] = False
            trace = {"sse": _collapse([_slim(e) for e in sse]), "timeline": list(timeline),
                     "unused_script": len(script)}
            if name == "send-theater":
                session = ghost_forest.load_session(THEATER_ID)
                trace["theater_session"] = {"hp": session["player"]["hp"], "stats": session["player"]["stats"],
                                            "inventory": session["inventory"]}
            result[name] = norm.value(trace)

        send = lambda content, **kw: (lambda: chat.send_message("p", chat.MsgCreate(content=content, **kw)))

        async def edit_last(content, **kw):
            return await chat.edit_resend_message(await last("user"), chat.MsgEditResend(content=content, **kw))

        async def regen(**kw):
            # 与客户端一样先删旧回复再请求；删除本身不属于回复接线，不录。
            await chat.delete_message(await last("assistant"))
            await drain()
            timeline.clear()
            return await chat.regenerate_message("p", **kw)

        params = dict(temperature=0.3, max_tokens=77, whisper_mode=True, tts_enabled=True, tts_voice="voice-x",
                      context_limit=12)
        await scenario("send-all", [ALL_TAGS], send("帮我安排一下", client_id="dev-1"))
        await scenario("edit-all", [ALL_TAGS], lambda: edit_last("帮我安排一下吧", client_id="dev-1"))
        await scenario("regen-all", [ALL_TAGS], lambda: regen())
        await scenario("send-params", [PLAIN], send("说说话", client_id="dev-2", **params))
        await scenario("edit-params", [PLAIN], lambda: edit_last("再说说话", client_id="dev-2", **params))
        await scenario("regen-params", [PLAIN], lambda: regen(**params))
        await scenario("send-fast", [PLAIN], send("快点说", fast_mode=True))
        await scenario("regen-fast", [PLAIN], lambda: regen(fast_mode=True))
        await scenario("send-voice-call", [PLAIN], send("通话里说", voice_call=True, tts_enabled=True,
                                                         tts_voice="voice-v", voice_prosody={"rate": 1.1}),
                       voice_runtime=VOICE_MARK)
        await scenario("send-theater", [THEATER_TAGS], send("帮我过这关", theater_session_id=THEATER_ID))

        async def rps_send():
            with patch.object(chat, "validate_send", AsyncMock()), \
                    patch.object(chat, "prepare_invitation", AsyncMock(return_value=None)):
                return await chat.send_message("p", chat.MsgCreate(content="来猜拳", rps_round_id="round-1"))

        await scenario("send-rps", [PLAIN], rps_send)

        async def regen_after_group_message():
            # 最近一条主人消息在群聊里：重新生成找不到私聊里的触发消息。
            await chat.delete_message(await last("assistant"))
            async with database.get_db() as db:
                await db.execute("INSERT INTO chatroom_messages(id,room_id,sender,content,created_at) "
                                 "VALUES('grp_user','g','user','群里说一句',?)", (clock.time(),))
                await db.commit()
            await drain()
            timeline.clear()
            return await chat.regenerate_message("p")

        await scenario("regen-group-trigger", [PLAIN], regen_after_group_message)
        # 后处理出错：三个入口都只兜底保存正文，后面的动作一律不执行（B0 的 H1）。
        await scenario("send-fault", [FAULT_REPLY], send("出个错试试"), fault=True)
        await scenario("edit-fault", [FAULT_REPLY], lambda: edit_last("再出个错试试"), fault=True)
        await scenario("regen-fault", [FAULT_REPLY], lambda: regen(), fault=True)
        return result


# ───────────────────────── 父进程：比较 ─────────────────────────

_TRACE: dict = {}


def _run_capture(out: Path) -> dict:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "capture", str(out)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=CAPTURE_TIMEOUT, env=env)
    if proc.returncode != 0:
        raise AssertionError(f"录制失败（退出码 {proc.returncode}）：\n{proc.stderr[-4000:]}")
    return json.loads(out.read_text(encoding="utf-8"))


def trace() -> dict:
    if not _TRACE:
        with tempfile.TemporaryDirectory(prefix="b1-entries-") as tmp:
            _TRACE.update(_run_capture(Path(tmp) / "trace.json"))
    return _TRACE


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True)


def _calls(name, scenario):
    return [c[2] for c in trace()[scenario]["timeline"] if c[0] == "call" and c[1] == name]


# 三个入口只允许在前置处理上不同：这些调用属于入口自己。
ENTRY_CALLS = {
    "send": {"set_last_sender", "record_active", "reset_patrol_timer", "consume_voice_call_runtime_block"},
    "edit": {"set_last_sender", "record_active", "reset_patrol_timer"},
    "regen": set(),
}
# 回复核心里登记过的入口差异：重新生成不下发应用监督指令（待裁决 P4）。
CORE_GAPS = {"regen": {"queue_app_supervision_reply_command", "broadcast_app_supervision_command"}}


def _shape(scenario):
    """去掉入口前置调用后的接线形状：模型调用前只看调用名，模型调用后连广播帧类型一起看。"""
    entry_calls = set().union(*ENTRY_CALLS.values())
    items = trace()[scenario]["timeline"]
    model_at = next(i for i, c in enumerate(items) if c[0] == "call" and c[1] == "stream_ai")
    before = [c[1] for c in items[:model_at] if c[0] == "call" and c[1] not in entry_calls]
    after = [c[1] if c[0] == "call" else "ws:" + c[1]["type"] for c in items[model_at:]]
    return before, after


class PrivateReplyEntriesTest(unittest.TestCase):
    def test_matches_golden(self):
        import difflib
        expected, actual = json.loads(GOLD.read_text(encoding="utf-8")), trace()
        if expected == actual:
            return
        report = Path(tempfile.gettempdir()) / "test_private_reply_entries.actual.json"
        report.write_text(_dump(actual) + "\n", encoding="utf-8")
        changed = sorted(n for n in set(expected) | set(actual) if expected.get(n) != actual.get(n))
        diff = list(difflib.unified_diff(_dump({n: expected.get(n) for n in changed}).splitlines(),
                                         _dump({n: actual.get(n) for n in changed}).splitlines(),
                                         "golden", "actual", lineterm="", n=2))
        self.fail(f"{len(changed)} 个场景与金样不同：{changed}\n完整轨迹：{report}\n" + "\n".join(diff[:150]))

    def test_every_scenario_runs_the_whole_chain(self):
        for name, sc in trace().items():
            if name in FAULT_SCENARIOS:
                continue
            with self.subTest(scenario=name):
                self.assertFalse(_calls("postprocess_error_fallback", name))
                self.assertEqual(sc["unused_script"], 0)
                self.assertTrue(_calls("export", name))

    def test_cli_status_reaches_the_client_for_every_entry(self):
        for name, sc in trace().items():
            with self.subTest(scenario=name):
                self.assertIn({"type": "cli_status", "text": "整理思路"}, sc["sse"])
                self.assertNotIn("整理思路", "".join(e.get("content", "") for e in sc["sse"] if e["type"] == "chunk"))

    def test_every_entry_falls_back_when_postprocessing_fails(self):
        """后处理某一步出错时，三个入口都兜底保存已生成的正文，之后的动作不再执行。"""
        for name in FAULT_SCENARIOS:
            with self.subTest(scenario=name):
                self.assertEqual(len(_calls("postprocess_error_fallback", name)), 1)
                saved = [e[1]["data"] for e in trace()[name]["timeline"]
                         if e[0] == "ws" and e[1]["type"] == "msg_created" and e[1]["data"]["role"] == "assistant"]
                self.assertEqual([m["content"] for m in saved], ["先说一句。"])
                self.assertFalse(_calls("process_rps_commands", name))
                self.assertFalse(_calls("prepare_memory_records", name))

    def test_entries_share_one_reply_chain(self):
        """三个入口走同一条回复链：去掉入口前置调用后，接线形状只差登记过的场景参数。"""
        for kind in ("all", "params", "fast"):
            entries = {"send": f"send-{kind}", "edit": f"edit-{kind}", "regen": f"regen-{kind}"}
            base = _shape(entries["send"])
            for entry, scenario in entries.items():
                if scenario not in trace():
                    continue
                with self.subTest(scenario=scenario):
                    gaps = CORE_GAPS.get(entry, set())
                    self.assertEqual(_shape(scenario), ([c for c in base[0] if c not in gaps],
                                                        [c for c in base[1] if c not in gaps]))
                    present = {c[1] for c in trace()[scenario]["timeline"] if c[0] == "call"}
                    self.assertLessEqual(present & set().union(*ENTRY_CALLS.values()), ENTRY_CALLS[entry])

    def test_request_parameters_reach_the_model_and_tts(self):
        for entry in ("send-params", "edit-params", "regen-params"):
            with self.subTest(entry=entry):
                model = _calls("stream_ai", entry)
                self.assertEqual([(c["temperature"], c["max_tokens"]) for c in model], [(0.3, 77)])
                self.assertEqual([c["voice"] for c in _calls("TTSStreamer", entry)], ["voice-x"])
                self.assertEqual([c["whisper_mode"] for c in _calls("build_context", entry)], [True])
                self.assertEqual([c["whisper_mode"] for c in _calls("memory_search_check", entry)], [True])

    def test_theater_assist_only_rides_on_send(self):
        sc = trace()["send-theater"]
        self.assertEqual([c["theater_block"] for c in _calls("stream_ai", "send-theater")], [True])
        rules = [c["extra_rules"] for c in _calls("build_context", "send-theater")]
        self.assertEqual(len(rules), 1)
        self.assertTrue(rules[0][0].startswith("[剧场·场外求助]"))
        self.assertIn("【当前面临的选项】\nA. 点火（智力 DC8）", rules[0][0])
        updates = [e for e in sc["sse"] if e["type"] == "theater_update"]
        self.assertEqual([u["updates"] for u in updates], [[{"type": "stat", "name": "力量", "value": 2},
                                                           {"type": "stat", "name": "HP", "value": -5},
                                                           {"type": "item", "name": "火把"}]])
        self.assertEqual(sc["theater_session"]["hp"], 75)
        self.assertEqual(sc["theater_session"]["stats"]["str"], 5)
        self.assertEqual(sc["theater_session"]["inventory"][0]["count"], 2)
        for entry in ("edit-all", "regen-all"):
            self.assertFalse([e for e in trace()[entry]["sse"] if e["type"] == "theater_update"], entry)

    def test_mcp_context_follows_the_private_trigger_message(self):
        """K11：三个入口都按本轮私聊消息预读 MCP，回执进到模型输入。

        重新生成用的是被回应那条消息的原文，与当初发送时相同，写入提案按请求去重，不会多出第二份；
        最近一条主人消息在群聊里时找不到私聊触发消息，不预读。
        """
        for entry, text in (("send-all", "帮我安排一下"), ("edit-all", "帮我安排一下吧"),
                            ("regen-all", "帮我安排一下吧"), ("regen-params", "再说说话")):
            with self.subTest(entry=entry):
                self.assertEqual([c["text"] for c in _calls("inject_private_mcp_context", entry)], [text])
                self.assertEqual([c["mcp_context"] for c in _calls("stream_ai", entry)], [True])
        self.assertFalse(_calls("inject_private_mcp_context", "regen-group-trigger"))
        self.assertFalse(_calls("cacl.turn", "regen-group-trigger"))
        self.assertEqual([c["text"] for c in _calls("study_reference", "regen-group-trigger")], [""])

    def test_fast_mode_skips_recall(self):
        for entry in ("send-fast", "regen-fast"):
            with self.subTest(entry=entry):
                self.assertFalse(_calls("instant_digest", entry))
                self.assertEqual([c["timeline"] for c in _calls("working_memory.begin", entry)], [False])
                self.assertEqual([c["skip"] for c in _calls("cacl.turn", entry)], [True])


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "capture":
        _out = Path(sys.argv[2]).resolve()
        if not _out.parent.is_relative_to(Path(tempfile.gettempdir()).resolve()) or any(_out.parent.iterdir()):
            raise SystemExit("只允许在空的临时目录里录制")
        with asyncio.Runner() as _loop, \
                patch("socket.socket.connect", side_effect=AssertionError("禁止联网")), \
                patch("subprocess.Popen", side_effect=AssertionError("禁止启动外部进程")), \
                patch("asyncio.create_subprocess_exec", side_effect=AssertionError("禁止启动外部进程")), \
                patch("asyncio.create_subprocess_shell", side_effect=AssertionError("禁止启动外部进程")):
            _result = _loop.run(capture(_out))
        _out.write_text(_dump(_result) + "\n", encoding="utf-8")
    elif sys.argv[1:] == ["--update-golden"]:
        with tempfile.TemporaryDirectory(prefix="b1-entries-") as _tmp:
            GOLD.write_text(_dump(_run_capture(Path(_tmp) / "trace.json")) + "\n", encoding="utf-8")
        print(f"已重录 {GOLD.name}")
    else:
        unittest.main()
