"""居民管理的变异检查：逐处改坏一处、跑 test_resident_admin，要求目标用例失败，再原样还原。

用法（仓库根目录）：.venv\\Scripts\\python.exe -B reviews\\2026-12-24-residents-admin-evidence\\mutation-admin.py
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "aion-chat"
MUTATIONS = [
    ("M1 入住闸失效", "resident_admin.py",
     'return os.environ.get(ADMISSION_ENV, "").strip() == "1"', "return True",
     "test_admission_stays_closed_until_explicitly_opened"),
    ("M2 停用居民的单聊照常能发", "routes/chatroom.py",
     "if current.kind == scenes.DIRECT and not current.speakers:", "if False:",
     "test_two_new_residents_full_lifecycle"),
    ("M3 线路测试出错原文不遮密钥", "resident_admin.py",
     "    text = str(text or \"\")\n    for secret in", "    return str(text)\n    for secret in",
     "test_route_test_uses_the_checked_api_route_and_redacts_errors"),
    ("M4 不核版本号", "resident_admin.py",
     "if revision(current) != expected:", "if False:",
     "test_concurrent_edits_to_different_residents_both_land"),
    ("M5 头像槽不认居民 ID", "themes.py",
     '_resident_avatar_slot(slot_key) if category == "avatars" else None)', "None)",
     "test_avatar_uses_the_skin_slot_keyed_by_the_stable_id"),
    ("M6 可选线路含命令行", "resident_admin.py",
     'if cfg.get("provider") in resident_runtime.API_PROVIDERS:\n            rows.append',
     "if True:\n            rows.append",
     "test_route_choices_are_api_routes_only_and_carry_no_secrets"),
    ("M7 不拒绝同名", "resident_admin.py",
     "    if _fold(name) in taken:", "    if False:",
     "test_invalid_input_is_refused_and_the_file_is_unchanged"),
    ("M8 写入不刷新目录", "resident_admin.py",
     "        tmp.unlink(missing_ok=True)\n    residents.reload_directory()", "        tmp.unlink(missing_ok=True)",
     "test_create_assigns_a_stable_id_and_edits_never_change_it"),
    ("M9 对照：只加注释", "resident_admin.py",
     "def admission_open() -> bool:", "def admission_open() -> bool:  # 变异对照",
     None),
]


def run() -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / "run-tests.ps1"),
         "-Name", "test_resident_admin", "-VerboseOutput"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    return proc.stdout + proc.stderr


def main() -> int:
    bad = 0
    for label, rel, old, new, target in MUTATIONS:
        path = SERVER / rel
        raw = path.read_bytes()
        text = raw.decode("utf-8").replace("\r\n", "\n")
        if text.count(old) != 1:
            print(f"{label}: 找不到唯一的改写点", flush=True)
            bad += 1
            continue
        mutated = text.replace(old, new)
        if b"\r\n" in raw:
            mutated = mutated.replace("\n", "\r\n")
        path.write_bytes(mutated.encode("utf-8"))
        try:
            log = run()
        finally:
            path.write_bytes(raw)
        failed = sorted({line.split(" (")[0].split(": ", 1)[1] for line in log.splitlines()
                         if line.startswith(("FAIL: ", "ERROR: ")) and " (" in line})
        if target is None:
            ok = not failed and "RESULT: PASS" in log
        else:
            ok = target in failed
        bad += not ok
        print(f"{label}: {'符合预期' if ok else '不符合'}；失败用例 {failed or '无'}", flush=True)
    print(f"共 {len(MUTATIONS)} 处，不符合 {bad} 处")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
