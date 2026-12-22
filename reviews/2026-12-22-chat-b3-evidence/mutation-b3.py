"""B3 变异检查：逐处改坏房间消息与补读事件的同事务写法，确认金样与 test_room_sync 能拦住；外加一处无害改动作对照。
用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-22-chat-b3-evidence\\mutation-b3.py [--only M7,M11,C2]
在临时目录复制一份 aion-chat（不含 static），逐个改一处、跑对应用例、再还原。
不碰工作树里的代码，不联网，不调用模型；录制与测试数据都在各自的隔离临时目录里。
M7、M8 对应 B0 的同名变异：B3 把那两处原文改掉了，这里按新写法改坏同一行为。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "aion-chat"
GOLDEN_LUMI = "test_chat_behavior_golden.GoldenTests.test_lumi_matches_golden"
# (编号, 批次, 文件, 原文, 改成, 期望拦住它的用例, 说明)
MUTATIONS = [
    ("M7", "B3", "room_messages.py",
     '    return await room_event(db, "chatroom_msg_created", data)\n',
     '    return attach_sync_seq({"type": "chatroom_msg_created", "data": data}, None)\n',
     GOLDEN_LUMI, "房间消息落库后不再登记补读事件"),
    ("M8", "B3", "routes/chatroom.py",
     "    for event in events:\n        await broadcast_synced(manager, event)\n    if toc_changed:\n"
     "        await window_toc.notify_toc_updated(\"chatroom\", room_id)\n\n    room, msgs = await _load_room_and_messages(room_id)\n"
     "    if not room:\n        return {\"error\": \"房间不存在\"}\n\n    room_type = room[\"type\"]",
     "    for event in events[:1]:\n        await broadcast_synced(manager, event)\n    if toc_changed:\n"
     "        await window_toc.notify_toc_updated(\"chatroom\", room_id)\n\n    room, msgs = await _load_room_and_messages(room_id)\n"
     "    if not room:\n        return {\"error\": \"房间不存在\"}\n\n    room_type = room[\"type\"]",
     GOLDEN_LUMI, "房间编辑重发删后续消息时不再通知客户端"),
    ("M6", "B2", "routes/chatroom.py",
     "auto_tts=not safety_notice and tts_from_model and not (tts_enabled and tts_connor_voice and clean_text),",
     "auto_tts=False,", GOLDEN_LUMI, "Lumi 单聊回复后不再安排朗读（金样重录后复核）"),
    ("M9", "B2", "routes/chatroom.py", '    await _q.put({"type": "preparing", "sender": "connor"})\n', "    pass\n",
     GOLDEN_LUMI, "Lumi 单聊不再发“正在准备”事件（金样重录后复核）"),
    ("M11", "K1", "room_messages.py",
     "    return attach_sync_seq(event, await append_sync_event(db, event))\n",
     "    try:\n        seq = await append_sync_event(db, event)\n    except Exception:\n        seq = None\n"
     "    return attach_sync_seq(event, seq)\n",
     "test_chat_behavior_golden.RoomSyncTests.test_K1_room_message_and_cursor_commit_together",
     "补读登记失败被吞掉，消息照常提交"),
    ("M12", "K2", "cancelled_reply.py",
     "                    await room_event(db, 'chatroom_msg_created', message)\n",
     "                    pass\n",
     "test_chat_behavior_golden.RoomSyncTests.test_K2_stopped_partial_is_replayable",
     "房间停止半截不再登记补读"),
    ("M13", "K3", "routes/chatroom.py",
     'await broadcast_synced(manager, attach_sync_seq({"type": "chatroom_msg_created", "data": user_msg}, None))',
     'await broadcast_synced(manager, attach_sync_seq({"type": "chatroom_msg_created", "data": user_msg}, '
     'await __import__("sync_events").persist_sync_event({"type": "chatroom_msg_created", "data": user_msg})))',
     "test_chat_behavior_golden.RoomSyncTests.test_K3_room_duplicate_send_does_not_advance_the_cursor",
     "重复发送的确认又登记一条补读、推进游标"),
    ("M14", "B3", "routes/chatroom.py",
     '        events = [await update_room_message(db, updated, content=body.content, created_at=resent_at)]\n'
     '        for lm in later_msgs:\n            events.append(await delete_room_message(db, room_id, lm["id"]))\n',
     '        events = [await delete_room_message(db, room_id, lm["id"]) for lm in later_msgs]\n'
     '        events.append(await update_room_message(db, updated, content=body.content, created_at=resent_at))\n',
     GOLDEN_LUMI, "编辑重发先登记删除、后登记改发（事件顺序变了）"),
    ("M15", "B3", "routes/chatroom.py",
     '        print(f"[CHATROOM] 回复失败提示没有保存：{type(exc).__name__}: {exc}")\n        message = None\n',
     '        print(f"[CHATROOM] 回复失败提示没有保存：{type(exc).__name__}: {exc}")\n        return None\n',
     "test_chat_behavior_golden.RoomSyncTests.test_K1_reply_sync_failure_is_reported_without_a_bare_row",
     "回复与失败提示都写不进去时静默停住"),
    ("M16", "B3", "routes/chatroom.py", "    msg, next_chat = prepare_room_reply({\n",
     "    msg, next_chat = (lambda m: (m, None))({\n",
     "test_room_sync.RoomWriteTransactionTests.test_room_reply_is_prepared_before_commit_and_not_rewritten_after",
     "回复不在写入前整理（语音卡片与 [NEXT_CHAT] 回到广播时二次写库）"),
    ("M17", "守卫", "sync_log.py", '_MESSAGE_SURFACES = {"message": "私聊", "chatroom_message": "聊天室"}\n',
     '_MESSAGE_SURFACES = {"message": "私聊"}\n',
     "test_room_sync.RoomWriteTransactionTests.test_broadcast_refuses_room_write_without_cursor",
     "运行时不再拒绝不带游标的房间消息广播"),
    ("M18", "守卫", "routes/chatroom.py", "            event = await delete_room_message(db, row[\"room_id\"], msg_id)\n",
     "            await db.execute(\"DELETE FROM chatroom_messages WHERE id=?\", (msg_id,))\n"
     "            event = attach_sync_seq({\"type\": \"chatroom_msg_deleted\", \"data\": {\"id\": msg_id, \"room_id\": row[\"room_id\"]}}, None)\n",
     "test_room_sync.RoomWriteBoundaryTests.test_route_has_no_direct_room_writes_and_store_has_no_commit_or_delivery",
     "路由里重新直接写聊天室消息"),
    ("C2", "对照", "routes/chatroom.py", "async def _save_msg(\n", "# B3 对照：无害改动\nasync def _save_msg(\n",
     GOLDEN_LUMI, "只加一行注释，不应被拦住"),
]


def _apply(path: Path, old: str, new: str):
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1:
        raise SystemExit(f"要改的原文必须恰好出现一次：{path.name}: {old[:60]!r}（{text.count(old)} 次）")
    path.write_text(text.replace(old, new), encoding="utf-8")


def main():
    only = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None
    work = Path(tempfile.mkdtemp(prefix="b3-mutation-", dir=os.environ.get("TEMP")))
    copy = work / "aion-chat"
    shutil.copytree(SOURCE, copy, ignore=shutil.ignore_patterns("static", "__pycache__", "data", "*.pyc"))
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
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
