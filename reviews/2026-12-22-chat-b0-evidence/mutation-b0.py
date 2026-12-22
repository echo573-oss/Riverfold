"""B0 变异检查：逐处改坏 B1/B2/B3 将要动的行为，确认行为金样能拦住；外加一处无害改动作对照。

用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-22-chat-b0-evidence\\mutation-b0.py [--only M1,M7,C1]
在临时目录复制一份 aion-chat（不含 static），逐个改一处、跑对应的金样用例、再还原。
不碰工作树里的代码，不联网，不调用模型；录制本身在测试自己的隔离临时目录里进行。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "aion-chat"

# (编号, 对应批次, 文件, 原文, 改成, 期望被哪条用例拦住, 说明)
MUTATIONS = [
    ("M1", "B1", "routes/chat.py", "moment_matches = MOMENT_CMD_PATTERN.findall(full_text)", "moment_matches = []",
     "GoldenTests.test_private_matches_golden", "重新生成那份流水线不再处理朋友圈指令", 3),
    ("M2", "B1", "routes/chat.py", "            await export_conversation(conv_id)\n", "            pass\n",
     "GoldenTests.test_private_matches_golden", "编辑重发那份流水线不再导出对话", None),
    ("M3", "B1", "routes/chat.py", "    cam.reset_patrol_timer()\n", "    pass\n",
     "GoldenTests.test_private_matches_golden", "私聊发送不再重置巡逻计时", 1),
    ("M4", "B1", "routes/chat.py", "            await _publish_private_memory_records(saved_memories, ai_msg_id, _q)\n",
     "            pass\n", "GoldenTests.test_private_matches_golden", "私聊发送不再广播记下的记忆", 2),
    ("M5", "B1", "routes/chat.py",
     '@cancellable("private", _save_cancelled_reply)\nasync def regenerate_message(',
     "async def regenerate_message(", "GoldenTests.test_private_matches_golden", "重新生成不再可停止", 1),
    ("M6", "B2", "routes/chatroom.py",
     "auto_tts=not safety_notice and tts_from_model and not (tts_enabled and tts_connor_voice and clean_text),",
     "auto_tts=False,", "GoldenTests.test_lumi_matches_golden", "Lumi 单聊回复后不再安排朗读", 1),
    ("M7", "B3", "routes/chatroom.py",
     '    await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": msg})\n\n    if auto_tts',
     '    await manager.broadcast(__import__("sync_events").attach_sync_seq('
     '{"type": "chatroom_msg_created", "data": msg}, None))\n\n    if auto_tts',
     "GoldenTests.test_lumi_matches_golden", "房间消息落库后不再登记补读事件", 1),
    ("M8", "B3", "routes/chatroom.py",
     '        await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": lm["id"], "room_id": room_id}})\n',
     "        pass\n", "GoldenTests.test_lumi_matches_golden", "房间编辑重发删后续消息时不再通知客户端", 1),
    ("M9", "B2", "routes/chatroom.py", '    await _q.put({"type": "preparing", "sender": "connor"})\n', "    pass\n",
     "GoldenTests.test_lumi_matches_golden", "Lumi 单聊不再发“正在准备”事件", 1),
    ("M10", "红线", "routes/chat.py", '        "_parent_log_id": source_log_id,\n', '        "_parent_log_x": source_log_id,\n',
     "InvariantTests.test_followups_never_reuse_the_hot_session", "私聊联网二次回复不再带上一轮日志号（会复用热会话）", 2),
    ("C1", "对照", "routes/chat.py", "async def regenerate_message(", "# B0 对照：无害改动\nasync def regenerate_message(",
     "GoldenTests.test_private_matches_golden", "只加一行注释，不应被拦住", 1),
]


def _apply(path: Path, old: str, new: str, nth):
    text = path.read_text(encoding="utf-8")
    count = text.count(old)
    if count == 0:
        raise SystemExit(f"找不到要改的原文：{path.name}: {old[:60]!r}")
    if nth is None:
        # 编辑重发流水线里的导出：取编辑重发函数体内的第一处。
        start = text.index("async def edit_resend_message(")
        index = text.index(old, start)
    else:
        index = -1
        for _ in range(nth):
            index = text.index(old, index + 1)
    path.write_text(text[:index] + new + text[index + len(old):], encoding="utf-8")


def main():
    only = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None
    work = Path(tempfile.mkdtemp(prefix="b0-mutation-", dir=os.environ.get("TEMP")))
    copy = work / "aion-chat"
    shutil.copytree(SOURCE, copy, ignore=shutil.ignore_patterns("static", "__pycache__", "data", "*.pyc"))
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    results = []
    for mid, batch, rel, old, new, test, note, nth in MUTATIONS:
        if only and mid not in only:
            continue
        target = copy / rel
        backup = target.read_text(encoding="utf-8")
        _apply(target, old, new, nth)
        try:
            proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "-q", f"test_chat_behavior_golden.{test}"],
                                  cwd=copy, env=env, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=300)
            caught = proc.returncode != 0
        except subprocess.TimeoutExpired:
            caught = True
        finally:
            target.write_text(backup, encoding="utf-8")
        expected = mid.startswith("M")
        ok = caught == expected
        results.append(ok)
        verdict = "拦住" if caught else "未拦住"
        print(f"{mid} [{batch}] {note}：{verdict}（{test}）{'' if ok else ' ← 与预期不符'}")
    shutil.rmtree(work, ignore_errors=True)
    print(f"结果：{sum(results)}/{len(results)} 与预期一致")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
