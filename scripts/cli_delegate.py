#!/usr/bin/env python
"""Riverfold（小家 / 历史名 AionsHome）外派 CLI 编码执行器（统一封装 Codex CLI 与 Kiro CLI）。

职责：
1. 从指定基线提交自动拉出独立 git worktree，彻底隔离主工作区与并行会话。
2. 统一支持 --engine codex（默认）与 --engine kiro（带 --trust-all-tools 放开 worktree 读写与增量单测）。
3. 自动预置隔离环境变量（AIONSHOME_DATA_DIR / TEMP=D:\\Temp / UTF-8），严防触碰真实 aion-chat/data/。
4. 结束后自动核对：主工作区零污染、worktree 改动白名单与禁区路径、scripts/guard-check.py 机械质检，并导出 diff 与汇报供主 Agent 审阅合线。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ENGINES = ("codex", "kiro")
CODEX_DEFAULT_MODEL = "gpt-6.2-sol"
CODEX_DEFAULT_EFFORT = "high"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")
DEFAULT_TEMP_ROOT = Path("D:/Temp")
SCRIPTS_DIR = Path(__file__).resolve().parent

ALLOWED_DATA_PATHS = {
    "aion-chat/data/intimacy_play_pool.json",
}
FORBIDDEN_PREFIXES = (
    "aion-chat/data/",
    ".codex-attachments/",
    "aion-chat/_ondemand_tts_backup/",
)
ENV_SECRET_RE = re.compile(r"(?:^|/)\.env(?:\.[^/]+)?$", re.IGNORECASE)
KEY_FILE_RE = re.compile(r"\.(?:pem|key|p12)$", re.IGNORECASE)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _norm_rel(path_str: str) -> str:
    norm = path_str.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _path_key(path_str: str) -> str:
    norm = _norm_rel(path_str)
    return norm.lower() if os.name == "nt" else norm


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _run_git(repo_root: Path, args: list[str], *, text: bool = True, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=text,
        encoding="utf-8" if text else None,
        errors="replace" if text else None,
        timeout=timeout,
        check=False,
    )


def _is_forbidden_path(rel_path: str) -> bool:
    norm = _norm_rel(rel_path)
    low = norm.lower()
    if low in {p.lower() for p in ALLOWED_DATA_PATHS}:
        return False
    for prefix in FORBIDDEN_PREFIXES:
        if low == prefix.rstrip("/") or low.startswith(prefix):
            return True
    if ENV_SECRET_RE.search(norm) or KEY_FILE_RE.search(norm):
        return True
    return False


def resolve_commit(repo_root: Path, ref: str) -> str:
    cleaned = (ref or "").strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"--base-ref 非法或为空：{ref!r}")
    proc = _run_git(repo_root, ["rev-parse", "--verify", f"{cleaned}^{{commit}}"])
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise ValueError(f"--base-ref 不是有效的 git commit（{cleaned!r}）：{detail}")
    return proc.stdout.strip()


def validate_allow_paths(repo_root: Path, raw_paths: list[str] | None) -> list[str]:
    if not raw_paths:
        return []
    validated: list[str] = []
    seen: set[str] = set()
    repo_resolved = repo_root.resolve()
    for raw in raw_paths:
        cleaned = (raw or "").strip()
        if not cleaned or any(ord(ch) < 32 for ch in cleaned):
            raise ValueError(f"--allow-paths 包含非法路径：{raw!r}")
        trailing_slash = cleaned.endswith("/") or cleaned.endswith("\\")
        candidate = Path(cleaned)
        if candidate.is_absolute():
            try:
                rel = _norm_rel(str(candidate.resolve().relative_to(repo_resolved)))
            except ValueError as exc:
                raise ValueError(f"--allow-paths 超出仓库目录：{raw!r}") from exc
        else:
            joined = (repo_resolved / cleaned).resolve()
            try:
                rel = _norm_rel(str(joined.relative_to(repo_resolved)))
            except ValueError as exc:
                raise ValueError(f"--allow-paths 超出仓库目录：{raw!r}") from exc
        if not rel or rel == ".":
            raise ValueError(f"--allow-paths 不允许直接放开整个仓库根目录：{raw!r}")
        if trailing_slash and not rel.endswith("/"):
            rel += "/"
        if _is_forbidden_path(rel.rstrip("/")):
            raise ValueError(f"--allow-paths 包含受保护的禁区路径：{rel!r}")
        key = _path_key(rel)
        if key not in seen:
            seen.add(key)
            validated.append(rel)
    return validated


def matches_allow_paths(rel_path: str, allow_paths: list[str]) -> bool:
    if not allow_paths:
        return True
    target = _path_key(rel_path)
    for pattern in allow_paths:
        pat = _path_key(pattern)
        if pat.endswith("/"):
            if target.startswith(pat):
                return True
        elif target == pat:
            return True
    return False


def capture_workspace_snapshot(repo_root: Path) -> dict[str, str]:
    """抓取工作区未提交/未跟踪路径指纹，用于校验主工作区零污染。"""
    proc = _run_git(repo_root, ["status", "--porcelain=v1", "-uall", "-z"], text=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git status 失败：{detail}")
    snapshot: dict[str, str] = {}
    tokens = proc.stdout.split(b"\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        if not entry:
            idx += 1
            continue
        xy = entry[:2].decode("ascii", errors="replace")
        rel_raw = entry[3:].decode("utf-8", errors="replace")
        paths = [_norm_rel(rel_raw)]
        if "R" in xy or "C" in xy:
            idx += 1
            if idx < len(tokens) and tokens[idx]:
                paths.append(_norm_rel(tokens[idx].decode("utf-8", errors="replace")))
        for rel in paths:
            full = repo_root / rel
            if full.is_file():
                snapshot[_path_key(rel)] = f"{xy}:FILE:{_sha256_file(full)}"
            elif full.is_dir():
                snapshot[_path_key(rel)] = f"{xy}:DIR"
            else:
                snapshot[_path_key(rel)] = f"{xy}:MISSING"
        idx += 1
    return snapshot


def detect_changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    keys = sorted(set(before.keys()) | set(after.keys()))
    return [k for k in keys if before.get(k) != after.get(k)]


def list_worktree_changes(worktree: Path) -> tuple[list[str], list[str]]:
    """返回 (所有变动相对路径列表, 其中未跟踪新建文件列表)。"""
    proc = _run_git(worktree, ["status", "--porcelain=v1", "-uall", "-z"], text=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"worktree git status 失败：{detail}")
    all_paths: list[str] = []
    untracked: list[str] = []
    seen: set[str] = set()
    tokens = proc.stdout.split(b"\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        if not entry:
            idx += 1
            continue
        xy = entry[:2].decode("ascii", errors="replace")
        rel_raw = entry[3:].decode("utf-8", errors="replace")
        rels = [_norm_rel(rel_raw)]
        if "R" in xy or "C" in xy:
            idx += 1
            if idx < len(tokens) and tokens[idx]:
                rels.append(_norm_rel(tokens[idx].decode("utf-8", errors="replace")))
        for rel in rels:
            key = _path_key(rel)
            if key not in seen:
                seen.add(key)
                all_paths.append(rel)
                if xy == "??":
                    untracked.append(rel)
        idx += 1
    return all_paths, untracked


def _resolve_codex_binary() -> str:
    override = os.environ.get("CODEX_BIN", "").strip()
    if override:
        p = Path(override)
        if p.is_file():
            return str(p)
        found = shutil.which(override)
        if found:
            return found
        raise FileNotFoundError(f"CODEX_BIN 指向的可执行文件不存在：{override}")
    for name in ("codex", "codex.cmd", "codex.exe"):
        found = shutil.which(name)
        if found:
            return found
    raise FileNotFoundError("在 PATH 中找不到 codex / codex.cmd。")


def _resolve_kiro_binary() -> str:
    override = os.environ.get("KIRO_BIN", "").strip()
    if override:
        p = Path(override)
        if p.is_file():
            return str(p)
        found = shutil.which(override)
        if found:
            return found
        raise FileNotFoundError(f"KIRO_BIN 指向的可执行文件不存在：{override}")
    for name in ("kiro-cli", "kiro-cli.exe", "kiro"):
        found = shutil.which(name)
        if found:
            return found
    for fallback in (Path("D:/Program Files/kiro-cli.exe"), Path("C:/Program Files/kiro-cli.exe")):
        if fallback.is_file():
            return str(fallback)
    raise FileNotFoundError("在 PATH 或默认安装位置找不到 kiro-cli。")


def _resolve_repo_python(repo_root: Path) -> str:
    venv_py = repo_root / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def _default_temp_root() -> Path:
    if DEFAULT_TEMP_ROOT.exists():
        return DEFAULT_TEMP_ROOT
    return Path(tempfile.gettempdir())


def _is_registered_worktree(repo_root: Path, target: Path) -> bool:
    proc = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        return False
    target_res = target.resolve()
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            wt_path = Path(line[len("worktree "):].strip()).resolve()
            if wt_path == target_res:
                return True
    return False


def _load_worktree_helper():
    wt_script = SCRIPTS_DIR / "worktree.py"
    spec = importlib.util.spec_from_file_location("_aionshome_worktree_helper", wt_script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 worktree 工具：{wt_script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except Exception:
            pass


def cleanup_worktree(repo_root: Path, raw_worktree: str) -> int:
    repo_resolved = repo_root.resolve()
    target = Path(raw_worktree).resolve()
    if os.path.normcase(str(target)) == os.path.normcase(str(repo_resolved)):
        print("错误：严禁清理主仓库目录本身。", file=sys.stderr)
        return 1
    registered = _is_registered_worktree(repo_resolved, target)
    temp_root = _default_temp_root().resolve()
    under_temp = False
    try:
        target.relative_to(temp_root)
        under_temp = os.path.normcase(str(target)) != os.path.normcase(str(temp_root))
    except ValueError:
        under_temp = False
    if not registered and not under_temp:
        print(f"错误：目标路径既不是已登记的 git worktree，也不在临时目录 {temp_root} 下：{target}", file=sys.stderr)
        return 1

    wt_helper = _load_worktree_helper()
    if target.exists():
        # 先只摘除 Junction / symlink 本体，严禁递归删除目标目录（如主仓库 .venv）。
        for link in wt_helper.detach_reparse_points(target):
            print(f"[cli-coder] detached link: {link}")

    if registered:
        proc = _run_git(repo_resolved, ["worktree", "remove", "--force", str(target)], timeout=120)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            print(f"git worktree remove 失败：{detail}", file=sys.stderr)
            return 1
    if os.path.lexists(target):
        wt_helper.remove_tree_safely(target)
    _run_git(repo_resolved, ["worktree", "prune"])
    print(f"[cli-coder] cleaned worktree: {target}")
    return 0


@dataclass
class DelegateConfig:
    repo_root: Path
    engine: str
    base_ref: str
    base_hash: str
    task_text: str
    allow_paths: list[str]
    test_cmd: str
    model: str
    effort: str
    timeout: int
    out_dir: Path
    worktree_dir: Path
    reuse_worktree: bool
    dry_run: bool


def build_prompt(cfg: DelegateConfig) -> str:
    py_cmd = _resolve_repo_python(cfg.repo_root)
    lines = [
        f"你正在独立 git worktree 中为 Riverfold（小家，历史名 AionsHome）编写指定任务的代码（引擎：{cfg.engine}）。",
        "",
        "## 工作区与基线",
        f"- 当前隔离工作区（唯一允许读写的仓库目录）：`{cfg.worktree_dir}`",
        f"- 基线提交：`{cfg.base_hash}`（`{cfg.base_ref}`）",
        f"- 项目 Python：`{py_cmd}`",
        "",
        "## 任务要求与接口契约",
        cfg.task_text.strip(),
        "",
        "## 允许改动范围（严格白名单）",
    ]
    if cfg.allow_paths:
        for p in cfg.allow_paths:
            lines.append(f"- `{p}`")
        lines.append("- 严禁修改、创建或删除上述白名单之外的任何文件。")
    else:
        lines.append("- 仅改动与本次任务直接相关的最小文件集合，不要顺手重构无关模块。")

    lines.extend([
        "",
        "## 必须遵守的工程红线",
        f"1. **严禁触碰主仓库工作区 `{cfg.repo_root}` 或真实数据目录 `aion-chat/data/`**：所有读写仅限当前 worktree；环境变量已预置隔离的 `AIONSHOME_DATA_DIR` 与 `TEMP=D:\\Temp`，测试严禁读取或改写真实聊天库与日记目录。",
        "2. **禁止 `git add` / `git commit` / `git push` / 安装新依赖**：把审阅与合线留给主 Agent，改动保留在当前 worktree 即可。",
        "3. **只跑增量单测，严禁跑全量测试**：不要运行不带 `-Name` / `-Filter` 过滤的 `scripts\\run-tests.ps1`。",
        "4. **遵守项目约定**：注释与用户可见文案用中文、代码标识符用英文；数据库访问统一走 `await init_db()` 与 `database.get_db()`，禁止直接裸连库文件路径；若改动 `static/` 下 JS/CSS 须同步引用处的 `?v=` 版本号。",
    ])
    if cfg.test_cmd:
        lines.extend([
            "",
            "## 验收增量测试命令（完成后请实际运行）",
            f"- `{cfg.test_cmd}`",
        ])

    lines.extend([
        "",
        "## 最终汇报要求（中文）",
        "- 列出本次实际新增/修改的文件清单与关键实现说明。",
        "- 如实给出实际运行的增量测试命令与通过/失败数量；未验证范围明确说明。",
        "- 如有潜在风险、边界假设或需要主 Agent 在前端/主线整合时配合的点，单独列出来。",
    ])
    return "\n".join(lines) + "\n"


def build_engine_command(cfg: DelegateConfig, binary: str, output_file: Path) -> list[str]:
    if cfg.engine == "codex":
        add_dir = cfg.out_dir.parent if cfg.out_dir.parent == DEFAULT_TEMP_ROOT else cfg.out_dir
        cmd = [
            binary,
            "exec",
            "-m",
            cfg.model,
            "-c",
            f'model_reasoning_effort="{cfg.effort}"',
            "-s",
            "workspace-write",
            "-C",
            str(cfg.worktree_dir),
            "--add-dir",
            str(add_dir),
            "--ephemeral",
            "--color",
            "never",
            "-o",
            str(output_file),
            "-",
        ]
        return cmd

    if cfg.engine == "kiro":
        cmd = [
            binary,
            "chat",
            "--no-interactive",
            "--trust-workspace",
            "--trust-all-tools",
            "--wrap",
            "never",
        ]
        if cfg.model:
            cmd.extend(["--model", cfg.model])
        if cfg.effort:
            cmd.extend(["--effort", cfg.effort])
        return cmd

    raise ValueError(f"不支持的引擎：{cfg.engine}")


def export_worktree_patch(worktree: Path, untracked: list[str], patch_path: Path) -> None:
    parts: list[str] = []
    tracked_diff = _run_git(worktree, ["diff", "HEAD"], timeout=120)
    if tracked_diff.stdout:
        parts.append(tracked_diff.stdout.rstrip("\n"))
    for rel in untracked:
        full = worktree / rel
        if not full.is_file():
            continue
        try:
            content = full.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            parts.append(f"diff --git a/{rel} b/{rel}\nBinary untracked file: {rel}")
            continue
        file_lines = content.splitlines()
        body = "\n".join(f"+{ln}" for ln in file_lines)
        parts.append(
            f"diff --git a/{rel} b/{rel}\n"
            f"new file mode 100644\n"
            f"--- /dev/null\n"
            f"+++ b/{rel}\n"
            f"@@ -0,0 +1,{len(file_lines)} @@\n"
            f"{body}"
        )
    patch_path.write_text("\n\n".join(parts) + ("\n" if parts else ""), encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Riverfold（小家 / 历史名 AionsHome）独立 worktree 外派 CLI 编码执行器（Codex / Kiro）")
    parser.add_argument("--cleanup", default="", help="清理指定临时 worktree 路径并退出")
    parser.add_argument("--repo-root", default=str(SCRIPTS_DIR.parent), help="主仓库根目录")
    parser.add_argument("--engine", choices=ENGINES, default="codex", help="外派编码引擎（默认 codex，可选 kiro）")
    parser.add_argument("--base-ref", default="HEAD", help="创建新 worktree 的基线提交（默认 HEAD）")
    parser.add_argument("--worktree", default="", help="复用已有的独立 worktree 路径（用于多轮返修）")
    parser.add_argument("--task", default="", help="任务描述文本（与 --task-file 二选一）")
    parser.add_argument("--task-file", default="", help="任务描述 Markdown/文本文件路径（与 --task 二选一）")
    parser.add_argument("--allow-paths", nargs="*", default=[], help="允许改动的相对路径白名单（支持目录前缀以 / 结尾）")
    parser.add_argument("--test-cmd", default="", help="写入任务书的推荐增量验收命令")
    parser.add_argument("--model", default="", help="指定模型（codex 默认 gpt-6.2-sol；kiro 默认留空走 auto）")
    parser.add_argument("--effort", default="", choices=("", *EFFORTS), help="推理强度（codex 默认 high；kiro 默认留空）")
    parser.add_argument("--timeout", type=int, default=1200, help="单次调用超时秒数（默认 1200）")
    parser.add_argument("--out-dir", default="", help="自定义临时产物目录（默认在 D:\\Temp 下新建）")
    parser.add_argument("--dry-run", action="store_true", help="只生成 prompt 与命令预览，不建 worktree 也不调用 CLI")
    return parser.parse_args(argv)


def _prepare_config(args: argparse.Namespace) -> DelegateConfig:
    repo_root = Path(args.repo_root).resolve()
    if not (repo_root / ".git").exists():
        raise ValueError(f"--repo-root 不是 git 仓库：{repo_root}")

    if args.task and args.task_file:
        raise ValueError("--task 与 --task-file 不能同时指定")
    if args.task_file:
        tf = Path(args.task_file)
        if not tf.is_file():
            raise ValueError(f"--task-file 不存在：{tf}")
        task_text = tf.read_text(encoding="utf-8").strip()
    else:
        task_text = (args.task or "").strip()
    if not task_text:
        raise ValueError("必须提供 --task 或 --task-file 任务说明")

    base_hash = resolve_commit(repo_root, args.base_ref)
    allow_paths = validate_allow_paths(repo_root, args.allow_paths)

    model = (args.model or "").strip()
    if not model and args.engine == "codex":
        model = CODEX_DEFAULT_MODEL
    if model and not MODEL_RE.fullmatch(model):
        raise ValueError(f"--model 格式非法：{model!r}")

    effort = (args.effort or "").strip()
    if not effort and args.engine == "codex":
        effort = CODEX_DEFAULT_EFFORT

    if args.timeout < 30 or args.timeout > 3600:
        raise ValueError("--timeout 必须在 30~3600 秒之间")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if args.out_dir:
        out_dir = Path(args.out_dir).resolve()
    else:
        out_dir = (_default_temp_root() / f"cli-coder-{args.engine}-{stamp}-{uuid.uuid4().hex[:6]}").resolve()

    reuse = bool((args.worktree or "").strip())
    if reuse:
        worktree_dir = Path(args.worktree).resolve()
        if worktree_dir == repo_root:
            raise ValueError("--worktree 严禁指向主仓库目录本身")
        if not args.dry_run and not _is_registered_worktree(repo_root, worktree_dir):
            raise ValueError(f"--worktree 不是已登记的独立 git worktree：{worktree_dir}")
    else:
        worktree_dir = out_dir / "worktree"

    return DelegateConfig(
        repo_root=repo_root,
        engine=args.engine,
        base_ref=args.base_ref,
        base_hash=base_hash,
        task_text=task_text,
        allow_paths=allow_paths,
        test_cmd=(args.test_cmd or "").strip(),
        model=model,
        effort=effort,
        timeout=args.timeout,
        out_dir=out_dir,
        worktree_dir=worktree_dir,
        reuse_worktree=reuse,
        dry_run=bool(args.dry_run),
    )


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    args = parse_args(argv)
    repo_root = Path(args.repo_root).resolve()

    if args.cleanup:
        return cleanup_worktree(repo_root, args.cleanup)

    try:
        cfg = _prepare_config(args)
        binary = _resolve_codex_binary() if cfg.engine == "codex" else _resolve_kiro_binary()
    except Exception as exc:
        print(f"参数或环境校验失败：{exc}", file=sys.stderr)
        return 1

    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    prompt_text = build_prompt(cfg)
    prompt_file = cfg.out_dir / "prompt.md"
    output_file = cfg.out_dir / "cli-output.md"
    stderr_file = cfg.out_dir / "cli-stderr.log"
    patch_file = cfg.out_dir / "worktree.patch"
    summary_file = cfg.out_dir / "summary.json"
    prompt_file.write_text(prompt_text, encoding="utf-8")

    cmd = build_engine_command(cfg, binary, output_file)
    if cfg.dry_run:
        print(f"[cli-coder] dry-run engine={cfg.engine} model={cfg.model or 'auto'} effort={cfg.effort or 'default'}")
        print(f"[cli-coder] worktree={cfg.worktree_dir}")
        print(f"[cli-coder] prompt={prompt_file}")
        print(f"[cli-coder] cmd={json.dumps(cmd, ensure_ascii=False)}")
        return 0

    if not cfg.reuse_worktree:
        wt_add = _run_git(cfg.repo_root, ["worktree", "add", "--detach", str(cfg.worktree_dir), cfg.base_hash], timeout=120)
        if wt_add.returncode != 0:
            detail = wt_add.stderr.strip() or wt_add.stdout.strip()
            print(f"创建独立 worktree 失败：{detail}", file=sys.stderr)
            return 1

    main_before = capture_workspace_snapshot(cfg.repo_root)
    isolated_data = cfg.out_dir / "isolated_data"
    isolated_diary = cfg.out_dir / "isolated_diary"
    isolated_data.mkdir(parents=True, exist_ok=True)
    isolated_diary.mkdir(parents=True, exist_ok=True)

    run_env = os.environ.copy()
    for key in [k for k in list(run_env) if re.match(r"^GIT_CONFIG_(?:COUNT|KEY_\d+|VALUE_\d+)$", k)]:
        run_env.pop(key, None)
    temp_str = str(_default_temp_root())
    run_env["TEMP"] = temp_str
    run_env["TMP"] = temp_str
    run_env["PYTHONIOENCODING"] = "utf-8"
    run_env["PYTHONUTF8"] = "1"
    run_env["AIONSHOME_DATA_DIR"] = str(isolated_data)
    run_env["AIONSHOME_LIFE_DIARY_ROOT"] = str(isolated_diary)
    # 保留 CODEX_HOME 供外部 codex CLI 读取登录态；run-tests.ps1 会自行隔离测试子进程的 CODEX_HOME。

    timed_out = False
    cli_rc = 0
    stdout_text = ""
    stderr_text = ""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cfg.worktree_dir),
        env=run_env,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout_text, stderr_text = proc.communicate(input=prompt_text, timeout=cfg.timeout)
        cli_rc = proc.returncode
        stdout_text = stdout_text or ""
        stderr_text = stderr_text or ""
    except subprocess.TimeoutExpired:
        timed_out = True
        cli_rc = 124
        _kill_process_tree(proc.pid)
        try:
            proc.kill()
        except OSError:
            pass
        try:
            out_tail, err_tail = proc.communicate(timeout=5)
        except Exception:
            out_tail, err_tail = "", ""
        stdout_text = out_tail or ""
        stderr_text = err_tail or ""

    stderr_file.write_text(stderr_text, encoding="utf-8")
    if cfg.engine == "codex" and output_file.is_file():
        report_text = output_file.read_text(encoding="utf-8", errors="replace")
    else:
        report_text = stdout_text
        output_file.write_text(report_text, encoding="utf-8")

    main_after = capture_workspace_snapshot(cfg.repo_root)
    main_changed = detect_changed_paths(main_before, main_after)
    wt_changed, wt_untracked = list_worktree_changes(cfg.worktree_dir)
    export_worktree_patch(cfg.worktree_dir, wt_untracked, patch_file)

    forbidden_hits = [p for p in wt_changed if _is_forbidden_path(p)]
    out_of_scope = [p for p in wt_changed if not matches_allow_paths(p, cfg.allow_paths)]

    guard_result: dict | None = None
    guard_script = cfg.worktree_dir / "scripts" / "guard-check.py"
    if wt_changed and guard_script.is_file():
        py_cmd = _resolve_repo_python(cfg.repo_root)
        g_proc = subprocess.run(
            [py_cmd, str(guard_script), "--paths", *wt_changed],
            cwd=str(cfg.worktree_dir),
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        guard_result = {
            "returncode": g_proc.returncode,
            "stdout": g_proc.stdout.strip(),
            "stderr": g_proc.stderr.strip(),
        }

    status = "PASS"
    exit_code = 0
    if timed_out:
        status = "TIMEOUT"
        exit_code = 1
    elif main_changed:
        status = "MAIN_WORKSPACE_VIOLATION"
        exit_code = 1
    elif forbidden_hits or out_of_scope:
        status = "SCOPE_VIOLATION"
        exit_code = 1
    elif cli_rc != 0:
        status = "CLI_ERROR"
        exit_code = 1
    elif guard_result and guard_result["returncode"] != 0:
        status = "GUARD_FAILED"
        exit_code = 1

    summary = {
        "status": status,
        "engine": cfg.engine,
        "model": cfg.model or "auto",
        "effort": cfg.effort or "default",
        "base_hash": cfg.base_hash,
        "worktree": str(cfg.worktree_dir),
        "out_dir": str(cfg.out_dir),
        "prompt": str(prompt_file),
        "output": str(output_file),
        "stderr": str(stderr_file),
        "patch": str(patch_file),
        "cli_rc": cli_rc,
        "timed_out": timed_out,
        "main_workspace_changed": main_changed,
        "worktree_changed": wt_changed,
        "worktree_untracked": wt_untracked,
        "forbidden_hits": forbidden_hits,
        "out_of_scope": out_of_scope,
        "guard_check": guard_result,
    }
    summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[cli-coder] status={status} engine={cfg.engine} model={summary['model']} effort={summary['effort']}")
    print(f"[cli-coder] cli_rc={cli_rc} timed_out={timed_out}")
    print(f"[cli-coder] worktree={cfg.worktree_dir}")
    print(f"[cli-coder] patch={patch_file}")
    print(f"[cli-coder] summary={summary_file}")
    print(f"[cli-coder] worktree_changed={wt_changed}")
    if main_changed:
        print(f"[cli-coder] MAIN_WORKSPACE_VIOLATION={main_changed}")
    if forbidden_hits:
        print(f"[cli-coder] FORBIDDEN_HITS={forbidden_hits}")
    if out_of_scope:
        print(f"[cli-coder] OUT_OF_SCOPE={out_of_scope}")
    if guard_result:
        print(f"[cli-coder] guard-check rc={guard_result['returncode']}: {guard_result['stdout'] or guard_result['stderr']}")
    print("===== CLI-CODER 原始汇报 =====")
    print(report_text.rstrip())
    print("===== CLI-CODER 原始汇报结束 =====")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
