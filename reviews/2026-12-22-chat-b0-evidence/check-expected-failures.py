"""核对 B0 的每条期望失败（已知缺陷 K）都是因断言不成立而失败，而不是取值写错（KeyError 等）。

用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-22-chat-b0-evidence\\check-expected-failures.py
会在测试自己的隔离临时目录里录制一次三面轨迹，不联网、不调用模型。
"""
import os
import sys
from pathlib import Path

CHAT = Path(__file__).resolve().parents[2] / "aion-chat"
sys.path.insert(0, str(CHAT))
os.chdir(CHAT)
import test_chat_behavior_golden as golden  # noqa: E402


def main():
    case = golden.KnownDefectTests()
    bad = 0
    names = sorted(n for n in dir(golden.KnownDefectTests) if n.startswith("test_"))
    for name in names:
        fn = getattr(golden.KnownDefectTests, name)
        if not getattr(fn, "__unittest_expecting_failure__", False):
            print(f"缺少 expectedFailure 标记：{name}")
            bad += 1
            continue
        try:
            fn(case)
        except AssertionError as exc:
            print(f"断言不成立（符合预期）  {name}：{str(exc).splitlines()[0][:100]}")
        except Exception as exc:  # noqa: BLE001 - 这里就是要找出非断言的失败
            print(f"失败原因不对  {name}：{type(exc).__name__}: {exc}")
            bad += 1
        else:
            print(f"意外通过（缺陷可能已修好）  {name}")
            bad += 1
    print(f"结果：{len(names) - bad}/{len(names)} 符合预期")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
