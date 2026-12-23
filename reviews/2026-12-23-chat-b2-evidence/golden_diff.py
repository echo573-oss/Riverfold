"""B2 金样差异核对：比较两个版本的 test_chat_behavior_golden.json，逐面逐场景列出变化。

用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-23-chat-b2-evidence\\golden_diff.py <基线提交> [<对比提交>]
不给对比提交时与工作区文件比较。只读，不改任何文件。

判定：
- private、group 两面必须逐字相同；
- lumi 一面只允许 K4 的变化：connor_* 流事件多出 sender、message_id、roster_version 三个字段
  （修复前由 K4 遮罩从金样里去掉），其余内容必须相同。
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REL = "aion-chat/test_chat_behavior_golden.json"
K4_KEYS = ("sender", "message_id", "roster_version")


def load(rev):
    if rev is None:
        return json.loads((ROOT / REL).read_text(encoding="utf-8"))
    out = subprocess.run(["git", "show", f"{rev}:{REL}"], cwd=ROOT, capture_output=True, check=True, timeout=60)
    return json.loads(out.stdout.decode("utf-8"))


def without_k4_fields(scenario):
    scenario = json.loads(json.dumps(scenario, ensure_ascii=False))
    for request in scenario.get("requests", []):
        for event in request.get("sse", []):
            if str(event.get("type", "")).startswith("connor_"):
                for key in K4_KEYS:
                    event.pop(key, None)
    return scenario


def added_k4_fields(old, new):
    counts = {key: 0 for key in K4_KEYS}
    for old_req, new_req in zip(old.get("requests", []), new.get("requests", [])):
        for old_event, new_event in zip(old_req.get("sse", []), new_req.get("sse", [])):
            for key in K4_KEYS:
                if key in new_event and key not in old_event:
                    counts[key] += 1
    return {key: n for key, n in counts.items() if n}


def main():
    base = sys.argv[1]
    head = sys.argv[2] if len(sys.argv) > 2 else None
    old, new = load(base), load(head)
    ok = True
    print(f"基线 {base} 对比 {head or '工作区'}")
    for surface in ("private", "lumi", "group"):
        a, b = old.get(surface, {}), new.get(surface, {})
        changed = sorted(n for n in set(a) | set(b) if a.get(n) != b.get(n))
        only = sorted(set(a) ^ set(b))
        if surface != "lumi":
            verdict = "逐字相同" if not changed else f"有变化：{changed}"
            ok &= not changed
            print(f"- {surface}：{len(b)} 个场景，{verdict}")
            continue
        unexplained = [n for n in changed if n in only or without_k4_fields(b[n]) != without_k4_fields(a[n])]
        ok &= not unexplained
        print(f"- lumi：{len(b)} 个场景，{len(changed)} 个有变化，去掉 K4 三个字段后不一致的 {len(unexplained)} 个"
              + (f"：{unexplained}" if unexplained else ""))
        for name in changed:
            if name not in only:
                print(f"    {name}：新增 {added_k4_fields(a[name], b[name])}")
    print("结论：" + ("只有已批准的 K4 变化" if ok else "存在未经批准的变化"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
