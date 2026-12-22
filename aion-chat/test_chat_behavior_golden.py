"""B0 行为金样：岚的私聊、Lumi 单聊与原两人群聊在客户端可见边界上的行为。

录制边界（不依赖回复流程的内部结构，也不预设以后怎样合并回复核心）：
- 经 FastAPI 路由发出的 SSE 事件（同类正文片段合并为一段，不冻结分段方式）；
- 经真实 ``manager.broadcast`` 送到一个假 WebSocket 连接的帧；
- 客户端随后拉取的聊天记录（只取本场景新出现的消息，按接口返回顺序）；
- 数据库各表的增减（时间戳只记有无，ID 换成占位符，同步游标换成本场景内的相对值）；
- 模型调用的线路、会话作用域与是否复用热会话；
- 模块边界上的副作用：导出、窗口目录检查、巡逻计时、Lumi 自动总结计时、事后朗读、联网检索、
  带“下次主动聊天”的广播。
不录模型输入：模型输入由 test_resident_context 的金样负责。

金样只放正常行为、场景差异（S）、暂不收口的实现差异（H）和待裁决项（P）的现状。已知缺陷（K）在比较前
从轨迹里去掉相关观察项，并各有一条按正确行为写的 expectedFailure 用例；缺陷修好后该用例会“意外通过”
而失败，提醒移除条目并重录金样。待裁决项照现状录入，并有按编号命名的钉子用例；改动它们须先有裁决。
条目与施工批次（B1/B2/B3）的对应见 reviews/2026-12-22-chat-b0-safety-net.md。

跑测试：scripts/run-tests.ps1 -Name test_chat_behavior_golden
重录金样（只在行为变化已获批准时）：python -B test_chat_behavior_golden.py --update-golden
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
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

GOLD = Path(__file__).with_name("test_chat_behavior_golden.json")
SURFACES = ("private", "lumi", "group")
CAPTURE_TIMEOUT = 110

PLAIN = "纸船漂远了。"
TAGS = "收到。[MEMORY:蓝色风车][许愿:想去海边][转账:5元][MOMENT:今天折了纸船|false][PET:wave][视频电话][COME_HOME:回来吃饭]"
# 停止场景要越过流式安全层留住的末尾 120 字，第一段才会显示出来。
LONG = "纸船漂远了，风很轻。" * 20
GROUP_TAGS = "好。[MEMORY:海边的风][悄悄话:晚上给你讲个秘密][转账:5元][PET:wave][视频电话]"
# 第二组标签：拍一拍、房间笔记与点歌（点歌的搜索与取链接用替身）。
TAGS2 = "好的。[PAT:拍了拍你的头][ROOM_NOTE]今天折了纸船[/ROOM_NOTE][MUSIC:晴天]"
WEATHER = "我看看天气。[WEATHER:北京]"
WEATHER_ANSWER = "北京今天晴。"
SONGS = [{"id": 1001, "name": "晴天", "artist": "合成歌手", "album": "合成专辑"},
         {"id": 1002, "name": "晴天（现场）", "artist": "合成歌手", "album": "合成专辑"}]
WEATHER_RESULT = "【高德天气查询】\n北京：晴，3℃"
SUPERVISION = "好，先休息。[APP_LOCK:xhs|30|先休息一下]"
MEMSEARCH = "我想想。[MEMORY_SEARCH:蓝色风车]"
MEMSEARCH_ANSWER = "想起来了，是蓝色风车。"
FOLLOWUP = "我查一下。[WEB_SEARCH:潮汐时间]"
FOLLOWUP_ANSWER = "潮汐在早上六点。"
ERROR_TEXT = "[错误] 额度不足"
SEARCH_RESULT = ["潮汐时间：早上六点涨潮"]
# B3：只让某位居民新消息的补读登记失败，用户消息与其他发言者照常。
_REPLY_SYNC_FAULT = ("CREATE TRIGGER b3_fault_reply BEFORE INSERT ON sync_events "
                     "WHEN NEW.event_type='chatroom_msg_created' AND json_extract(NEW.payload, '$.sender')='%s' "
                     "BEGIN SELECT RAISE(ABORT, 'b3 注入'); END")
# 带工具二次回复的场景：最后一次模型调用必须是二次回复。
TOOL_FOLLOWUPS = {f"{verb}-{kind}" for verb in ("send", "edit", "regen") for kind in ("followup", "memsearch", "weather")}
TOOL_FOLLOWUPS |= {"send-followup-lumi"}

WORLD = dict(ai_name="甲", user_name="读者", ai_persona="折纸", user_persona="看海",
             system_prompt="短句", system_prompt_enabled=True)
ROOM_SETTINGS = dict(connor_name="乙", connor_persona="画画", aion_model="red",
                     connor_model="blue", reply_order="aion",
                     # 开着房间的“回复后朗读”，录下每条回复是否安排了事后朗读（朗读本身被替身截住）。
                     tts_enabled=True, tts_aion_voice="voice-a", tts_connor_voice="voice-c")
ROUTES = {"red": {"provider": "deepseek", "model": "legacy-r"},
          "blue": {"provider": "minimax", "model": "legacy-b"}}


# ───────────────────────── 规范化 ─────────────────────────

_ID_RE = re.compile(r"(?<![A-Za-z0-9])([a-z][a-z0-9]*)_(\d{12,20})((?:_[A-Za-z0-9]+)*)")
_UUID_RE = re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32})(?![0-9a-f])")
_RANDOM_SEGMENT = re.compile(r"r?[0-9a-f]{6,}")
_DROP_KEYS = {"created_at", "updated_at", "timestamp", "ts", "time", "elapsed", "elapsed_ms",
              "duration", "duration_ms", "latency_ms", "started_at", "finished_at", "expires_at",
              "generation_id"}
_CHUNK_TYPES = {"chunk", "aion_chunk", "connor_chunk", "resident_chunk"}
# 内部缓存计数，不是客户端或数据层可见的行为。
_SKIP_TABLES = {"memory_index_generations"}


class Normalizer:
    """ID 按首次出现编号，时间戳只记有无，同步游标换成相对值。"""

    def __init__(self):
        self.ids: dict[str, str] = {}
        self.counts: collections.Counter = collections.Counter()
        self.seq_base: dict[str, int] = {}

    def _token(self, match):
        full = match.group(0)
        if full not in self.ids:
            prefix = match.group(1)
            self.counts[prefix] += 1
            # 新居民消息的 _r<12 位十六进制> 与记忆 ID 的随机尾巴都不可重复，只留下“有随机尾巴”这一事实。
            segments = [seg for seg in (match.group(3) or "").split("_") if seg]
            suffix = "".join("_" + ("r" if seg.startswith("r") and len(seg) == 13 else "x")
                             if _RANDOM_SEGMENT.fullmatch(seg) else "_" + seg for seg in segments)
            self.ids[full] = f"{prefix}#{self.counts[prefix]}{suffix}"
        return self.ids[full]

    def _uuid(self, match):
        full = match.group(0)
        if full not in self.ids:
            self.counts["uuid"] += 1
            self.ids[full] = f"uuid#{self.counts['uuid']}"
        return self.ids[full]

    def reset(self):
        """每个场景单独编号：前面场景多一条消息，不会让后面所有占位符都变。"""
        self.ids.clear()
        self.counts.clear()

    def text(self, value: str) -> str:
        # 先换掉随机十六进制串，否则以一串数字开头的 UUID 会被误认成“前缀_毫秒时间戳”。
        return _ID_RE.sub(self._token, _UUID_RE.sub(self._uuid, value))

    def value(self, value, table=""):
        """table 只在数据库行里传：同名 seq 列按各自表的基线换算。"""
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                if k in _DROP_KEYS or k.endswith("_at"):
                    continue
                if k.endswith("_ts"):
                    out[k] = None if v in (None, "", 0) else "<ts>"
                elif k == "sync_seq" and isinstance(v, int):
                    out[k] = v - self.seq_base.get("sync_events", 0)
                elif k == "seq" and isinstance(v, int):
                    out[k] = v - self.seq_base.get(table or "chatroom_messages", 0)
                else:
                    out[k] = self.value(v, table)
            return out
        if isinstance(value, list):
            return [self.value(v, table) for v in value]
        if isinstance(value, (bytes, bytearray, memoryview)):
            return "<blob>"
        if isinstance(value, str):
            stripped = value.strip()
            if stripped[:1] in "[{" and len(stripped) > 1:
                try:
                    # 列里存的 JSON（如补读载荷里的整条消息）不是这张表的列：嵌套的 seq 按消息表换算，
                    # 与实时帧里同一条消息的 seq 同一基线。
                    return {"json": self.value(json.loads(stripped))}
                except ValueError:
                    pass
            return self.text(value)
        if isinstance(value, float) and value > 1_600_000_000:
            return "<ts>"
        return value


def _collapse_chunks(events: list[dict]) -> list[dict]:
    out: list[dict] = []
    for event in events:
        if (out and event.get("type") in _CHUNK_TYPES and out[-1].get("type") == event.get("type")
                and {k: v for k, v in out[-1].items() if k != "content"}
                == {k: v for k, v in event.items() if k != "content"}):
            out[-1] = {**out[-1], "content": (out[-1].get("content") or "") + (event.get("content") or "")}
        else:
            out.append(dict(event))
    return out


def _slim(event: dict) -> dict:
    """调试日志只记是否出现与关键字段；其余诊断内容属于系统日志，不进行为金样。"""
    if event.get("type") == "debug":
        data = event.get("data") if isinstance(event.get("data"), dict) else event
        tools = data.get("tool_executions") or data.get("tools") or []
        return {"type": "debug", "msg_id": data.get("msg_id") or data.get("message_id"),
                "has_error": bool(data.get("has_error")),
                "tools": sorted(f"{t.get('tool_name')}:{t.get('status')}" for t in tools if isinstance(t, dict))}
    if event.get("type") == "reply_timing":
        return {"type": "reply_timing", "phase": event.get("phase"), "message_id": event.get("message_id")}
    return event


# ───────────────────────── 子进程：录制 ─────────────────────────

class _FakeSocket:
    """登记在连接管理器里的假客户端：记下每一帧真实下发的内容。"""

    def __init__(self):
        self.frames: list[dict] = []
        self.headers = {"origin": "http://test"}

    async def send_text(self, text):
        self.frames.append(json.loads(text))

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


class Harness:
    def __init__(self, surface, client, db_mod, config_mod, sock, norm, calls, effects, clock, server_client=None):
        self.surface, self.client, self.database, self.config = surface, client, db_mod, config_mod
        self.sock, self.norm, self.calls, self.effects, self.clock = sock, norm, calls, effects, clock
        # 与生产服务器一样把未处理的异常变成 500 响应；只给预期请求本身会失败的故障场景用。
        self.server_client = server_client
        self.script: list = []
        self.first_chunk = asyncio.Event()
        self.result: dict = {}
        self.baseline_tasks: set = set()
        self.counter = 0

    # ── 数据库快照 ──
    async def _tables(self, db):
        rows = await (await db.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")).fetchall()
        return [name for name, sql in rows
                if "VIRTUAL TABLE" not in (sql or "").upper() and "_fts" not in name and name not in _SKIP_TABLES]

    async def snapshot(self) -> dict:
        async with self.database.get_db() as db:
            out = {}
            for table in await self._tables(db):
                cur = await db.execute(f'SELECT * FROM "{table}"')
                cols = [c[0] for c in cur.description]
                out[table] = [dict(zip(cols, row)) for row in await cur.fetchall()]
            return out

    async def seq_bases(self) -> dict:
        async with self.database.get_db() as db:
            bases = {}
            for table in await self._tables(db):
                cols = [r[1] for r in await (await db.execute(f'PRAGMA table_info("{table}")')).fetchall()]
                if "seq" in cols:
                    value = (await (await db.execute(f'SELECT MAX(seq) FROM "{table}"')).fetchone())[0]
                    bases[table] = int(value or 0)
            return bases

    def _row_key(self, table, row):
        clean = {k: v for k, v in row.items()
                 if not (k.endswith("_at") or k in _DROP_KEYS or "embedding" in k or "vector" in k)}
        return json.dumps(self.norm.value(clean, table), ensure_ascii=False, sort_keys=True)

    def _diff(self, before, after):
        delta = {}
        for table in sorted(set(before) | set(after)):
            old = collections.Counter(self._row_key(table, r) for r in before.get(table, []))
            new = collections.Counter(self._row_key(table, r) for r in after.get(table, []))
            added, removed = new - old, old - new
            if added or removed:
                delta[table] = {"+": [json.loads(x) for x in sorted(added.elements())],
                                "-": [json.loads(x) for x in sorted(removed.elements())]}
        return delta

    # ── 后台任务收尾 ──
    async def drain(self, timeout=20.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        current = asyncio.current_task()
        while True:
            pending = [t for t in asyncio.all_tasks()
                       if t is not current and not t.done() and t not in self.baseline_tasks]
            if not pending:
                return []
            if loop.time() > deadline:
                names = sorted(getattr(t.get_coro(), "__qualname__", repr(t)) for t in pending)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                return names
            await asyncio.wait(pending, timeout=0.2)

    # ── 请求 ──
    def gen_id(self):
        self.counter += 1
        return f"gen-{self.surface}-{self.counter}"

    @staticmethod
    def _parse_sse(text):
        events = []
        for line in text.splitlines():
            if line.startswith("data: "):
                try:
                    events.append(json.loads(line[6:]))
                except ValueError:
                    events.append({"type": "<unparsed>"})
        return events

    async def call(self, method, url, body=None, *, stream=True, server_errors=False):
        headers = {"X-Generation-Id": self.gen_id()} if stream else {}
        client = self.server_client if server_errors else self.client
        response = await client.request(method, url, json=body, headers=headers, params=None)
        entry = {"call": f"{method} {url.split('?')[0]}", "status": response.status_code}
        if stream:
            entry["sse"] = self._parse_sse(response.text)
        else:
            try:
                entry["json"] = response.json()
            except ValueError:
                entry["json"] = None
        return entry

    async def call_with_stop(self, method, url, body, abort_url, *, legacy=False):
        """请求生成后等第一段正文写出，再按客户端的方式发停止。"""
        gen = self.gen_id()
        self.first_chunk.clear()
        task = asyncio.create_task(self.client.request(method, url, json=body, headers={"X-Generation-Id": gen}))
        await asyncio.wait_for(self.first_chunk.wait(), 10)
        stop_url = abort_url if legacy else f"{abort_url}?generation_id={gen}"
        stop = await self.client.post(stop_url)
        response = await asyncio.wait_for(task, 20)
        return [{"call": f"{method} {url.split('?')[0]}", "status": response.status_code,
                 "sse": self._parse_sse(response.text)},
                {"call": f"POST {abort_url}" + ("" if legacy else "?generation_id"),
                 "status": stop.status_code, "json": stop.json()}]

    # ── 聊天记录 ──
    async def history(self, kind, target):
        url = (f"/api/conversations/{target}/messages?limit=100" if kind == "conv"
               else f"/api/chatroom/rooms/{target}/messages?limit=100")
        response = await self.client.get(url)
        return response.json()

    async def raw_messages(self):
        snap = {}
        for kind, target in (("conv", "p"), ("room", "d"), ("room", "g")):
            snap[(kind, target)] = await self.history(kind, target)
        return snap

    # ── 场景 ──
    async def scenario(self, name, script, steps, *, faults=(), settings=None):
        self.clock.jump(60)
        self.norm.reset()
        self.script[:] = list(script)
        self.calls.clear()
        self.effects.clear()
        self.sock.frames.clear()
        self.norm.seq_base = await self.seq_bases()
        before_db = await self.snapshot()
        before_msgs = await self.raw_messages()
        async with self.database.get_db() as db:
            for sql in faults:
                await db.execute(sql)
            await db.commit()
        requests = []
        with ExitStack() as stack:
            if settings:
                stack.enter_context(patch.dict(self.config.SETTINGS, settings))
            try:
                for step in steps:
                    got = await step()
                    requests.extend(got if isinstance(got, list) else [got])
                lingering = await self.drain()
            finally:
                async with self.database.get_db() as db:
                    for sql in faults:
                        trigger = re.search(r"CREATE TRIGGER (\w+)", sql)
                        if trigger:
                            await db.execute(f"DROP TRIGGER IF EXISTS {trigger.group(1)}")
                    await db.commit()
        after_msgs = await self.raw_messages()
        after_db = await self.snapshot()
        history = {}
        for key, rows in after_msgs.items():
            old_ids = {m["id"] for m in before_msgs[key]}
            new_ids = {m["id"] for m in rows}
            added = [m for m in rows if m["id"] not in old_ids]
            removed = sorted(old_ids - new_ids)
            if added or removed:
                history[f"{key[0]}:{key[1]}"] = {"added": added, "removed": removed}
        trace = {
            "requests": [{**r, "sse": _collapse_chunks([_slim(e) for e in r["sse"]])} if "sse" in r else r
                         for r in requests],
            "ws": [_slim(f) for f in self.sock.frames],
            "history": history,
            "db": None,
            "model_calls": list(self.calls),
            "effects": sorted(self.effects, key=lambda e: json.dumps(e, ensure_ascii=False)),
            "unused_script": len(self.script),
            "lingering_tasks": lingering,
        }
        normalized = self.norm.value({k: v for k, v in trace.items() if k != "db"})
        normalized["db"] = self._diff(before_db, after_db)
        self.result[name] = normalized
        self._raw_last = {"requests": requests, "history": history}
        return normalized

    # ── 便捷取值 ──
    async def last(self, kind, target, role=None, sender=None):
        rows = await self.history(kind, target)
        for row in reversed(rows):
            if role and row.get("role") != role:
                continue
            if sender and row.get("sender") != sender:
                continue
            return row["id"]
        raise AssertionError(f"找不到消息：{kind}:{target} role={role} sender={sender}")


async def _private_scenarios(h):
    send = lambda content: (lambda: h.call("POST", "/api/conversations/p/send", {"content": content}))
    edit = lambda mid, content: (lambda: h.call("POST", f"/api/messages/{mid}/edit-resend", {"content": content}))
    delete = lambda mid: (lambda: h.call("DELETE", f"/api/messages/{mid}", stream=False))
    regen = lambda: h.call("POST", "/api/conversations/p/regenerate?context_limit=30")

    await h.scenario("send-plain", [PLAIN], [send("来信")])
    await h.scenario("send-tags", [TAGS], [send("帮我记一下")])
    user_id = await h.last("conv", "p", role="user")
    await h.scenario("edit-tags", [TAGS], [edit(user_id, "帮我记一下吧")])
    ai_id = await h.last("conv", "p", role="assistant")
    await h.scenario("regen-tags", [TAGS], [delete(ai_id), regen])
    await h.scenario("send-tags2", [TAGS2], [send("拍拍我")])
    user_id = await h.last("conv", "p", role="user")
    await h.scenario("edit-tags2", [TAGS2], [edit(user_id, "再拍拍我")])
    ai_id = await h.last("conv", "p", role="assistant")
    await h.scenario("regen-tags2", [TAGS2], [delete(ai_id), regen])
    await h.scenario("send-memsearch", [MEMSEARCH, MEMSEARCH_ANSWER], [send("还记得风车吗")])
    user_id = await h.last("conv", "p", role="user")
    await h.scenario("edit-memsearch", [MEMSEARCH, MEMSEARCH_ANSWER], [edit(user_id, "还记得那个风车吗")])
    ai_id = await h.last("conv", "p", role="assistant")
    await h.scenario("regen-memsearch", [MEMSEARCH, MEMSEARCH_ANSWER], [delete(ai_id), regen])
    await h.scenario("send-weather", [WEATHER, WEATHER_ANSWER], [send("北京天气怎样")])
    user_id = await h.last("conv", "p", role="user")
    await h.scenario("edit-weather", [WEATHER, WEATHER_ANSWER], [edit(user_id, "北京明天天气怎样")])
    ai_id = await h.last("conv", "p", role="assistant")
    await h.scenario("regen-weather", [WEATHER, WEATHER_ANSWER], [delete(ai_id), regen])
    await h.scenario("send-followup", [FOLLOWUP, FOLLOWUP_ANSWER], [send("潮汐几点")])
    user_id = await h.last("conv", "p", role="user")
    await h.scenario("edit-followup", [FOLLOWUP, FOLLOWUP_ANSWER], [edit(user_id, "明天潮汐几点")])
    ai_id = await h.last("conv", "p", role="assistant")
    await h.scenario("regen-followup", [FOLLOWUP, FOLLOWUP_ANSWER], [delete(ai_id), regen])
    await h.scenario("send-error", [{"raise": "线路断开"}], [send("还在吗")])
    await h.scenario("send-error-text", [ERROR_TEXT], [send("再试一次")])
    await h.scenario("send-empty", [""], [send("说点什么")])
    await h.scenario("send-stop", [{"gate": LONG}], [
        lambda: h.call_with_stop("POST", "/api/conversations/p/send", {"content": "讲个长故事"},
                                 "/api/conversations/p/abort")])
    await h.scenario("send-stop-legacy", [{"gate": LONG}], [
        lambda: h.call_with_stop("POST", "/api/conversations/p/send", {"content": "再讲一个"},
                                 "/api/conversations/p/abort", legacy=True)])
    user_id = await h.last("conv", "p", role="user")
    await h.scenario("edit-stop", [{"gate": LONG}], [
        lambda: h.call_with_stop("POST", f"/api/messages/{user_id}/edit-resend", {"content": "换个故事"},
                                 "/api/conversations/p/abort")])
    ai_id = await h.last("conv", "p", role="assistant")
    await h.scenario("regen-stop", [{"gate": LONG}], [
        delete(ai_id),
        lambda: h.call_with_stop("POST", "/api/conversations/p/regenerate?context_limit=30", None,
                                 "/api/conversations/p/abort")])
    await h.scenario("fault-postprocess", [TAGS], [send("记一下纸船")], faults=[
        "CREATE TRIGGER b0_fault_moment BEFORE INSERT ON moments BEGIN SELECT RAISE(ABORT, 'b0 注入'); END"])
    await h.scenario("fault-commit", [PLAIN], [send("这条会提交失败")], faults=[
        "CREATE TRIGGER b0_fault_commit BEFORE INSERT ON messages WHEN NEW.role='assistant' "
        "BEGIN SELECT RAISE(ABORT, 'b0 注入'); END"])
    await h.scenario("pet-unavailable", ["好呀。[PET:wave]"], [send("摸摸桌宠")], settings={"pet_enabled": False})

    # B1：锁应用指令（系统日志认得的应用监督写法），看三个入口各自是否下发、日志怎么记（K7、P4）。
    from app_supervision_ai import state_cache
    state_cache.replace_snapshot({"groups": [{"groupId": "xhs", "name": "小红书"}]})
    try:
        await h.scenario("send-supervision", [SUPERVISION], [send("帮我管住小红书")])
        user_id = await h.last("conv", "p", role="user")
        await h.scenario("edit-supervision", [SUPERVISION], [edit(user_id, "帮我管住小红书吧")])
        ai_id = await h.last("conv", "p", role="assistant")
        await h.scenario("regen-supervision", [SUPERVISION], [delete(ai_id), regen])
    finally:
        state_cache.clear()
    # B1：只有动作、没有正文的回复不是空回复（P1 裁决的边界）。
    await h.scenario("send-action-only", ["[PET:wave]"], [send("挥挥手")])


async def _room_scenarios(h, room):
    body = lambda content: {"content": content, "model": "red", "connor_model": "blue"}
    send = lambda content: (lambda: h.call("POST", f"/api/chatroom/rooms/{room}/send", body(content)))
    # 用户消息写入失败时请求本身失败（与私聊相同），按生产服务器的方式记 500。
    send_failing = lambda content: (lambda: h.call("POST", f"/api/chatroom/rooms/{room}/send", body(content),
                                                   server_errors=True))
    edit = lambda mid, content: (lambda: h.call("POST", f"/api/chatroom/messages/{mid}/edit-resend", body(content)))
    regen = lambda mid: (lambda: h.call("POST", f"/api/chatroom/messages/{mid}/regenerate",
                                        {"model": "red", "connor_model": "blue"}))
    abort = f"/api/chatroom/rooms/{room}/abort"
    if room == "d":
        await h.scenario("send-plain", [PLAIN], [send("星星")])
        await h.scenario("send-tags", [TAGS], [send("帮我记一下")])
        user_id = await h.last("room", room, sender="user")
        await h.scenario("edit-tags", [TAGS], [edit(user_id, "帮我记一下吧")])
        ai_id = await h.last("room", room, sender="connor")
        await h.scenario("regen-tags", [TAGS], [regen(ai_id)])
        await h.scenario("send-tags2", [TAGS2], [send("拍拍我")])
        await h.scenario("send-memsearch", [MEMSEARCH, MEMSEARCH_ANSWER], [send("还记得风车吗")])
        await h.scenario("send-weather", [WEATHER, WEATHER_ANSWER], [send("北京天气怎样")])
        await h.scenario("send-followup", [FOLLOWUP, FOLLOWUP_ANSWER], [send("潮汐几点")])
        ai_id = await h.last("room", room, sender="connor")
        await h.scenario("regen-followup", [FOLLOWUP, FOLLOWUP_ANSWER], [regen(ai_id)])
        await h.scenario("send-error", [{"raise": "线路断开"}], [send("还在吗")])
        await h.scenario("send-empty", [""], [send("说点什么")])
        await h.scenario("send-stop", [{"gate": LONG}], [
            lambda: h.call_with_stop("POST", f"/api/chatroom/rooms/{room}/send", body("讲个长故事"), abort)])
        await h.scenario("send-duplicate", [PLAIN], [send("同一句话"), send("同一句话")])
        await h.scenario("send-whisper", ["嗯。[悄悄话:只告诉你]"], [send("小声说")])
        await h.scenario("fault-postprocess", [TAGS], [send("记一下纸船")], faults=[
            "CREATE TRIGGER b0_fault_moment BEFORE INSERT ON moments BEGIN SELECT RAISE(ABORT, 'b0 注入'); END"])
        await h.scenario("fault-sync", [PLAIN], [send_failing("这条同步登记失败")], faults=[
            "CREATE TRIGGER b0_fault_sync BEFORE INSERT ON sync_events WHEN NEW.event_type='chatroom_msg_created' "
            "BEGIN SELECT RAISE(ABORT, 'b0 注入'); END"])
        await h.scenario("pet-unavailable", ["好呀。[PET:wave]"], [send("摸摸桌宠")], settings={"pet_enabled": False})
        # B3：只有回复的补读登记失败——回复与失败提示都写不进去，客户端仍收到失败事件。
        await h.scenario("fault-sync-reply", [PLAIN], [send("这条回复登记失败")], faults=[_REPLY_SYNC_FAULT % "connor"])
    else:
        await h.scenario("send-pair", [PLAIN, "风也停了。"], [send("大家好")])
        await h.scenario("send-tags-aion", [GROUP_TAGS], [send("@甲 帮我记一下")])
        user_id = await h.last("room", room, sender="user")
        await h.scenario("edit-pair", [PLAIN, "风也停了。"], [edit(user_id, "大家帮我记一下吧")])
        ai_id = await h.last("room", room, sender="connor")
        await h.scenario("send-tags2-aion", [TAGS2], [send("@甲 拍拍我")])
        await h.scenario("send-followup-lumi", [FOLLOWUP, FOLLOWUP_ANSWER], [send("@乙 潮汐几点")])
        ai_id = await h.last("room", room, sender="connor")
        await h.scenario("regen-lumi", [PLAIN], [regen(ai_id)])
        await h.scenario("send-stop", [{"gate": LONG}], [
            lambda: h.call_with_stop("POST", f"/api/chatroom/rooms/{room}/send", body("@甲 讲个长故事"), abort)])
        await h.scenario("fault-sync", [PLAIN, "风也停了。"], [send_failing("这条同步登记失败")], faults=[
            "CREATE TRIGGER b0_fault_sync BEFORE INSERT ON sync_events WHEN NEW.event_type='chatroom_msg_created' "
            "BEGIN SELECT RAISE(ABORT, 'b0 注入'); END"])
        await h.scenario("pet-unavailable", ["好呀。[PET:wave]"], [send("@甲 摸摸桌宠")], settings={"pet_enabled": False})

        async def doudizhu_probe():
            # 斗地主结算后按原写法让两人接话；用带签名核对的替身接住，只看调用有没有真正发出。
            import inspect
            from routes import chatroom as cr_module, doudizhu
            signature = inspect.signature(cr_module._generate_group_replies)
            outcome = {"group_replies_started": 0}

            async def spy(*args, **kwargs):
                signature.bind(*args, **kwargs)  # 参数对不上时与真实函数一样抛 TypeError
                outcome["group_replies_started"] += 1

            with patch.object(cr_module, "_generate_group_replies", spy):
                await doudizhu._trigger_group_replies(room)
            return {"call": "doudizhu._trigger_group_replies", "status": 200, "json": outcome}

        await h.scenario("doudizhu-followup", [], [doudizhu_probe])
        # B3：先回复的甲登记失败，失败提示也写不进去；乙照常回复（另一位不受连累）。
        await h.scenario("fault-sync-reply", [PLAIN, "风也停了。"], [send("这条回复登记失败")],
                         faults=[_REPLY_SYNC_FAULT % "aion"])


async def capture(surface: str, target: Path) -> dict:
    root = target.parent.resolve()
    os.environ.update(AIONSHOME_DATA_DIR=str(root / "data"), AIONSHOME_LIFE_DIARY_ROOT=str(root / "notes"),
                      CODEX_HOME=str(root / "cli"), HOME=str(root), USERPROFILE=str(root))
    import config
    import database
    assert all(Path(p).resolve().is_relative_to(root)
               for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH)), "数据目录没有隔离到临时目录"
    import httpx
    from fastapi import FastAPI
    import active_window_state
    import ai_providers as ai
    import app_supervision_ai
    import location
    import music
    import camera
    import chatroom
    import context_builder
    import memory
    import proactive_companionship
    import autonomy_state
    import sentinel_dispatch
    import tts
    import web_search
    import window_toc
    import ws
    from routes import chat, chatroom as cr, files
    from context_blocks import ContextSegment, CTX_RULES, CTX_MEMORY

    class Clock:
        def __init__(self, start):
            self.now = start

        def time(self):
            # 每次取时间推进 1 毫秒：消息 ID 不会因冻结时钟撞号，结果仍可重复。
            self.now += 0.001
            return self.now

        def jump(self, seconds):
            self.now += seconds

    clock = Clock(1_700_000_000.0)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock.now, tz)

        @classmethod
        def fromtimestamp(cls, value, tz=None):
            dt = super().fromtimestamp(value, tz or timezone.utc)
            return dt if tz else dt.replace(tzinfo=None)

    random.seed(723)
    calls: list = []
    effects: list = []
    norm = Normalizer()
    sock = _FakeSocket()
    holder: dict = {}

    async def provider(messages, model, meta=None, *args, **kwargs):
        meta = meta if meta is not None else {}
        h = holder["h"]
        # 真实线路外层的系统日志包装会给每次调用记一个日志号，二次回复靠它认出自己的上一轮。
        holder["log"] = holder.get("log", 0) + 1
        meta["system_log_id"] = f"syslog_{1_700_000_000_000 + holder['log']}"
        calls.append({"model": model, "scope": ai._codex_session_scope_key(meta),
                      "persistent": bool(ai._should_use_persistent_cli_session(meta)),
                      "session_keys": sorted(k for k in ("_conv_id", "_room_log", "_room_id", "_parent_log_id",
                                                          "_ephemeral_session") if meta.get(k))})
        if not h.script:
            raise AssertionError("脚本之外的模型调用")
        step = h.script.pop(0)
        if isinstance(step, dict) and "raise" in step:
            raise RuntimeError(step["raise"])
        if isinstance(step, dict) and "gate" in step:
            yield step["gate"]
            for _ in range(50):
                await asyncio.sleep(0)
            h.first_chunk.set()
            cancel_event = kwargs.get("cancel_event")
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return
                await asyncio.sleep(0.01)
        text = str(step)
        if text:
            half = max(1, len(text) // 2)
            yield text[:half]
            yield text[half:]

    def effect(name, *values):
        effects.append([name, *values])

    async def export_spy(conv_id, *a, **k):
        effect("export", conv_id)

    def toc_spy(scope_type, scope_id, *a, **k):
        effect("toc.check", scope_type, scope_id)

    def tts_spy(msg_id, text, voice, ws_manager=None):
        effect("tts.later", msg_id)

    async def proactive_spy(event, *, next_chat=None):
        if next_chat is not None:
            effect("broadcast.next_chat", event.get("type"), next_chat)
        return event, False

    async def autonomy_spy(event):
        return event, False

    async def web_spy(searches, extracts):
        effect("web.run", list(searches), list(extracts))
        return list(SEARCH_RESULT)

    app = FastAPI()
    app.include_router(chat.router)
    app.include_router(cr.router)

    with ExitStack() as stack:
        fix = lambda obj, name, value: stack.enter_context(patch.object(obj, name, value))
        fix(sys.modules["time"], "time", clock.time)
        fix(sys.modules["time"], "time_ns", lambda: int(clock.time() * 1_000_000_000))
        for module in (context_builder, chat):
            fix(module, "datetime", FrozenDatetime)
        stack.enter_context(patch.dict(config.MODELS, ROUTES))
        stack.enter_context(patch.dict(config.SETTINGS, {"pet_enabled": True}))
        _patch_alias(stack, config.load_worldbook, lambda: dict(WORLD))
        _patch_alias(stack, chatroom.load_chatroom_config, lambda: dict(ROOM_SETTINGS))
        _patch_alias(stack, config.load_codex_custom_instructions, lambda: "合成指令")
        _patch_alias(stack, context_builder.build_context_segments, AsyncMock(return_value=[
            ContextSegment(CTX_RULES, "工具：仅纸笔"), ContextSegment(CTX_MEMORY, "资料：潮汐")]))
        _patch_alias(stack, ai.stream_ai, provider)
        _patch_alias(stack, chatroom._read_connor_persona, lambda: "画画")
        _patch_alias(stack, chatroom.append_now_playing_state, AsyncMock())
        _patch_alias(stack, memory.get_embedding, AsyncMock(return_value=[1.0, 0.0]))
        _patch_alias(stack, context_builder.build_memory_blocks,
                     AsyncMock(return_value=dict(runtime_block="正午", memory_block="海风")))
        _patch_alias(stack, memory.recall_memories, AsyncMock(return_value=([], [])))
        _patch_alias(stack, memory.build_surfacing_memories, AsyncMock(return_value=([], set())))
        _patch_alias(stack, chat.build_health_summary, AsyncMock(return_value=""))
        _patch_alias(stack, chat.build_now_playing_block, AsyncMock(return_value=""))
        _patch_alias(stack, config.resolve_model_transport_mode, lambda *a, **k: "buffered")
        _patch_alias(stack, files.export_conversation, export_spy)
        _patch_alias(stack, window_toc.schedule_check, toc_spy)
        _patch_alias(stack, tts.synthesize_message_tts_later, tts_spy)
        _patch_alias(stack, chatroom.connor_1v1_on_message, lambda: effect("lumi.digest_armed"))
        _patch_alias(stack, sentinel_dispatch.observe_message_event, lambda event: None)
        _patch_alias(stack, proactive_companionship.process_visible_message_event, proactive_spy)
        _patch_alias(stack, autonomy_state.process_persona_message_event, autonomy_spy)
        _patch_alias(stack, ws._offer_wechat_mode_event, lambda payload: False)
        _patch_alias(stack, web_search.run_web_commands, web_spy)
        _patch_alias(stack, music.search_songs, lambda keyword, limit=5: [dict(s) for s in SONGS][:limit])
        _patch_alias(stack, music.get_audio_url, lambda song_id: f"/static/b0-audio/{song_id}.mp3")
        _patch_alias(stack, location.query_amap_weather_for_cities, AsyncMock(return_value=WEATHER_RESULT))
        fix(camera.cam, "reset_patrol_timer", lambda *a, **k: effect("patrol.reset"))
        real_private_active = active_window_state.record_aion_private_active
        real_room_active = active_window_state.record_chatroom_active

        async def private_active_spy(*a, **k):
            effect("active.private")
            return await real_private_active(*a, **k)

        async def room_active_spy(room_id, room_type, *a, **k):
            effect("active.room", room_id, room_type)
            return await real_room_active(room_id, room_type, *a, **k)

        _patch_alias(stack, real_private_active, private_active_spy)
        _patch_alias(stack, real_room_active, room_active_spy)
        # 应用监督默认关闭；这里只为让监督指令真的排队，其余能力开关照旧。
        real_enabled = app_supervision_ai.is_capability_enabled
        fix(app_supervision_ai, "is_capability_enabled", lambda key: key == "app_supervision" or real_enabled(key))
        fix(ws.manager, "active", [sock])
        fix(ws.manager, "pet_clients", {sock: True})

        await database.init_db()
        # 与启动流程一致的表结构（只建表，不启动后台工作）。
        import post_sentinel
        await post_sentinel.ensure_schema()
        async with database.get_db() as db:
            await db.execute("INSERT INTO conversations(id,title,model,created_at,updated_at) "
                             "VALUES('p','P','red',1,1)")
            await db.executemany("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES(?,?,?,1,1)",
                                 [("g", "G", "group"), ("d", "D", "connor_1v1")])
            await db.commit()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client, \
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                  base_url="http://test") as server_client:
            h = Harness(surface, client, database, config, sock, norm, calls, effects, clock, server_client)
            holder["h"] = h
            h.baseline_tasks = set(asyncio.all_tasks())
            if surface == "private":
                await _private_scenarios(h)
            elif surface == "lumi":
                await _room_scenarios(h, "d")
            else:
                await _room_scenarios(h, "g")
            return h.result


# ───────────────────────── 分类登记 ─────────────────────────
#
# 已知缺陷（K）：不进金样。mask 把轨迹里与缺陷相关的观察项去掉（drop=True 表示整个场景只为缺陷而录），
# KnownDefectTests 里按正确行为各写一条 expectedFailure。修好后那条用例会“意外通过”而失败：
# 删除这里的条目、去掉对应的 expectedFailure，再按文件头的命令重录金样。
# 待裁决（P）：现状照录进金样，PendingDecisionPins 按编号钉住现状；裁决改变行为时同步改钉子并重录。
# 场景差异（S）：有意的产品规则。实现差异（H）：同一目的的不同写法，用户可见但不必现在裁决，
# 统一回复流程时再收口。两类都照录进金样，DifferencePins 写明其中最容易被“顺手统一”的几条。

ALL = "*"


def _sse(sc):
    return [e for r in sc["requests"] for e in r.get("sse", [])]


def _frames(sc, kind=None):
    return [f for f in sc["ws"] if kind is None or f.get("type") == kind]


def _tools(sc):
    return sorted({t for f in _frames(sc, "debug") for t in f.get("tools", [])})


def _effects(sc, name):
    return [e for e in sc["effects"] if e[0] == name]


def _added(sc, key):
    return sc["history"].get(key, {}).get("added", [])


_ROOM_MESSAGE_FRAMES = ("chatroom_msg_created", "chatroom_msg_updated", "chatroom_msg_deleted")
# 实时投递时为提醒补的展示字段（ws._with_notification_sender / _with_notification_room_type），不进补读。
_LIVE_ONLY_FIELDS = ("sender_name", "room_type")


def _room_rows_unsynced(sc):
    """本场景新增的聊天室消息里，没有对应补读事件的那些。"""
    added = {r["id"] for r in sc["db"].get("chatroom_messages", {}).get("+", [])}
    synced = {r["entity_id"] for r in sc["db"].get("sync_events", {}).get("+", [])
              if r.get("event_type") in ("chatroom_msg_created", "chatroom_msg_updated")}
    return sorted(added - synced)


def _drop_tables(*tables):
    def mask(sc):
        sc["db"] = {k: v for k, v in sc["db"].items() if k not in tables}
        return sc
    return mask


def _drop_frames(*kinds):
    def mask(sc):
        sc["ws"] = [f for f in sc["ws"] if f.get("type") not in kinds]
        return sc
    return mask


def _drop_effects(*names):
    def mask(sc):
        sc["effects"] = [e for e in sc["effects"] if e[0] not in names]
        return sc
    return mask


def _drop_tools(prefix):
    def mask(sc):
        for item in (*sc["ws"], *_sse(sc)):
            if item.get("type") == "debug":
                item["tools"] = [t for t in item.get("tools", []) if not t.startswith(prefix)]
        return sc
    return mask


def _drop_stream_keys(prefix, keys):
    def mask(sc):
        for request in sc["requests"]:
            for event in request.get("sse", []):
                if str(event.get("type", "")).startswith(prefix):
                    for key in keys:
                        event.pop(key, None)
        return sc
    return mask


_SOURCE_TIME = {"source_start_ts", "source_end_ts"}


def _without_source_time(value):
    if isinstance(value, dict):
        return {k: _without_source_time(v) for k, v in value.items() if k not in _SOURCE_TIME}
    if isinstance(value, list):
        return [_without_source_time(v) for v in value]
    return value


def _mask_room_memory_source_time(sc):
    """只去掉记忆本身（两张记忆表、记忆补读事件、memory_added 帧）的来源时间，别处照比。"""
    for table in ("chatroom_memories", "memories"):
        if table in sc["db"]:
            sc["db"][table] = _without_source_time(sc["db"][table])
    for row in sc["db"].get("sync_events", {}).get("+", []):
        if row.get("entity_type") == "memory":
            row["payload"] = _without_source_time(row.get("payload"))
    sc["ws"] = [_without_source_time(f) if f.get("type") == "memory_added" else f for f in sc["ws"]]
    return sc


def _chain(*masks):
    def mask(sc):
        for m in masks:
            sc = m(sc)
        return sc
    return mask


# K1～K3（房间消息与补读事件不同事务、停止半截不登记、重复确认推进游标）已在 B3 修复，
# 对应场景照录进金样，行为由 RoomSyncTests 与 InvariantTests 钉住。
KNOWN_DEFECTS = {
    "K4": dict(batch="B2", mask=_drop_stream_keys("connor_", ("sender", "message_id", "roster_version")),
               scenarios={"lumi": ALL},
               title="Lumi 单聊的 connor_start/_chunk/_done 不带发言者 sender（群聊带；流事件应带稳定的发言者与消息 ID）"),
    "K9": dict(batch="独立小修", mask=_drop_frames("pet_command"),
               scenarios={"lumi": ["pet-unavailable"], "group": ["pet-unavailable"]},
               title="房间里桌宠未开启时仍广播 pet_command（私聊会先检查桌宠是否可用）"),
    "K10": dict(batch="独立小修", mask=_mask_room_memory_source_time, scenarios={"lumi": ALL, "group": ALL},
                title="原两人在房间里记下的记忆不带来源起止时间（私聊带，新居民已带），召回挂原文时永远挂不上"),
    "K16": dict(batch="独立小修", mask=_drop_tools("app_supervision"),
                scenarios={"private": ["send-tags", "edit-tags", "regen-tags"]},
                title="系统日志只认 APP_LOCK/UNSUPERVISE/REMIND_APP；现行的 COME_HOME、LOOK_AT_ME、DEVICE_*、"
                      "APP_UNLOCK、APP_TEMP_UNLOCK 照常下发却不进日志（text_command_logging 共用，房间同样）"),
}

PENDING = {
    # P1（空回复）已在 B1 按“明确提示失败、允许重新生成”裁决：私聊与房间都按失败处理，钉子见 PendingDecisionPins。
    "P2": dict(scenarios={"private": ["send-tags", "edit-tags", "regen-tags"],
                          "lumi": ["send-tags", "edit-tags", "regen-tags"], "group": ["send-tags-aion"]},
               title="“记住了”的反馈：私聊只有记忆条，记忆随回复一起写入；房间先写记忆、先发系统消息“💾 …记住了”，再落回复"),
    "P3": dict(scenarios={"group": ["doudizhu-followup"]},
               title="斗地主结算后让两人接话：调用参数错位、异常被吞，接话从未发生；修好会恢复一项产生模型调用的行为"),
    # 原登记为 K6（按缺陷翻成“与发送一样下发”）。应用监督是直接作用在手机上的设备控制（锁应用、锁设备、回家提醒），
    # 没有确认环节；旧回复的指令已经下发，重新生成照发就是重复执行。安全的重试语义没定之前保持不下发（B1 决定）。
    "P4": dict(scenarios={"private": ["regen-tags", "regen-supervision"]},
               title="岚私聊重新生成时，回复里的应用监督指令不下发、日志记为跳过（发送与编辑重发会下发）；是否以及怎样安全重试待定"),
}

SCENARIO_DIFFERENCES = {
    "S1": "编辑重发没有快速模式：快速模式只来自视频与语音通话，通话只走发送（只读源码确认，未录制）",
    "S2": "重新生成不记录活跃窗口（私聊与房间一样）：活跃窗口指主人最近发消息的窗口",
    "S3": "视频电话只在岚私聊发起（来电系统消息与 video_call_ring）",
    "S4": "悄悄话只在群聊生效，投递到岚的私聊；单聊里只剥离",
    "S5": "重新生成：私聊由客户端先删再请求；房间由服务端按消息 ID 删除",
    "S6": "转账：岚记 wallet_update，Lumi 记 connor_wallet_update",
}

IMPLEMENTATION_DIFFERENCES = {
    "H1": "标签动作出错：私聊整条降级、只保存正文，后面的动作都不执行；房间逐项隔离、其余照常",
    "H2": "私聊的工具二次回复与记忆检索之后不安排窗口目录检查；房间每条回复落库都安排",
    "H3": "标签动作写的系统消息（点歌、记忆检索状态等）：私聊排在回复之后；房间排在回复之前（拍一拍两边都在前）",
    "H4": "模型报错：私聊存“[回复连接中断，可重试。]”并发 stream_error；房间存“<名字> 本次回复失败：…”并发 <发言者>_failed",
}


def masked(surface: str, trace: dict) -> dict:
    """套用已知缺陷遮罩后的轨迹，金样只和它比较。"""
    out = json.loads(json.dumps(trace, ensure_ascii=False))
    for entry in KNOWN_DEFECTS.values():
        names = entry["scenarios"].get(surface, [])
        targets = list(out) if names == ALL else [n for n in names if n in out]
        for name in targets:
            if entry.get("drop"):
                out.pop(name, None)
            else:
                out[name] = entry["mask"](out[name])
    return out


# ───────────────────────── 父进程：比较与断言 ─────────────────────────

_TRACES: dict = {}


def trace(surface: str) -> dict:
    if surface not in _TRACES:
        with tempfile.TemporaryDirectory(prefix=f"b0-{surface}-") as tmp:
            _TRACES[surface] = _run_capture(surface, Path(tmp) / "trace.json")
    return _TRACES[surface]


def _golden() -> dict:
    return json.loads(GOLD.read_text(encoding="utf-8"))


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True)


class GoldenTests(unittest.TestCase):
    """客户端可见行为与金样逐项一致（已知缺陷的观察项不比较）。"""

    def _check(self, surface):
        import difflib
        expected, actual = _golden()[surface], masked(surface, trace(surface))
        if expected == actual:
            return
        report = Path(tempfile.gettempdir()) / f"test_chat_behavior_golden.actual.{surface}.json"
        report.write_text(_dump(actual) + "\n", encoding="utf-8")
        changed = sorted(n for n in set(expected) | set(actual) if expected.get(n) != actual.get(n))
        diff = list(difflib.unified_diff(_dump({n: expected.get(n) for n in changed}).splitlines(),
                                         _dump({n: actual.get(n) for n in changed}).splitlines(),
                                         "golden", "actual", lineterm="", n=2))
        self.fail(f"{surface} 有 {len(changed)} 个场景与金样不同：{changed}\n完整轨迹：{report}\n"
                  + "\n".join(diff[:150]))

    def test_private_matches_golden(self):
        self._check("private")

    def test_lumi_matches_golden(self):
        self._check("lumi")

    def test_group_matches_golden(self):
        self._check("group")


class InvariantTests(unittest.TestCase):
    """跨场景都应成立的契约，失败时比金样差异更好读。"""

    def test_followups_never_reuse_the_hot_session(self):
        """主聊天复用热会话；工具二次回复必须带上一轮的日志号、走一次性会话（运行红线 3）。"""
        for surface in SURFACES:
            for name, sc in trace(surface).items():
                calls = sc["model_calls"]
                for call in calls:
                    followup = "_parent_log_id" in call["session_keys"]
                    self.assertEqual(call["persistent"], not followup, (surface, name, call))
                if name in TOOL_FOLLOWUPS:
                    self.assertTrue(calls and "_parent_log_id" in calls[-1]["session_keys"], (surface, name, calls))
                    self.assertFalse(calls[-1]["persistent"], (surface, name))

    def test_stream_start_id_is_the_saved_message_id(self):
        private = trace("private")["send-plain"]
        start = next(e for e in _sse(private) if e["type"] == "start")
        saved = [m for m in _added(private, "conv:p") if m["role"] == "assistant"]
        self.assertEqual([start["id"]], [m["id"] for m in saved])
        for surface, room, name in (("lumi", "d", "send-plain"), ("group", "g", "send-pair")):
            sc = trace(surface)[name]
            starts = [e["id"] for e in _sse(sc) if str(e["type"]).endswith("_start")]
            saved = [m["id"] for m in _added(sc, f"room:{room}") if m["sender"] != "user"]
            self.assertEqual(starts, saved, (surface, name))

    def test_private_message_frames_carry_a_cursor(self):
        for name, sc in masked("private", trace("private")).items():
            for frame in sc["ws"]:
                if frame["type"] in ("msg_created", "msg_updated", "msg_deleted"):
                    self.assertIsInstance(frame.get("sync_seq"), int, (name, frame))

    def test_stop_keeps_the_visible_partial_and_tells_the_client(self):
        for surface, name in (("private", "send-stop"), ("private", "send-stop-legacy"), ("private", "edit-stop"),
                              ("private", "regen-stop"), ("lumi", "send-stop"), ("group", "send-stop")):
            sc = trace(surface)[name]
            self.assertIn("stopped", [e["type"] for e in _sse(sc)], (surface, name))
            stopped = next(r for r in sc["requests"] if "/abort" in r["call"])
            self.assertTrue(stopped["json"]["stopped"], (surface, name))
            partial = [m for m in stopped["json"]["messages"] if m.get("interrupted")]
            self.assertEqual(len(partial), 1, (surface, name))
            self.assertTrue(partial[0]["content"].startswith("纸船漂远了"), (surface, name))
            self.assertIn("generation_stopped", [f["type"] for f in sc["ws"]], (surface, name))
            # 停止时留下的半截回复只随停止结果送达，不当作新消息广播。
            created = {f["data"]["id"] for f in sc["ws"] if f["type"] in ("msg_created", "chatroom_msg_created")}
            self.assertNotIn(partial[0]["id"], created, (surface, name))

    def test_room_message_frames_carry_a_cursor(self):
        """B3 的验收面：房间消息的实时帧都带写入事务里登记的补读游标。

        唯一例外是重复发送的确认帧，与私聊同一语义：数据带 duplicate、游标为空，
        确认的只能是本场景里已经带游标广播过的那条消息；其余帧没有任何豁免。
        """
        for surface in ("lumi", "group"):
            for name, sc in masked(surface, trace(surface)).items():
                announced = set()
                for frame in sc["ws"]:
                    if frame["type"] not in _ROOM_MESSAGE_FRAMES:
                        continue
                    data = frame.get("data") or {}
                    if data.get("duplicate"):
                        self.assertEqual(frame["type"], "chatroom_msg_created", (surface, name, frame))
                        self.assertIn("sync_seq", frame, (surface, name, frame))
                        self.assertIsNone(frame["sync_seq"], (surface, name, frame))
                        self.assertIn(data.get("id"), announced, (surface, name, frame))
                        continue
                    self.assertIsInstance(frame.get("sync_seq"), int, (surface, name, frame))
                    if frame["type"] == "chatroom_msg_created":
                        announced.add(data.get("id"))

    def test_room_frames_match_their_replay_rows(self):
        """实时帧等于补读：每个带游标的房间消息帧，在同一场景登记的补读事件里有同号、同类型、同载荷的一条。

        sender_name、room_type 是实时投递时为提醒补的展示字段，不是消息本身，补读里没有。
        """
        for surface in ("lumi", "group"):
            for name, sc in masked(surface, trace(surface)).items():
                rows = {r["seq"]: r for r in sc["db"].get("sync_events", {}).get("+", [])}
                for frame in sc["ws"]:
                    if frame["type"] not in _ROOM_MESSAGE_FRAMES or frame.get("sync_seq") is None:
                        continue
                    row = rows.get(frame["sync_seq"])
                    self.assertIsNotNone(row, (surface, name, frame))
                    self.assertEqual(row["event_type"], frame["type"], (surface, name))
                    live = {k: v for k, v in frame["data"].items() if k not in _LIVE_ONLY_FIELDS}
                    self.assertEqual(row["payload"], {"json": live}, (surface, name, frame["type"]))

    def test_registry_points_at_recorded_scenarios(self):
        for registry in (KNOWN_DEFECTS, PENDING):
            for key, entry in registry.items():
                for surface, names in entry["scenarios"].items():
                    if names != ALL:
                        missing = sorted(set(names) - set(trace(surface)))
                        self.assertEqual(missing, [], (key, surface))


class RoomSyncTests(unittest.TestCase):
    """B3 修复的 K1～K3：房间消息与补读事件同事务提交，客户端在失败时得到明确反馈。"""

    def test_K1_room_message_and_cursor_commit_together(self):
        # 用户消息的补读登记失败：消息、去重登记与房间时间一起回滚，请求失败（与私聊相同），不广播。
        for surface in ("lumi", "group"):
            sc = trace(surface)["fault-sync"]
            self.assertEqual([r["status"] for r in sc["requests"]], [500], surface)
            self.assertEqual(sc["db"], {}, surface)
            self.assertEqual(sc["ws"], [], surface)
            self.assertEqual(sc["model_calls"], [], surface)

    def test_K1_reply_sync_failure_is_reported_without_a_bare_row(self):
        # 回复的补读登记失败：回复与失败提示都没有落库，客户端仍收到失败事件（不带消息，本地留提示）。
        for surface, room, failed in (("lumi", "d", "connor"), ("group", "g", "aion")):
            sc = trace(surface)["fault-sync-reply"]
            self.assertEqual(_room_rows_unsynced(sc), [], surface)
            self.assertFalse([m for m in _added(sc, f"room:{room}") if m["sender"] == failed], surface)
            failures = [e for e in _sse(sc) if e["type"] == f"{failed}_failed"]
            self.assertEqual([(e["sender"], e["message"]) for e in failures], [(failed, None)], surface)
            self.assertIn("本次回复失败", failures[0]["content"], surface)
            self.assertNotIn(f"{failed}_done", [e["type"] for e in _sse(sc)], surface)
        # 群聊里先回复的那位失败，另一位照常回复并带游标落库。
        group = trace("group")["fault-sync-reply"]
        self.assertEqual([m["sender"] for m in _added(group, "room:g")], ["user", "connor"])

    def test_K2_stopped_partial_is_replayable(self):
        for surface in ("lumi", "group"):
            sc = trace(surface)["send-stop"]
            self.assertEqual(_room_rows_unsynced(sc), [], surface)
            stopped = next(r for r in sc["requests"] if "/abort" in r["call"])["json"]["messages"]
            replayed = {r["entity_id"]: r["payload"]["json"] for r in sc["db"]["sync_events"]["+"]}
            for partial in stopped:
                self.assertEqual(replayed[partial["id"]], partial, surface)

    def test_K3_room_duplicate_send_does_not_advance_the_cursor(self):
        sc = trace("lumi")["send-duplicate"]
        confirm = _frames(sc, "chatroom_msg_created")[-1]
        self.assertIsNone(confirm.get("sync_seq"))
        self.assertTrue(confirm["data"]["duplicate"])
        user_ids = [m["id"] for m in _added(sc, "room:d") if m["sender"] == "user"]
        registered = [r for r in sc["db"]["sync_events"]["+"] if r["entity_id"] in user_ids]
        self.assertEqual(len(registered), 1)


class KnownDefectTests(unittest.TestCase):
    """按正确行为写的期望失败。修好后会“意外通过”而失败：届时删条目、去掉标记、重录金样。"""

    @unittest.expectedFailure
    def test_K4_lumi_stream_events_name_their_sender(self):
        events = [e for e in _sse(trace("lumi")["send-plain"])
                  if e["type"] in ("connor_start", "connor_chunk", "connor_done")]
        self.assertEqual({e.get("sender") for e in events}, {"connor"})

    def test_K5_private_commit_failure_reaches_the_client(self):
        """B1 已修：回复与兜底都没能落库时，客户端收到失败提示，可以重试。"""
        sc = trace("private")["fault-commit"]
        errors = [e for e in _sse(sc) if e["type"] == "stream_error"]
        self.assertEqual([e["content"] for e in errors], ["回复没有保存成功，可重试。"])
        self.assertNotIn("message", errors[0])
        self.assertEqual([m["role"] for m in _added(sc, "conv:p")], ["user"])

    def test_K7_private_edit_logs_the_supervision_it_ran(self):
        """B1 已修：编辑重发下发的监督指令如实记进系统日志。

        原用例看的是 edit-tags 里的 [COME_HOME:…]，但系统日志的识别式根本不认这种写法（另登记为 K16），
        修好 K7 也翻不过来；这里改用日志认得的锁应用指令，三个入口一起对照。
        """
        for name in ("send-supervision", "edit-supervision"):
            sc = trace("private")[name]
            self.assertIn("app_supervision:success", _tools(sc), name)
            self.assertEqual(len(_frames(sc, "app_supervision_command")), 1, name)

    def test_K8_private_edit_resend_resets_the_patrol_timer(self):
        """B1 已修：编辑重发与发送一样推迟哨兵巡逻（重新生成不是主人发消息，不重置）。"""
        for name in ("edit-tags", "edit-tags2", "edit-memsearch", "edit-weather", "edit-followup", "edit-stop"):
            self.assertEqual(len(_effects(trace("private")[name], "patrol.reset")), 1, name)
        self.assertFalse(_effects(trace("private")["regen-tags"], "patrol.reset"))

    @unittest.expectedFailure
    def test_K9_lumi_pet_command_needs_the_pet(self):
        self.assertFalse(_frames(trace("lumi")["pet-unavailable"], "pet_command"))

    @unittest.expectedFailure
    def test_K9_group_pet_command_needs_the_pet(self):
        self.assertFalse(_frames(trace("group")["pet-unavailable"], "pet_command"))

    @unittest.expectedFailure
    def test_K10_lumi_room_memory_keeps_its_source_time(self):
        rows = trace("lumi")["send-tags"]["db"]["chatroom_memories"]["+"]
        self.assertEqual([r["source_start_ts"] for r in rows], ["<ts>"])

    @unittest.expectedFailure
    def test_K10_group_aion_memory_keeps_its_source_time(self):
        rows = trace("group")["send-tags-aion"]["db"]["memories"]["+"]
        self.assertEqual([r["source_start_ts"] for r in rows], ["<ts>"])

    @unittest.expectedFailure
    def test_K16_private_logs_the_come_home_reminder_it_sent(self):
        sc = trace("private")["send-tags"]
        self.assertTrue(_frames(sc, "app_supervision_command"))
        self.assertIn("app_supervision:success", _tools(sc))


class PendingDecisionPins(unittest.TestCase):
    """待裁决项的现状。裁决前保持；裁决改变行为时，同一提交里改这里并重录金样。"""

    def test_P1_private_empty_reply_is_a_failure_you_can_retry(self):
        """B1 裁决：完全空的回复与连接中断一样，存下失败提示并告诉客户端，可以重新生成。"""
        sc = trace("private")["send-empty"]
        saved = [m for m in _added(sc, "conv:p") if m["role"] == "assistant"]
        self.assertEqual([m["content"] for m in saved], ["[本次没有成功返回回复，可重试。]"])
        errors = [e for e in _sse(sc) if e["type"] == "stream_error"]
        self.assertEqual([(e["content"], e["message"]["id"]) for e in errors],
                         [("本次没有成功返回回复，可重试。", saved[0]["id"])])

    def test_P1_action_only_reply_is_not_an_empty_reply(self):
        """只发了动作标签、没有正文的回复照常保存并执行动作，不当成空回复。"""
        sc = trace("private")["send-action-only"]
        self.assertNotIn("stream_error", [e["type"] for e in _sse(sc)])
        self.assertEqual([m["content"] for m in _added(sc, "conv:p") if m["role"] == "assistant"], [""])
        self.assertEqual([f["data"] for f in _frames(sc, "pet_command")], [{"action": "wave"}])

    def test_P1_rooms_treat_an_empty_reply_as_a_failure(self):
        sc = trace("lumi")["send-empty"]
        self.assertIn("connor_failed", [e["type"] for e in _sse(sc)])
        saved = [m for m in _added(sc, "room:d") if m["sender"] == "connor"]
        self.assertEqual(len(saved), 1)
        self.assertIn("没有成功返回回复", saved[0]["content"])

    def test_P2_private_memory_has_no_system_bubble(self):
        sc = trace("private")["send-tags"]
        self.assertIn("memory_record", [e["type"] for e in _sse(sc)])
        self.assertFalse([m for m in _added(sc, "conv:p") if "记住了" in str(m["content"])])

    def test_P2_rooms_announce_the_memory_before_the_reply(self):
        added = _added(trace("lumi")["send-tags"], "room:d")
        order = [(m["sender"], str(m["content"])[:4]) for m in added]
        self.assertEqual(order, [("user", "帮我记一"), ("system", "💾 乙记"), ("connor", "收到。[")])

    def test_P3_doudizhu_followup_currently_never_starts(self):
        result = trace("group")["doudizhu-followup"]["requests"][0]["json"]
        self.assertEqual(result["group_replies_started"], 0)

    def test_P4_private_regenerate_does_not_reissue_app_supervision(self):
        for name in ("regen-tags", "regen-supervision"):
            sc = trace("private")[name]
            self.assertFalse(_frames(sc, "app_supervision_command"), name)
            self.assertNotIn("app_supervision_commands", sc["db"], name)
        sc = trace("private")["regen-supervision"]
        self.assertIn("app_supervision:skipped", _tools(sc))
        # 指令文字照样从可见回复里去掉。
        self.assertEqual([m["content"] for m in _added(sc, "conv:p") if m["role"] == "assistant"], ["好，先休息。"])


class DifferencePins(unittest.TestCase):
    """有意的场景差异与暂不收口的实现差异：合并代码时最容易被顺手“统一”掉。"""

    def test_S2_regenerate_does_not_mark_the_active_window(self):
        self.assertTrue(_effects(trace("private")["send-tags"], "active.private"))
        self.assertFalse(_effects(trace("private")["regen-tags"], "active.private"))
        self.assertTrue(_effects(trace("lumi")["send-tags"], "active.room"))
        self.assertFalse(_effects(trace("lumi")["regen-tags"], "active.room"))

    def test_S3_video_call_rings_only_in_the_private_chat(self):
        self.assertTrue(_frames(trace("private")["send-tags"], "video_call_ring"))
        for surface, name in (("lumi", "send-tags"), ("group", "send-tags-aion")):
            self.assertFalse(_frames(trace(surface)[name], "video_call_ring"), surface)

    def test_S4_group_whisper_lands_in_the_private_chat(self):
        whispered = _added(trace("group")["send-tags-aion"], "conv:p")
        self.assertEqual([(m["role"], m["content"]) for m in whispered], [("assistant", "晚上给你讲个秘密")])
        self.assertNotIn("conv:p", trace("lumi")["send-whisper"]["history"])

    def test_H1_private_falls_back_to_text_while_rooms_isolate_each_action(self):
        private = trace("private")["fault-postprocess"]
        self.assertNotIn("memories", private["db"])
        room = trace("lumi")["fault-postprocess"]
        self.assertIn("chatroom_memories", room["db"])
        self.assertNotIn("moments", room["db"])

    def test_H3_action_system_messages_order(self):
        private = [m["role"] for m in _added(trace("private")["send-memsearch"], "conv:p")]
        self.assertEqual(private, ["user", "assistant", "system", "assistant"])
        room = [m["sender"] for m in _added(trace("lumi")["send-memsearch"], "room:d")]
        self.assertEqual(room, ["user", "system", "connor", "connor"])
        private = [(m["role"], str(m["content"])[:2]) for m in _added(trace("private")["send-tags2"], "conv:p")]
        self.assertEqual(private, [("user", "拍拍"), ("system", "「甲"), ("assistant", "好的"), ("system", "🎵 ")])
        room = [(m["sender"], str(m["content"])[:2]) for m in _added(trace("lumi")["send-tags2"], "room:d")]
        self.assertEqual(room, [("user", "拍拍"), ("system", "「乙"), ("system", "🎵 "), ("connor", "好的")])


def _update_golden():
    data = {}
    for surface in SURFACES:
        with tempfile.TemporaryDirectory(prefix=f"b0-{surface}-") as tmp:
            data[surface] = masked(surface, _run_capture(surface, Path(tmp) / "trace.json"))
    GOLD.write_text(_dump(data) + "\n", encoding="utf-8")
    print(f"已重录 {GOLD.name}：" + "，".join(f"{s} {len(data[s])} 个场景" for s in SURFACES))


def _run_capture(surface: str, out: Path):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "capture", surface, str(out)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=CAPTURE_TIMEOUT, env=env)
    if proc.returncode != 0:
        raise AssertionError(f"录制 {surface} 失败（退出码 {proc.returncode}）：\n{proc.stderr[-4000:]}")
    return json.loads(out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "capture":
        _surface, _out = sys.argv[2], Path(sys.argv[3]).resolve()
        if not _out.parent.is_relative_to(Path(tempfile.gettempdir()).resolve()) or any(_out.parent.iterdir()):
            raise SystemExit("只允许在空的临时目录里录制")
        with asyncio.Runner() as _loop, \
                patch("socket.socket.connect", side_effect=AssertionError("禁止联网")), \
                patch("subprocess.Popen", side_effect=AssertionError("禁止启动外部进程")), \
                patch("asyncio.create_subprocess_exec", side_effect=AssertionError("禁止启动外部进程")), \
                patch("asyncio.create_subprocess_shell", side_effect=AssertionError("禁止启动外部进程")):
            _result = _loop.run(capture(_surface, _out))
        _out.write_text(_dump(_result) + "\n", encoding="utf-8")
    elif sys.argv[1:] == ["--update-golden"]:
        _update_golden()
    else:
        unittest.main()
