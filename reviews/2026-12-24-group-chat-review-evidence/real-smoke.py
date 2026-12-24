"""群聊体验升级复审：真实模型端到端烟测（手动执行，会消耗少量真实模型额度）。

- 数据目录强制指向临时目录并断言；不读写真实聊天记录与记忆。线路凭据只在本进程内存里从现役设置读取，不落盘。
- 两位合成居民：普通 API 线路（MiniMax）与 Codex App Server 线路，人格里各带一个只属于自己的名字暗号。
- 场景一（匿名 + 全员发言）：匿名前一轮 → 开启匿名 → 匿名一轮 → 揭晓 → 揭晓后一轮。
  核对模型实际输入（匿名区间只用代号、不点出主人代号、对方真名暗号不跟匿名发言挂钩）、
  一次性会话（_ephemeral_session、Codex 每轮新线程）、SSE 与 WebSocket 出口掩码、揭晓后恢复。
- 场景二（独立作答）：同一份作答前快照、作答期间互相看不到对方答案、统一公开落库。
用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-24-group-chat-review-evidence\\real-smoke.py <输出.json>
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORK = Path(tempfile.mkdtemp(prefix="gcr-smoke-", dir=r"D:\Temp" if Path(r"D:\Temp").is_dir() else None))
os.environ["AIONSHOME_DATA_DIR"] = str(WORK / "data")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
sys.path.insert(0, str(ROOT / "aion-chat"))
os.chdir(ROOT / "aion-chat")
(WORK / "data").mkdir()
_MAIN_LIVE = Path(os.environ.get("AIONSHOME_SMOKE_MAIN_REPO", r"D:\AionsHome")) / "aion-chat" / "data"

API_ROUTE = "MiniMax M4"
CODEX_ROUTE = "Codex-5.6-Sol"
R_API = "1b6f0c2e-4a1d-4c3b-9e5f-7a8b9c0d1e2f"
R_CODEX = "2c7a1d3f-5b2e-4d4c-8f6a-8b9c0d1e2f3a"
NAME_API, NAME_CODEX = "青柚", "墨竹"
TAG_API, TAG_CODEX = "青柚收工", "墨竹落笔"

import config  # noqa: E402
for _live in (config.LIVE_DATA_DIR.resolve(), _MAIN_LIVE.resolve()):
    assert not Path(config.DATA_DIR).resolve().is_relative_to(_live), config.DATA_DIR
assert Path(config.DATA_DIR).resolve().is_relative_to(WORK), config.DATA_DIR
assert Path(config.DB_PATH).resolve().is_relative_to(WORK), config.DB_PATH
# 只在内存里取现役线路设置（含凭据），不写进临时目录。
config.SETTINGS.clear()
config.SETTINGS.update(json.loads((_MAIN_LIVE / "settings.json").read_text(encoding="utf-8")))
config.refresh_custom_models()
(WORK / "data" / "residents.json").write_text(json.dumps({"residents": [
    {"id": R_API, "name": NAME_API, "route": API_ROUTE,
     "persona": f"你叫{NAME_API}，是个说话简短、爱户外的居民。每次回复不超过两句话，结尾加上口头禅「{TAG_API}」。"},
    {"id": R_CODEX, "name": NAME_CODEX, "route": CODEX_ROUTE,
     "persona": f"你叫{NAME_CODEX}，是个安静、爱读书的居民。每次回复不超过两句话，结尾加上口头禅「{TAG_CODEX}」。"},
]}, ensure_ascii=False), encoding="utf-8")

import ai_providers  # noqa: E402
import codex_app_server  # noqa: E402
import database  # noqa: E402
import group_room_options  # noqa: E402
import residents  # noqa: E402
import window_toc  # noqa: E402
from routes import chatroom as cr  # noqa: E402
import ws as ws_module  # noqa: E402

assert Path(database.DB_PATH).resolve().is_relative_to(WORK), database.DB_PATH
residents.reload_directory()
_main_codex = Path(r"D:\AionsHome\Connor-Codex\node_modules\@openai\codex\bin\codex.js")
if not ai_providers.get_codex_script() and _main_codex.is_file():
    ai_providers._CODEX_SCRIPT = str(_main_codex)

FRAMES: list[dict] = []
THREADS: list[str] = []
WS_FRAMES: list[dict] = []


class _Sock:
    headers = {"origin": "http://localhost"}

    async def send_text(self, text):
        WS_FRAMES.append(json.loads(text))


def _install():
    real_stream = cr.stream_ai

    async def recording_stream(messages, model, meta=None, *args, **kwargs):
        actor = ((meta or {}).get("_room_log") or {}).get("actor")
        frame = {"actor": actor, "model": model, "ephemeral": bool((meta or {}).get("_ephemeral_session")),
                 "prompt": "\n".join(str(m.get("content") or "") for m in messages), "reply": ""}
        FRAMES.append(frame)
        async for chunk in real_stream(messages, model, meta, *args, **kwargs):
            if isinstance(chunk, str) and not chunk.startswith(cr.CLI_STATUS_PREFIX):
                frame["reply"] += chunk
            yield chunk

    cr.stream_ai = recording_stream
    real_thread = codex_app_server._start_ephemeral_thread

    async def recording_thread(process, pending, request_id, **kwargs):
        result = await real_thread(process, pending, request_id, **kwargs)
        THREADS.append(str((result.get("thread") or {}).get("id") or ""))
        return result

    codex_app_server._start_ephemeral_thread = recording_thread
    window_toc.schedule_check = lambda *a, **k: None      # 不触发目录压缩的额外模型调用
    cr.cam.reset_patrol_timer = lambda *a: None

    async def no_digest(*a, **k):
        return None

    cr.instant_digest = no_digest
    ws_module.manager.active.append(_Sock())


async def _drain(resp):
    events = []
    async for chunk in resp.body_iterator:
        for line in (chunk.decode() if isinstance(chunk, bytes) else chunk).splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def _masked(sender) -> bool:
    return str(sender or "") in ("user", "system", "") or str(sender).startswith("anon:")


async def scenario_anonymous(report: dict):
    room = await cr.create_room(cr.RoomCreate(title="烟测·匿名", type="group", members=[R_API, R_CODEX],
                                              speak_mode="all_turn"))
    rid = room["id"]
    f0 = len(FRAMES)
    await _drain(await cr.send_message(rid, cr.MsgSend(content="开场：两位先各用一句话打个招呼。")))
    pre = FRAMES[f0:]
    await cr.start_room_anonymous(rid)
    aliases = group_room_options.get_room_options(rid)["anonymous"]["aliases"]
    f1, w1, t1 = len(FRAMES), len(WS_FRAMES), len(THREADS)
    events = await _drain(await cr.send_message(rid, cr.MsgSend(
        content="匿名讨论：周末更适合爬山还是看书？各说一个理由。")))
    anon = FRAMES[f1:]
    anon_ws = WS_FRAMES[w1:]
    async with database.get_db() as db:
        rows = await (await db.execute(
            "SELECT sender, content, seq FROM chatroom_messages WHERE room_id=? ORDER BY seq", (rid,))).fetchall()
    started = group_room_options.get_room_options(rid)["anonymous"]["started_seq"]
    anon_rows = [r for r in rows if r[2] >= started and r[0] in (R_API, R_CODEX)]
    checks = {}
    for fr in anon:
        other = R_CODEX if fr["actor"] == R_API else R_API
        other_name = NAME_CODEX if fr["actor"] == R_API else NAME_API
        other_anon = [r[1] for r in anon_rows if r[0] == other]
        checks[fr["actor"]] = {
            "ephemeral_session": fr["ephemeral"],
            "has_anonymous_note": "[群聊说明 - 匿名讨论]" in fr["prompt"],
            "owner_alias_singled_out": f"你的代号：{aliases['user']}" in fr["prompt"],
            "owner_question_under_alias": f"匿名发言 - {aliases['user']}：" in fr["prompt"],
            "current_user_label_present": "当前用户消息" in fr["prompt"],
            # 对方本轮匿名发言若已在上下文里，只能挂在对方代号下，不能出现「真名：内容」的写法
            "other_anon_reply_labelled_real_name": any(
                f"{other_name}：{c[:12]}" in fr["prompt"] for c in other_anon if c),
            "other_anon_reply_under_alias": any(
                f"匿名发言 - {aliases[other]}：{c[:12]}" in fr["prompt"] for c in other_anon if c),
            "reply_excerpt": fr["reply"][:120],
        }
    sse_leaks = [e.get("type") for e in events
                 if not _masked(e.get("sender"))
                 or (isinstance(e.get("message"), dict) and not _masked(e["message"].get("sender")))]
    ws_leaks = [f.get("type") for f in anon_ws
                if str(f.get("type", "")).startswith("chatroom_msg_") and isinstance(f.get("data"), dict)
                and f["data"].get("room_id") == rid and not _masked(f["data"].get("sender"))]
    await cr.reveal_room_anonymous(rid)
    f2 = len(FRAMES)
    after_events = await _drain(await cr.send_message(rid, cr.MsgSend(content="揭晓后：一句话说说刚才猜对了吗？")))
    after = FRAMES[f2:]
    listed = await cr.list_messages(rid, limit=50, before=None, before_id=None, after=None, after_id=None)
    report["anonymous"] = {
        "pre_anon_turns": [{"actor": f["actor"], "model": f["model"], "ephemeral": f["ephemeral"],
                            "reply_excerpt": f["reply"][:80]} for f in pre],
        "anon_turn_checks": checks,
        "anon_codex_threads_started": len(THREADS) - t1,
        "anon_db_rows_real_senders": sorted({r[0] for r in anon_rows}),
        "sse_leaked_event_types": sse_leaks,
        "ws_leaked_frame_types": ws_leaks,
        "ws_anon_frames_checked": sum(1 for f in anon_ws if str(f.get("type", "")).startswith("chatroom_msg_")),
        "after_reveal_turns": [{"actor": f["actor"], "ephemeral": f["ephemeral"],
                                "sees_reveal_summary": "匿名讨论已揭晓" in f["prompt"],
                                "reply_excerpt": f["reply"][:80]} for f in after],
        "after_reveal_sse_real_senders": sorted({str(e["message"]["sender"]) for e in after_events
                                                 if isinstance(e.get("message"), dict)
                                                 and e["message"].get("sender") not in ("user", "system")}),
        "listed_after_reveal_senders": sorted({m["sender"] for m in listed if m["sender"] not in ("user", "system")}),
        "aliases": {("owner" if k == "user" else ("api" if k == R_API else "codex")): v for k, v in aliases.items()},
    }


async def scenario_independent(report: dict):
    room = await cr.create_room(cr.RoomCreate(title="烟测·独立作答", type="group", members=[R_API, R_CODEX],
                                              speak_mode="independent"))
    rid = room["id"]
    f0, t0 = len(FRAMES), len(THREADS)
    started = time.time()
    events = await _drain(await cr.send_message(rid, cr.MsgSend(
        content="独立作答：请各自给出一个 1 到 100 之间的数字，并用一句话说明理由。")))
    frames = FRAMES[f0:]
    async with database.get_db() as db:
        rows = await (await db.execute(
            "SELECT sender, content FROM chatroom_messages WHERE room_id=? AND sender NOT IN ('user','system') "
            "ORDER BY seq", (rid,))).fetchall()
    answers = {r[0]: r[1] for r in rows}
    checks = {}
    for fr in frames:
        other = R_CODEX if fr["actor"] == R_API else R_API
        other_answer = answers.get(other, "")
        checks[fr["actor"]] = {
            "ephemeral_session": fr["ephemeral"],
            "has_independent_note": "独立作答模式" in fr["prompt"],
            "sees_question": "1 到 100" in fr["prompt"],
            "sees_other_answer": bool(other_answer) and other_answer[:15] in fr["prompt"],
            "sees_other_tag": (TAG_CODEX if fr["actor"] == R_API else TAG_API) in fr["prompt"],
            "reply_excerpt": fr["reply"][:120],
        }
    types = [e.get("type") for e in events]
    report["independent"] = {
        "turn_checks": checks,
        "event_types": types,
        "chunk_events_before_reveal": sum(1 for t in types if str(t).endswith("_chunk")),
        "saved_answers": {("api" if k == R_API else "codex"): v[:120] for k, v in answers.items()},
        "codex_threads_started": len(THREADS) - t0,
        "seconds": round(time.time() - started, 1),
    }


async def main(out: Path):
    await database.init_db()
    _install()
    report: dict = {"routes": {"api": API_ROUTE, "codex": CODEX_ROUTE}, "errors": []}
    for fn in (scenario_anonymous, scenario_independent):
        try:
            await asyncio.wait_for(fn(report), timeout=600)
        except Exception as exc:  # 记录后继续另一个场景
            report["errors"].append(f"{fn.__name__}: {type(exc).__name__}: {exc}")
    report["all_turns"] = [{"actor": "api" if f["actor"] == R_API else "codex", "model": f["model"],
                            "ephemeral": f["ephemeral"]} for f in FRAMES]
    report["codex_thread_ids_unique"] = len(set(THREADS)) == len(THREADS)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    for raw, label in ((str(WORK), "<SMOKE_TMP>"), (str(Path.home()), "<HOME>")):
        for form in (raw, raw.replace("\\", "/"), raw.replace("\\", "\\\\")):
            text = text.replace(form, label)
    out.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    target = Path(sys.argv[1]).resolve()
    try:
        asyncio.run(main(target))
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
