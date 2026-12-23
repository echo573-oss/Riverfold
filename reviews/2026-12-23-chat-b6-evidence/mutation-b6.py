"""B6 变异检查：逐处改坏新居民单聊与记忆接入的关键判断，确认定向用例能拦住；外加两处无害改动作对照。
用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-23-chat-b6-evidence\\mutation-b6.py [--only P1,J2,C1]
在临时目录复制一份 aion-chat（静态资源只带代码与样式），逐个改一处、跑对应用例、再还原。
不碰工作树里的代码，不联网，不调用模型；测试数据都在各自的隔离临时目录里。浏览器用例需要
PLAYWRIGHT_PATH 指向本机 playwright（与 run-tests.ps1 -Profile browser 相同）。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "aion-chat"
DIRECT = "test_resident_direct"
MEMORY = "test_resident_direct_memory"
CANARY = f"{MEMORY}.DirectPrivacyCanaryTests"
UI = "test_chatroom_resident_direct_ui.js"
BROWSER = "test_resident_direct_browser.js"

# (编号, 方面, 文件, 原文, 改成, 期望拦住它的用例, 说明)；原文必须在文件里恰好出现一次。
MUTATIONS = [
    ("P1", "房型", "resident_scenes.py",
     " or members != set(order) or order[1] == residents.PRIMARY:",
     " or members != set(order):",
     f"{DIRECT}.DirectRoomTests.test_invalid_direct_rooms_are_refused_without_leftovers",
     "单聊房成员核对放过原主槽"),
    ("P2", "分派", "routes/chatroom.py",
     "    partner = scenes.direct_partner(await _room_roster(room_id))\n    if partner == residents.COMPANION:\n",
     "    partner = scenes.direct_partner(await _room_roster(room_id))\n    if True:\n",
     f"{DIRECT}.DirectReplyTests.test_each_resident_answers_in_its_own_window",
     "所有单聊都交给 Lumi 回复"),
    ("P3", "分派", "routes/chatroom.py",
     "    partner = scenes.direct_partner(await _room_roster(room_id))\n    if partner == residents.COMPANION:\n",
     "    partner = scenes.direct_partner(await _room_roster(room_id))\n    if False:\n",
     f"{DIRECT}.DirectReplyTests.test_lumi_direct_chat_still_uses_its_own_path",
     "Lumi 单聊不再走她原来的入口"),
    ("P4", "场景", "routes/chatroom.py",
     "    scenes.DIRECT: _SceneRules(whispers=False, reduced=True),\n",
     "    scenes.DIRECT: _SceneRules(whispers=False, reduced=False),\n",
     f"{DIRECT}.DirectReplyTests.test_each_resident_answers_in_its_own_window",
     "新居民不能在单聊里发言"),
    ("P5", "场景", "chatroom.py",
     "        note = _direct_note(labels)\n",
     "        note = _group_note(actor, participants, labels)\n",
     f"{DIRECT}.DirectReplyTests.test_each_resident_answers_in_its_own_window",
     "新居民单聊写成群聊说明"),
    ("P6", "场景", "chatroom.py",
     "connor_room_id=room_id, include_group=False)\n",
     "connor_room_id=room_id, include_group=True)\n",
     f"{CANARY}.test_direct_prompt_reads_only_its_own_window_and_admissible_memories",
     "新居民单聊读进群聊记录"),
    ("P7", "时间线", "context_builder.py",
     "        else:\n            conditions = [scenes.history_filter(who, scenes.DIRECT)]\n",
     "        elif who == \"connor\":\n            conditions = [scenes.history_filter(who, scenes.DIRECT)]\n",
     f"{DIRECT}.DirectReplyTests.test_window_only_reads_its_own_records",
     "新居民的单聊来源又只给原第二槽"),
    ("P8", "时间线", "context_builder.py",
     "            conditions = [scenes.history_filter(who, scenes.DIRECT)]\n",
     "            conditions = [f\"r.type='{scenes.DIRECT}'\"]\n",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "单聊来源不按在场核对（按房型读全部单聊）"),
    ("P9", "记忆受众", "memory_audience.py",
     "members <= set(scenes.SCENE_BASE) or members <= {scenes.OWNER, reader})",
     "members <= set(scenes.SCENE_BASE))",
     f"{MEMORY}.DirectMemoryTests.test_a_note_in_a_direct_room_stays_with_the_resident",
     "本人单聊记下的事回不到本人单聊"),
    ("P10", "记忆受众", "memory_audience.py",
     "members <= set(scenes.SCENE_BASE) or members <= {scenes.OWNER, reader})",
     "True)",
     f"{MEMORY}.DirectMemoryTests.test_a_note_in_a_direct_room_stays_with_the_resident",
     "单聊来源的记忆能带进任何房间"),
    ("P11", "记忆受众", "memory_audience.py",
     "members <= set(scenes.SCENE_BASE) or members <= {scenes.OWNER, reader})",
     "True)",
     f"{CANARY}.test_direct_canaries_do_not_reach_other_prompts",
     "同上，圆桌提示词也要拦住"),
    ("P12", "整理", "resident_memory.py",
     "f\"WHERE {scenes.history_filter(actor, head['kind'])} AND {_UNCOVERED} \"",
     "f\"WHERE {scenes.history_filter(actor)} AND {_UNCOVERED} \"",
     f"{MEMORY}.DirectMemoryTests.test_digest_takes_one_scene_per_batch",
     "单聊与群聊混在一批整理"),
    ("P13", "整理", "resident_memory.py",
     "        if len(rows) < minimum:\n            continue\n",
     "        if len(rows) < minimum:\n            return []\n",
     f"{MEMORY}.DirectMemoryTests.test_a_scene_short_of_the_minimum_does_not_hold_back_the_other",
     "一种场景攒不够就压住另一种"),
    ("P14", "活跃窗口", "active_window_state.py",
     "            if not await scenes.life_room(db, room_id, residents.COMPANION):\n                return\n",
     "            pass\n",
     f"{DIRECT}.DirectBoundaryTests.test_resident_window_is_not_lumis_window",
     "新居民单聊算成 Lumi 的活跃窗口"),
    ("P15", "整理计时", "routes/chatroom.py",
     'if _room_d.get("type") == scenes.GROUP or await scenes.owns_direct(_db, room_id, residents.COMPANION):',
     'if _room_d.get("type") in (scenes.GROUP, scenes.DIRECT):',
     f"{DIRECT}.DirectBoundaryTests.test_resident_window_is_not_lumis_window",
     "新居民单聊给 Lumi 的自动整理计时"),
    ("P16", "提醒", "ws.py",
     '    elif _resident_sender(sender) and not str(data.get("sender_name") or "").strip():',
     "    elif False:",
     f"{DIRECT}.DirectLifecycleTests.test_stop_regenerate_edit_resend_and_replay",
     "新居民的提醒不带登记的名字"),
    ("P17", "互动玩法", "routes/chatroom.py",
     "    if not resident_runtime.legacy_scene(await _room_roster(room_id)):\n"
     "        raise residents.IdentityError(\"这个房间还没有开放这项玩法\")\n",
     "    return\n",
     f"{DIRECT}.DirectBoundaryTests.test_lumi_only_entries_refuse_resident_rooms",
     "新居民单聊里能开互动玩法"),
    ("P18", "生活日记", "life_diary.py",
     "            if await scenes.expanded(db, parent):\n                return False\n",
     "            pass\n",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "新居民单聊里主人的话记进生活日记"),
    ("P19", "正式私聊", "chat_branching.py",
     "            mine = await scenes.direct_room_filter(db, residents.COMPANION)\n",
     "            mine = f\"r.type='{scenes.DIRECT}'\"\n",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "Lumi 的正式私聊列表按房型列出所有单聊"),
    ("P20", "正式私聊", "chat_branching.py",
     "            if not await scenes.owns_direct(db, wid, residents.COMPANION):\n"
     "                raise ValueError(\"仅支持从正式私聊窗口分支（不支持群聊房间）\")\n            if q:\n",
     "            if False:\n                pass\n            if q:\n",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "按窗口读 Lumi 正式私聊时不核对是不是她的"),
    ("P21", "搜索", "routes/search.py",
     'room_filter = f" AND {await scenes.direct_room_filter(db, residents.COMPANION)}"',
     "room_filter = \" AND r.type = 'connor_1v1'\"",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "搜索的“Lumi 私聊”筛选混进别的居民的单聊"),
    ("P22", "人格演化", "persona_evolution.py",
     "                WHERE {scenes.history_filter(residents.COMPANION, scenes.DIRECT)}\n",
     "                WHERE r.type='connor_1v1'\n",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "人格演化按房型读单聊"),
    ("P23", "朋友圈", "routes/moments.py",
     "f\"WHERE {scenes.history_filter(who, scenes.DIRECT)} AND m.sender != 'system' \"",
     "\"WHERE r.type = 'connor_1v1' AND m.sender != 'system' \"",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "朋友圈上下文按房型读单聊"),
    ("P24", "哨兵", "camera.py",
     "        connor_direct = await scenes.direct_room_filter(db, residents.COMPANION)\n        cur = await db.execute(\n"
     '            f"SELECT r.id FROM chatroom_rooms r WHERE {connor_direct} ORDER BY r.updated_at DESC LIMIT 1"\n'
     "        )\n        connor_room = await cur.fetchone()\n        if connor_room:\n            cur = await db.execute(\n"
     "                \"SELECT '第二AI私聊' AS source, sender, content, created_at \"\n",
     "        connor_direct = \"r.type='connor_1v1'\"\n        cur = await db.execute(\n"
     '            f"SELECT r.id FROM chatroom_rooms r WHERE {connor_direct} ORDER BY r.updated_at DESC LIMIT 1"\n'
     "        )\n        connor_room = await cur.fetchone()\n        if connor_room:\n            cur = await db.execute(\n"
     "                \"SELECT '第二AI私聊' AS source, sender, content, created_at \"\n",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "哨兵记录取最近更新的任意单聊"),
    ("P24b", "哨兵", "camera.py",
     "        connor_direct = await scenes.direct_room_filter(db, residents.COMPANION)\n        cur = await db.execute(\n"
     '            f"SELECT r.id FROM chatroom_rooms r WHERE {connor_direct} ORDER BY r.updated_at DESC LIMIT 1"\n'
     "        )\n        connor_room = await cur.fetchone()\n        if connor_room:\n            cur = await db.execute(\n"
     "                \"SELECT created_at FROM chatroom_messages \"\n",
     "        connor_direct = \"r.type='connor_1v1'\"\n        cur = await db.execute(\n"
     '            f"SELECT r.id FROM chatroom_rooms r WHERE {connor_direct} ORDER BY r.updated_at DESC LIMIT 1"\n'
     "        )\n        connor_room = await cur.fetchone()\n        if connor_room:\n            cur = await db.execute(\n"
     "                \"SELECT created_at FROM chatroom_messages \"\n",
     f"{CANARY}.test_direct_canaries_do_not_reach_side_paths",
     "哨兵的最后发言时间取最近更新的任意单聊"),
    ("P25", "Lumi 整理", "chatroom.py",
     'f"SELECT r.id FROM chatroom_rooms r WHERE {mine} ORDER BY r.updated_at DESC LIMIT 1"',
     "\"SELECT r.id FROM chatroom_rooms r WHERE r.type='connor_1v1' ORDER BY r.updated_at DESC LIMIT 1\"",
     f"{CANARY}.test_lumis_digest_never_reads_resident_direct_rooms",
     "Lumi 整理出的记忆记到最近更新的任意单聊名下"),
    ("P26", "未来信", "future_letters/aionshome_adapter.py",
     "                    WHERE {scenes.history_filter(pid, scenes.DIRECT)}\n",
     "                    WHERE r.type = 'connor_1v1'\n",
     f"{CANARY}.test_future_letters_never_sample_or_expand_resident_direct_rooms",
     "随机回忆按房型抽单聊"),
    ("P27", "未来信", "future_letters/aionshome_adapter.py",
     'if anchor["room_type"] == scenes.DIRECT and not await scenes.owns_direct(db, anchor["window_id"], actor_id):',
     'if actor_id == "aion" and anchor["room_type"] == scenes.DIRECT:',
     f"{CANARY}.test_future_letters_never_sample_or_expand_resident_direct_rooms",
     "原文展开退回旧规则：Lumi 能读任何单聊"),
    ("J1", "页面流式", "static/chatroom.js",
     "  const sender = prefix === 'resident' ? (crIsResident(data.sender) ? data.sender : '') : prefix;",
     "  const sender = prefix === 'resident' ? 'connor' : prefix;",
     UI, "新居民的流事件画成 Lumi 的气泡"),
    ("J2", "页面入口", "static/chatroom.css",
     "body[data-room-access=\"chat\"] [data-full-access-only],\n",
     "",
     BROWSER, "收起专属入口的那条规则没了"),
    ("J3", "页面入口", "static/chatroom.js",
     "  return crIsResident(crDirectPartner(room)) ? 'chat' : 'full';",
     "  return 'full';",
     BROWSER, "新居民单聊按完整权限显示入口"),
    ("J4", "页面入口", "static/chatroom.html",
     "<button onclick=\"openMemory()\" data-full-access-only>",
     "<button onclick=\"openMemory()\">",
     BROWSER, "记忆库入口漏了标记"),
    ("J5", "页面样式", "static/chatroom.css",
     ".message-row:is(.connor, .resident) .msg-content .bubble {\n  background: #F0E2D2;",
     ".message-row.connor .msg-content .bubble {\n  background: #F0E2D2;",
     BROWSER, "新居民气泡不再沿用伴侣那一档"),
    ("J6", "生成控制", "static/generation-control.js",
     "if (generation && /^(start|aion_start|connor_start|resident_start)$/.test(event.type) && event.id) {",
     "if (generation && /^(start|aion_start|connor_start)$/.test(event.type) && event.id) {",
     UI, "停止时认不出新居民正在生成的消息"),
    ("C1", "对照", "routes/chatroom.py",
     "    partner = scenes.direct_partner(await _room_roster(room_id))\n",
     "    # B6 对照：无害改动\n    partner = scenes.direct_partner(await _room_roster(room_id))\n",
     DIRECT, "只加一行注释，不应被拦住"),
    ("C2", "对照", "static/chatroom.js",
     "function crIsResident(sender) {\n",
     "// B6 对照：无害改动\nfunction crIsResident(sender) {\n",
     UI, "只加一行注释，不应被拦住"),
]

_MEDIA = ("*.png", "*.jpg", "*.jpeg", "*.webp", "*.gif", "*.mp3", "*.mp4", "*.wav", "*.ogg", "*.m4a",
          "*.woff", "*.woff2", "*.ttf", "*.otf", "*.ico", "*.onnx", "*.bin")


def _apply(path: Path, old: str, new: str) -> bytes:
    """按原字节改，保留文件自己的换行；返回原字节供还原。"""
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    if "\r\n" in text:
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
    if text.count(old) != 1:
        raise SystemExit(f"要改的原文必须恰好出现一次：{path.name}: {old[:60]!r}（{text.count(old)} 次）")
    path.write_bytes(text.replace(old, new).encode("utf-8"))
    return raw


def _run(copy: Path, env: dict, test: str) -> tuple[int, str]:
    if test.endswith(".js"):
        command = ["node", "--test", "--test-reporter=tap", test]
    else:
        command = [sys.executable, "-B", "-m", "unittest", "-q", test]
    proc = subprocess.run(command, cwd=copy, env=env, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=600)
    return proc.returncode, proc.stdout + proc.stderr


def main():
    only = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None
    work = Path(tempfile.mkdtemp(prefix="b6-mutation-", dir=os.environ.get("TEMP")))
    copy = work / "aion-chat"
    shutil.copytree(SOURCE, copy, ignore=shutil.ignore_patterns(
        "__pycache__", "data", "*.pyc", "_ondemand_tts_backup", ".codex-attachments", *_MEDIA))
    # 业务模块的数据目录与笔记目录都指向这次的临时目录（各用例另有自己的隔离目录）。
    env = dict(os.environ, PYTHONIOENCODING="utf-8", AIONSHOME_DATA_DIR=str(work / "data"),
               AIONSHOME_LIFE_DIARY_ROOT=str(work / "notes"))
    results = []
    try:
        for mid, aspect, rel, old, new, test, note in MUTATIONS:
            if only and mid not in only:
                continue
            target = copy / rel
            backup = _apply(target, old, new)
            try:
                code, output = _run(copy, env, test)
                caught = code != 0
                # 必须是断言失败，不能是导入错误或别的异常顺带拦下。
                assertion = ("AssertionError" in output or "FAILED (failures=" in output
                             or "ERR_ASSERTION" in output)
                if caught and not assertion:
                    caught = "error"
            except subprocess.TimeoutExpired:
                caught = "timeout"
            finally:
                target.write_bytes(backup)
            expected = not mid.startswith("C")
            ok = caught is expected
            results.append(ok)
            verdict = {True: "拦住", False: "未拦住", "error": "报错（非断言）", "timeout": "超时"}[caught]
            print(f"{mid} [{aspect}] {note}：{verdict}（{test}）{'' if ok else ' ← 与预期不符'}", flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"结果：{sum(results)}/{len(results)} 与预期一致")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
