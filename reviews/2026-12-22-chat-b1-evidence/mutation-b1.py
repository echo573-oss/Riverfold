"""B1 变异检查：在收敛后的单一回复核心上逐处改坏，确认金样与接线金样能拦住；外加一处无害改动作对照。

B0 的 M1～M5、M10 按三份副本定位（“第 3 处”“编辑重发函数体内”），收敛后只剩一份，这里换成等价的新锚点；
另补本轮新增的入口参数（P4、工作记忆重置、剧场只走发送）和本轮修复（K5、K7、K8、K11、P1）的回退变异。

用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-22-chat-b1-evidence\\mutation-b1.py [--only M1,M11,C1]
在临时目录复制一份 aion-chat（不含 static），逐个改一处、跑对应用例、再还原。不碰工作树，不联网，不调用模型。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "aion-chat"
GOLD = "test_chat_behavior_golden"
WIRE = "test_private_reply_entries.PrivateReplyEntriesTest"

# (编号, 对应, 原文（必须在文件里恰好出现一次）, 改成, 期望拦住它的用例, 说明)
MUTATIONS = [
    ("M1", "B0 M1", "        moment_matches = MOMENT_CMD_PATTERN.findall(full_text)\n",
     "        moment_matches = []\n", f"{GOLD}.GoldenTests.test_private_matches_golden",
     "回复核心不再处理朋友圈指令（原：重新生成那份）"),
    ("M2", "B0 M2", "        await broadcast_app_supervision_command(supervision_command)\n"
                    "        await export_conversation(conv_id)\n",
     "        await broadcast_app_supervision_command(supervision_command)\n        pass\n",
     f"{GOLD}.GoldenTests.test_private_matches_golden", "回复核心不再导出对话（原：编辑重发那份）"),
    ("M3", "B0 M3", "    # 用户发消息时重置哨兵巡逻计时器\n    cam.reset_patrol_timer()\n",
     "    # 用户发消息时重置哨兵巡逻计时器\n    pass\n",
     f"{GOLD}.GoldenTests.test_private_matches_golden", "私聊发送不再重置巡逻计时"),
    ("M4", "B0 M4", "        await _publish_private_memory_records(saved_memories, ai_msg_id, _q)\n",
     "        pass\n", f"{GOLD}.GoldenTests.test_private_matches_golden", "回复核心不再广播记下的记忆（原：发送那份）"),
    ("M5", "B0 M5", '@cancellable("private", _save_cancelled_reply)\nasync def regenerate_message(',
     "async def regenerate_message(", f"{GOLD}.GoldenTests.test_private_matches_golden", "重新生成不再可停止"),
    ("M10", "B0 M10", '    web_reply_filter = WebCommandStreamFilter()\n    followup_usage_meta: dict = {\n'
                      '        "_parent_log_id": source_log_id,\n',
     '    web_reply_filter = WebCommandStreamFilter()\n    followup_usage_meta: dict = {\n'
     '        "_parent_log_x": source_log_id,\n',
     f"{GOLD}.InvariantTests.test_followups_never_reuse_the_hot_session",
     "私聊联网二次回复不再带上一轮日志号（会复用热会话，运行红线 3）"),
    ("M11", "P4", "        issue_app_supervision=False,\n", "        issue_app_supervision=True,\n",
     f"{GOLD}.PendingDecisionPins.test_P4_private_regenerate_does_not_reissue_app_supervision",
     "重新生成照发应用监督指令（重复执行设备控制）"),
    ("M12", "入口参数", "        tts_voice=body.tts_voice,\n        reset_working_memory=True,\n",
     "        tts_voice=body.tts_voice,\n", f"{WIRE}.test_matches_golden", "编辑重发不再让工作记忆从头记"),
    ("M13", "入口参数", "        theater=_load_theater_assist(body.theater_session_id),\n", "",
     f"{WIRE}.test_theater_assist_only_rides_on_send", "发送不再带剧场场外求助"),
    ("M14", "K11", "                await inject_private_mcp_context(history, turn.trigger_text, model_key, conv_id=conv_id)\n",
     "                pass\n", f"{WIRE}.test_mcp_context_follows_the_private_trigger_message", "回复核心不再预读 MCP"),
    ("M15", "K5", '            await _q.put({"type": "stream_error", "content": _REPLY_NOT_SAVED_NOTICE})\n',
     "            pass\n", f"{GOLD}.KnownDefectTests.test_K5_private_commit_failure_reaches_the_client",
     "回复没能落库时不再告诉客户端"),
    ("M16", "P1", "        if _is_empty_private_reply(full_text, turn_tools, kitchen_state):\n",
     "        if False:\n", f"{GOLD}.PendingDecisionPins.test_P1_private_empty_reply_is_a_failure_you_can_retry",
     "完全空的回复又落成一条空消息"),
    ("M17", "P1", '    if (text or "").strip() or turn_tools:\n', "    if turn_tools:\n",
     f"{GOLD}.PendingDecisionPins.test_P1_action_only_reply_is_not_an_empty_reply", "只有动作的回复被当成空回复"),
    ("M18", "K7", "            saved_memories=saved_memories,\n            supervision_command=supervision_command,\n",
     "            saved_memories=saved_memories,\n            supervision_command=None,\n",
     f"{GOLD}.KnownDefectTests.test_K7_private_edit_logs_the_supervision_it_ran", "系统日志又把下发的监督指令记成未产生"),
    ("M19", "K8", "    # 编辑重发也是主人在发消息：与发送一样推迟哨兵巡逻\n    cam.reset_patrol_timer()\n",
     "    # 编辑重发也是主人在发消息：与发送一样推迟哨兵巡逻\n    pass\n",
     f"{GOLD}.KnownDefectTests.test_K8_private_edit_resend_resets_the_patrol_timer", "编辑重发又不重置巡逻计时"),
    ("C1", "对照", "async def regenerate_message(", "# B1 对照：无害改动\nasync def regenerate_message(",
     f"{GOLD}.GoldenTests.test_private_matches_golden", "只加一行注释，不应被拦住"),
]


def main():
    only = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None
    work = Path(tempfile.mkdtemp(prefix="b1-mutation-", dir=os.environ.get("TEMP")))
    copy = work / "aion-chat"
    shutil.copytree(SOURCE, copy, ignore=shutil.ignore_patterns("static", "__pycache__", "data", "*.pyc"))
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    target = copy / "routes" / "chat.py"
    original = target.read_text(encoding="utf-8")
    results = []
    for mid, origin, old, new, test, note in MUTATIONS:
        if only and mid not in only:
            continue
        if original.count(old) != 1:
            raise SystemExit(f"{mid} 的原文在 routes/chat.py 里出现 {original.count(old)} 次，必须恰好一次：{old[:80]!r}")
        target.write_text(original.replace(old, new, 1), encoding="utf-8")
        try:
            proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "-q", test], cwd=copy, env=env,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
            caught = proc.returncode != 0
        except subprocess.TimeoutExpired:
            caught = True
        finally:
            target.write_text(original, encoding="utf-8")
        expected = mid.startswith("M")
        ok = caught == expected
        results.append(ok)
        print(f"{mid} [{origin}] {note}：{'拦住' if caught else '未拦住'}（{test}）{'' if ok else ' ← 与预期不符'}",
              flush=True)
    shutil.rmtree(work, ignore_errors=True)
    print(f"结果：{sum(results)}/{len(results)} 与预期一致")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
