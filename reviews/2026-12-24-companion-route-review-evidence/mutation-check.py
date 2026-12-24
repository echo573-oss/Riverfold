"""复审变异检查：逐处改坏源码，跑目标用例，期望失败；跑完原样恢复。"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
CHAT = ROOT / "aion-chat"
PS = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / "run-tests.ps1")]

MUTANTS = [
    ("M1 隔离房不打 _isolated_companion", "routes/chatroom.py",
     '        usage_meta["_isolated_companion"] = True\n', '        pass\n', "test_companion_route_admission"),
    ("M2 解析器签名不含成员签名", "ai_providers.py",
     '        sig_payload["roster_signature"] = roster_signature\n', '        pass\n', "test_companion_route_admission"),
    ("M3 AGY ACP 工作目录回到数据目录", "antigravity_acp.py",
     '        workspace = chat_workspace()\n', '        workspace = agy.DATA_DIR / "antigravity-acp"\n', "test_companion_route_admission"),
    ("M4 AGY 文字轮权限请求不中止", "antigravity_acp.py",
     '                if not self.audio_paths:\n                    raise agy.AntigravityError("ACP 文字与图片轮不允许原生工具或权限请求，已停止")\n',
     '', "test_companion_route_admission"),
    ("M5 Codex 环境不剥离密钥", "ai_providers.py",
     'if key not in excluded and key.upper() not in _CODEX_STRIPPED_ENV_KEYS', 'if key not in excluded', "test_companion_route_admission"),
    ("M6 准入放进隐藏旧 CLI", "resident_runtime.py",
     '    "codex_cli", "antigravity_acp", "kiro_acp",\n', '    "codex_cli", "antigravity_acp", "kiro_acp", "antigravity_cli",\n', "test_companion_route_admission"),
    ("M7 AGY ACP 调用不传成员签名", "ai_providers.py",
     'allow_delta_images=True, roster_signature=_room_roster_signature(meta),', 'allow_delta_images=True,', "test_companion_route_admission"),
    ("M8 Kiro 调用不传成员签名", "ai_providers.py",
     '                sig_extra={"provider": "kiro_acp", "model": model, "effort": effort},\n                roster_signature=_room_roster_signature(meta),\n',
     '                sig_extra={"provider": "kiro_acp", "model": model, "effort": effort},\n', "test_companion_route_admission"),
    ("M9 Codex 调用不传成员签名", "ai_providers.py",
     '                    roster_signature=_room_roster_signature(meta),\n                    isolated_companion=isolated_companion,\n',
     '                    isolated_companion=isolated_companion,\n', "test_companion_route_admission"),
    ("M10 完整聊天不放行看图（本轮修复）", "ai_providers.py",
     '"allow_image_view": not isolated_companion,', '"allow_image_view": False,', "test_companion_route_admission"),
    ("M11 隔离陪伴也放行看图", "ai_providers.py",
     '"allow_image_view": not isolated_companion,', '"allow_image_view": True,', "test_companion_route_admission"),
    ("M12 看图白名单无视开关", "codex_app_server.py",
     '| ({"imageView"} if allow_image_view else frozenset())', '| {"imageView"}', "test_companion_route_admission"),
    ("M13 Codex 只在隔离时禁原生工具", "ai_providers.py",
     '"forbid_native_tools": True,', '"forbid_native_tools": isolated_companion,', "test_companion_route_admission"),
    ("M14 AGY 白名单去掉 compact", "antigravity_acp.py",
     '"usage", "compact"}', '"usage"}', "test_antigravity_acp"),
    ("M0 对照：只加注释", "ai_providers.py",
     '"allow_image_view": not isolated_companion,', '"allow_image_view": not isolated_companion,  # 对照',
     "test_companion_route_admission"),
]


def run(name):
    proc = subprocess.run(PS + ["-Name", name], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=900)
    return proc.returncode


def main():
    results = []
    for label, rel, old, new, test in MUTANTS:
        path = CHAT / rel
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        if "\r\n" in text:
            old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
        count = text.count(old)
        if count != 1:
            results.append(f"{label}\tSKIP(匹配 {count} 处)")
            continue
        try:
            path.write_bytes(text.replace(old, new).encode("utf-8"))
            code = run(test)
        finally:
            path.write_bytes(raw)
        expect_fail = not label.startswith("M0")
        ok = (code != 0) == expect_fail
        results.append(f"{label}\t退出码 {code}\t{'符合预期' if ok else '未拦住/误报'}")
        print(results[-1], flush=True)
    Path(sys.argv[2]).write_text("\n".join(results) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
