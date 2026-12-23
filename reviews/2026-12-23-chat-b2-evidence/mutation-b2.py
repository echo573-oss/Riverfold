"""B2 变异检查：逐处改坏 Lumi 单聊并入回复核后的关键行为，确认金样与定向用例能拦住；外加一处无害改动作对照。
用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-23-chat-b2-evidence\\mutation-b2.py [--only M6,M9,C3]
在临时目录复制一份 aion-chat（不含 static），逐个改一处、跑对应用例、再还原。
不碰工作树里的代码，不联网，不调用模型；录制与测试数据都在各自的隔离临时目录里。
M6、M9 是 B0/B3 交接里 B2 的验收项：B2 删掉了单聊那份副本，这里按回复核里的同一行为改坏。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "aion-chat"
ROUTE = "routes/chatroom.py"
GOLDEN_LUMI = "test_chat_behavior_golden.GoldenTests.test_lumi_matches_golden"
DIRECT = "test_room_direct_reply"
# (编号, 批次, 文件, 原文, 改成, 期望拦住它的用例, 说明)
MUTATIONS = [
    ("M6", "B2 验收", ROUTE,
     "            auto_tts=not whispered and not safety_notice and tts_from_model and not (tts_enabled and tts_voice and clean_text),\n",
     "            auto_tts=False,\n",
     GOLDEN_LUMI, "Lumi 单聊回复后不再安排朗读"),
    ("M9", "B2 验收", ROUTE, '    await _q.put({"type": "preparing", "sender": actor})\n', "    pass\n",
     GOLDEN_LUMI, "Lumi 单聊不再发“正在准备”事件"),
    ("M19", "K4", ROUTE,
     '    await _q.put({"type": f"{prefix}_start", "id": msg_id, "sender": actor, "roster_version": room_roster.version})\n',
     '    await _q.put({"type": f"{prefix}_start", "id": msg_id})\n',
     "test_chat_behavior_golden.KnownDefectTests.test_K4_lumi_stream_events_name_their_sender",
     "开始事件又不带发言者与成员版本"),
    ("M20", "K12", ROUTE,
     " + _toy_attachments_from_triggered(triggered) + _private_whisper_attachments(triggered)",
     " + _private_whisper_attachments(triggered)",
     f"{DIRECT}.ToyCapsuleTests.test_K12_direct_toy_command_keeps_its_capsule",
     "单聊执行了玩具指令，落库又不带胶囊"),
    ("M21", "S4", ROUTE,
     "    scenes.DIRECT: _SceneRules(whispers=False, reduced=False),\n",
     "    scenes.DIRECT: _SceneRules(whispers=True, reduced=False),\n",
     f"{DIRECT}.DirectSceneRuleTests.test_whisper_is_only_stripped",
     "单聊按群聊规则处理悄悄话（念出原文、免去事后朗读）"),
    ("M21b", "S4", ROUTE,
     "    scenes.DIRECT: _SceneRules(whispers=False, reduced=False),\n",
     "    scenes.DIRECT: _SceneRules(whispers=True, reduced=False),\n",
     GOLDEN_LUMI, "同上，行为金样 send-whisper 也要拦住"),
    ("M22", "场景", ROUTE,
     "        scenes.DIRECT: {residents.COMPANION: build_connor_1v1_context},\n",
     "        scenes.DIRECT: {residents.COMPANION: build_connor_group_context},\n",
     "test_resident_context.ResidentContextTest.test_model_inputs",
     "单聊拿了群聊的上下文构造器"),
    ("M23", "场景", ROUTE,
     "        if room_roster.kind != scene:\n            raise residents.IdentityError()\n        room_roster.require(actor)\n",
     "        room_roster.require(actor)\n",
     f"{DIRECT}.RoomKindTests.test_reply_entries_refuse_the_other_room_kind",
     "回复核不再核对调用方声明的房型"),
    ("M24", "场景", ROUTE,
     '            scope_type="private" if await _get_room_type(room_id) == scenes.DIRECT else "chatroom",\n',
     '            scope_type="chatroom",\n',
     f"{DIRECT}.SceneScopeTests.test_browser_and_study_follow_the_room_scene",
     "单聊的浏览器结果按群聊作用域取"),
    ("M25", "线路", ROUTE,
     "                           lambda materials, meta: _stream_connor_model(materials, model_key, meta))\n",
     "                           lambda materials, meta: stream_ai(materials, model_key, meta))\n",
     f"{DIRECT}.DirectRouteAndSessionTests.test_route_selection_and_session_keys",
     "Lumi 默认线路不再走 Codex 命令行"),
    ("M26", "边界", ROUTE,
     "    scenes.DIRECT: _SceneRules(whispers=False, reduced=False),\n",
     "    scenes.DIRECT: _SceneRules(whispers=False, reduced=True),\n",
     f"{DIRECT}.RoomKindTests.test_new_resident_direct_chat_is_not_open_yet",
     "缩减范围可以在单聊房里发言（新居民单聊提前放开）"),
    ("M27", "单一回复核", ROUTE,
     "# ══════════════════════════════════════════════════\n#  AI 互聊\n",
     "async def _second_reply_pipeline(_q):\n"
     "    return await _consume_chatroom_realtime_stream(lambda: None, _q, chunk_type=\"connor_chunk\")\n\n\n"
     "# ══════════════════════════════════════════════════\n#  AI 互聊\n",
     f"{DIRECT}.SingleReplyCoreTests.test_room_reply_core_is_the_only_reply_pipeline",
     "又长出一份自己消费模型流的回复流程"),
    ("C3", "对照", ROUTE, "@_chatroom_reply_guard\nasync def _reply_resident(",
     "@_chatroom_reply_guard\n# B2 对照：无害改动\nasync def _reply_resident(",
     GOLDEN_LUMI, "只加一行注释，不应被拦住"),
]


def _apply(path: Path, old: str, new: str):
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1:
        raise SystemExit(f"要改的原文必须恰好出现一次：{path.name}: {old[:60]!r}（{text.count(old)} 次）")
    path.write_text(text.replace(old, new), encoding="utf-8")


def main():
    only = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None
    work = Path(tempfile.mkdtemp(prefix="b2-mutation-", dir=os.environ.get("TEMP")))
    copy = work / "aion-chat"
    shutil.copytree(SOURCE, copy, ignore=shutil.ignore_patterns("static", "__pycache__", "data", "*.pyc"))
    # 业务模块的数据目录与笔记目录都指向这次的临时目录（各用例另有自己的隔离目录）。
    env = dict(os.environ, PYTHONIOENCODING="utf-8", AIONSHOME_DATA_DIR=str(work / "data"),
               AIONSHOME_LIFE_DIARY_ROOT=str(work / "notes"))
    results = []
    for mid, batch, rel, old, new, test, note in MUTATIONS:
        if only and mid not in only:
            continue
        target = copy / rel
        backup = target.read_text(encoding="utf-8")
        _apply(target, old, new)
        try:
            proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "-q", test],
                                  cwd=copy, env=env, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=300)
            caught = proc.returncode != 0
            # 必须是目标断言失败，不能是导入错误或别的异常顺带拦下。
            assertion = "AssertionError" in proc.stderr or "FAILED (failures=" in proc.stderr
            if caught and not assertion:
                caught = "error"
        except subprocess.TimeoutExpired:
            caught = "timeout"
        finally:
            target.write_text(backup, encoding="utf-8")
        expected = mid.startswith("M")
        ok = (caught is True) == expected and caught not in ("error", "timeout")
        results.append(ok)
        verdict = {True: "拦住", False: "未拦住", "error": "报错（非断言）", "timeout": "超时"}[caught]
        print(f"{mid} [{batch}] {note}：{verdict}（{test}）{'' if ok else ' ← 与预期不符'}", flush=True)
    shutil.rmtree(work, ignore_errors=True)
    print(f"结果：{sum(results)}/{len(results)} 与预期一致")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
