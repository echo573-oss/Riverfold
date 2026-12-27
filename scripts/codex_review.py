#!/usr/bin/env python
"""Riverfold（小家 / 历史名 AionsHome）Codex CLI 独立审阅执行器（防“球员兼裁判”机械封装）。

职责：
1. 只接受客观结构化参数（commit 区间、台账路径、issue ID、文件范围），拒绝任何自由引导文本。
2. 基于固定中性模板生成 prompt.md（verify 模式禁止注入修复方的 fix_note）。
3. 调起 Codex CLI 执行隔离审阅或按规范更新台账，结束后核对工作区改动范围与台账完整性。
4. 原样输出 Codex 结论全文并留痕到临时输出目录，方便人工或上层 Agent 如实呈现。
"""

from __future__ import annotations

import argparse
import hashlib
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

ISSUE_ID_RE = re.compile(r"^AH-(?:\d{8}|\d{4})-\d{2,}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
EFFORTS = ("low", "medium", "high", "xhigh")
MODES = ("verify", "audit", "quick")
MAX_CHANGED_FILES_IN_PROMPT = 80
DEFAULT_TEMP_ROOT = Path("D:/Temp")
SCRIPTS_DIR = Path(__file__).resolve().parent


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _norm_rel(path_str: str) -> str:
    norm = path_str.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _path_key(path_str: str) -> str:
    norm = _norm_rel(path_str)
    return norm.lower() if os.name == "nt" else norm


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _run_git(repo_root: Path, args: list[str], *, text: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=text,
        encoding="utf-8" if text else None,
        errors="replace" if text else None,
        timeout=60,
        check=False,
    )


def resolve_commit(repo_root: Path, ref: str, *, label: str) -> str:
    cleaned = (ref or "").strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"{label} 非法或为空：{ref!r}")
    proc = _run_git(repo_root, ["rev-parse", "--verify", f"{cleaned}^{{commit}}"])
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise ValueError(f"{label} 不是有效的 git commit（{cleaned!r}）：{detail}")
    return proc.stdout.strip()


def validate_ledger_path(repo_root: Path, raw_ledger: str, *, must_exist: bool) -> tuple[Path, str]:
    cleaned = (raw_ledger or "").strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"--ledger 路径非法：{raw_ledger!r}")
    reviews_dir = (repo_root / "reviews").resolve()
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = (repo_root / candidate).resolve()
    else:
        candidate = candidate.resolve()
    try:
        rel_in_reviews = candidate.relative_to(reviews_dir)
    except ValueError as exc:
        raise ValueError(f"--ledger 必须位于 {reviews_dir} 目录下：{raw_ledger!r}") from exc
    if not candidate.name.endswith(".issues.json"):
        raise ValueError(f"--ledger 文件名必须以 .issues.json 结尾：{candidate.name!r}")
    if must_exist and not candidate.is_file():
        raise ValueError(f"verify 模式下台账文件不存在：{candidate}")
    rel_repo = _norm_rel(str(Path("reviews") / rel_in_reviews))
    return candidate, rel_repo


def validate_scope_paths(repo_root: Path, raw_paths: list[str] | None) -> list[str]:
    if not raw_paths:
        return []
    validated: list[str] = []
    seen: set[str] = set()
    repo_resolved = repo_root.resolve()
    for raw in raw_paths:
        if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
            raise ValueError(f"--paths 不允许包含空白或控制字符：{raw!r}")
        if raw.startswith(("/", "\\")) or ":" in raw:
            raise ValueError(f"--paths 只接受仓库内相对路径，禁止绝对路径或盘符：{raw!r}")
        norm = _norm_rel(raw)
        if not norm or norm == ".":
            raise ValueError(f"--paths 非法路径：{raw!r}")
        parts = [p for p in norm.split("/") if p]
        if ".." in parts:
            raise ValueError(f"--paths 禁止包含 '..'：{raw!r}")
        canonical = "/".join(parts)
        try:
            (repo_resolved / canonical).resolve().relative_to(repo_resolved)
        except ValueError as exc:
            raise ValueError(f"--paths 超出仓库范围：{raw!r}") from exc
        low = canonical.lower()
        if low == "aion-chat/data" or low.startswith("aion-chat/data/"):
            raise ValueError(f"--paths 禁止指向真实数据目录 aion-chat/data/：{raw!r}")
        if _path_key(canonical) not in seen:
            seen.add(_path_key(canonical))
            validated.append(canonical)
    return validated


def validate_issue_ids(raw_ids: list[str] | None) -> list[str]:
    if not raw_ids:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_ids:
        iid = (raw or "").strip()
        if not ISSUE_ID_RE.match(iid):
            raise ValueError(f"--issues 包含非法编号（应为 AH-YYYYMMDD-NN）：{raw!r}")
        if iid not in seen:
            seen.add(iid)
            out.append(iid)
    return out


@dataclass(frozen=True)
class ReviewConfig:
    mode: str
    repo_root: Path
    before_hash: str | None
    after_hash: str
    baseline_hash: str | None
    ledger_path: Path | None
    ledger_rel: str | None
    issues: tuple[dict, ...]
    scope_paths: tuple[str, ...]
    changed_files: tuple[str, ...]
    update_ledger: bool
    model: str
    effort: str
    timeout: int
    out_dir: Path
    verify_dir: Path
    dry_run: bool


def _collect_changed_files(repo_root: Path, before_hash: str | None, after_hash: str) -> tuple[str, ...]:
    if before_hash:
        proc = _run_git(repo_root, ["diff", "--name-only", f"{before_hash}..{after_hash}"])
    else:
        proc = _run_git(repo_root, ["diff-tree", "--no-commit-id", "--name-only", "-r", after_hash])
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise ValueError(f"无法获取 git 变更文件清单：{detail}")
    files = [_norm_rel(line.strip()) for line in proc.stdout.splitlines() if line.strip()]
    return tuple(files)


def _load_objective_verify_issues(
    repo_root: Path,
    ledger_path: Path,
    requested_ids: list[str],
) -> tuple[dict, ...]:
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"读取台账失败 {ledger_path}：{exc!r}") from exc
    raw_issues = data.get("issues")
    if not isinstance(raw_issues, list):
        raise ValueError(f"台账格式非法（缺少 issues 列表）：{ledger_path}")

    by_id = {
        str(item.get("id") or "").strip(): item
        for item in raw_issues
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }
    if requested_ids:
        missing = [iid for iid in requested_ids if iid not in by_id]
        if missing:
            raise ValueError(f"台账中不存在指定 issue ID：{', '.join(missing)}")
        target_ids = requested_ids
    else:
        target_ids = [
            str(item.get("id") or "").strip()
            for item in raw_issues
            if isinstance(item, dict) and item.get("status") == "fixed" and str(item.get("id") or "").strip()
        ]
        if not target_ids:
            raise ValueError("verify 模式未指定 --issues，且台账中不存在 status='fixed' 的待复核条目。")

    objective_items: list[dict] = []
    for iid in target_ids:
        item = by_id[iid]
        raw_commit = str(item.get("commit") or "").strip()
        commit_hash = resolve_commit(repo_root, raw_commit, label=f"{iid}.commit") if raw_commit else ""
        # 严禁提取 fix_note 等开发方自述文本，仅抽取客观定位字段
        objective_items.append({
            "id": iid,
            "status": str(item.get("status") or ""),
            "file": str(item.get("file") or ""),
            "line": item.get("line", ""),
            "commit": commit_hash,
        })
    return tuple(objective_items)


def _resolve_out_dir(raw_out_dir: str | None) -> Path:
    if raw_out_dir:
        out_dir = Path(raw_out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir
    base_temp = DEFAULT_TEMP_ROOT if DEFAULT_TEMP_ROOT.is_dir() else Path(tempfile.gettempdir())
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = (base_temp / f"codex-review-{stamp}-{uuid.uuid4().hex[:6]}").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def parse_and_validate_args(argv: list[str] | None = None) -> ReviewConfig:
    parser = argparse.ArgumentParser(
        description="Riverfold（小家 / 历史名 AionsHome）Codex CLI 独立审阅执行器（禁止传入自由引导文本）"
    )
    parser.add_argument("--mode", required=True, choices=MODES, help="审阅模式：verify / audit / quick")
    parser.add_argument("--before-ref", default="", help="对比起始 git commit / ref")
    parser.add_argument("--after-ref", default="HEAD", help="待审目标 git commit / ref（默认 HEAD）")
    parser.add_argument("--ledger", default="", help="台账 JSON 路径（须在 reviews/*.issues.json）")
    parser.add_argument("--baseline-ref", default="", help="台账封存校验基线 commit / ref")
    parser.add_argument("--issues", nargs="+", default=None, help="verify 模式下待复核的 issue ID")
    parser.add_argument("--paths", nargs="+", default=None, help="可选：限定审阅文件范围（相对路径）")
    parser.add_argument("--update-ledger", action="store_true", help="允许 Codex 回写台账（默认只读）")
    parser.add_argument(
        "--model",
        default=os.environ.get("CODEX_REVIEW_MODEL", "gpt-6.2-sol"),
        help="Codex 模型名（默认 gpt-6.2-sol）",
    )
    parser.add_argument(
        "--effort",
        default=os.environ.get("CODEX_REVIEW_EFFORT", "high"),
        choices=EFFORTS,
        help="Codex 推理强度（默认 high）",
    )
    parser.add_argument("--timeout", type=int, default=1200, help="Codex 执行超时秒数（默认 1200）")
    parser.add_argument("--out-dir", default="", help="输出与复现脚本临时目录（默认位于 temp 下）")
    parser.add_argument("--dry-run", action="store_true", help="仅生成提示词与命令元数据，不执行 Codex")
    parser.add_argument("--repo-root", default="", help="仓库根目录（默认自动定位）")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve() if args.repo_root else SCRIPTS_DIR.parent
    if not (repo_root / ".git").exists():
        raise ValueError(f"--repo-root 不是 git 仓库：{repo_root}")

    if not MODEL_RE.match(args.model):
        raise ValueError(f"--model 格式非法：{args.model!r}")
    if args.timeout <= 0:
        raise ValueError(f"--timeout 必须大于 0：{args.timeout}")

    if args.mode == "quick":
        if args.ledger or args.issues or args.baseline_ref or args.update_ledger:
            raise ValueError("quick 模式为纯代码只读抽查，禁止传入 --ledger / --issues / --baseline-ref / --update-ledger")
    elif args.mode == "audit":
        if args.issues:
            raise ValueError("audit 模式不接受 --issues（该参数仅用于 verify 模式）")
        if args.update_ledger and not args.ledger:
            raise ValueError("audit 模式启用 --update-ledger 时必须同时指定 --ledger")
    elif args.mode == "verify":
        if not args.ledger:
            raise ValueError("verify 模式必须指定 --ledger")

    before_hash = resolve_commit(repo_root, args.before_ref, label="--before-ref") if args.before_ref else None
    after_hash = resolve_commit(repo_root, args.after_ref, label="--after-ref")
    baseline_hash = resolve_commit(repo_root, args.baseline_ref, label="--baseline-ref") if args.baseline_ref else None

    ledger_path: Path | None = None
    ledger_rel: str | None = None
    if args.ledger:
        ledger_path, ledger_rel = validate_ledger_path(
            repo_root,
            args.ledger,
            must_exist=(args.mode == "verify"),
        )

    requested_issues = validate_issue_ids(args.issues)
    scope_paths = tuple(validate_scope_paths(repo_root, args.paths))
    changed_files = _collect_changed_files(repo_root, before_hash, after_hash)

    issues: tuple[dict, ...] = ()
    if args.mode == "verify":
        assert ledger_path is not None
        issues = _load_objective_verify_issues(repo_root, ledger_path, requested_issues)

    out_dir = _resolve_out_dir(args.out_dir or None)
    verify_dir = (out_dir / "verify").resolve()
    verify_dir.mkdir(parents=True, exist_ok=True)

    return ReviewConfig(
        mode=args.mode,
        repo_root=repo_root,
        before_hash=before_hash,
        after_hash=after_hash,
        baseline_hash=baseline_hash,
        ledger_path=ledger_path,
        ledger_rel=ledger_rel,
        issues=issues,
        scope_paths=scope_paths,
        changed_files=changed_files,
        update_ledger=bool(args.update_ledger),
        model=args.model,
        effort=args.effort,
        timeout=args.timeout,
        out_dir=out_dir,
        verify_dir=verify_dir,
        dry_run=bool(args.dry_run),
    )


def _format_changed_files(changed_files: tuple[str, ...]) -> list[str]:
    if not changed_files:
        return ["- （无变更文件记录）"]
    shown = list(changed_files[:MAX_CHANGED_FILES_IN_PROMPT])
    lines = [f"- `{path}`" for path in shown]
    if len(changed_files) > MAX_CHANGED_FILES_IN_PROMPT:
        lines.append(f"- ……共 {len(changed_files)} 个文件，其余请直接用 git diff --name-only 查看")
    return lines


def build_prompt(cfg: ReviewConfig) -> str:
    """生成固定中性提示词；绝不夹带修复方主观说明或引导结论。"""
    repo_str = str(cfg.repo_root)
    verify_str = str(cfg.verify_dir)
    temp_root = str(cfg.out_dir.parent)
    py_exe = cfg.repo_root / ".venv" / "Scripts" / "python.exe"
    py_cmd = str(py_exe) if py_exe.is_file() else sys.executable

    lines: list[str] = [
        "你是独立审阅/复核方。你的职责是独立实测、挑错与证伪，不是替修复方背书；不得把修复方自述当成结论。",
        "",
        "## 先读前置与客观范围",
        f"1. 必读：`{repo_str}\\AGENTS.md`（工程约定与 Review 协作协议）与 `{repo_str}\\reviews\\BRIEF-TEMPLATE.md`。",
    ]
    if cfg.ledger_rel:
        lines.append(f"2. 目标台账：`{cfg.ledger_rel}`。")
    else:
        lines.append("2. 本次不关联台账，仅对给定 git 提交范围做独立只读代码审阅。")

    lines.extend([
        "",
        "### 客观提交信息",
        f"- 审阅模式：`{cfg.mode}`",
        f"- `after_commit`：`{cfg.after_hash}`",
    ])
    if cfg.before_hash:
        lines.append(f"- `before_commit`：`{cfg.before_hash}`")
    if cfg.baseline_hash:
        lines.append(f"- `baseline_ref`（台账封存校验基准）：`{cfg.baseline_hash}`")

    if cfg.issues:
        lines.append("- 待复核条目（仅列客观索引，不转述修复说明）：")
        for item in cfg.issues:
            commit_disp = item["commit"] or "(未记录)"
            lines.append(
                f"  - `{item['id']}` | status=`{item['status']}` | 位置=`{item['file']}:{item['line']}` | 修复提交=`{commit_disp}`"
            )

    if cfg.scope_paths:
        lines.append("- 指定重点文件路径：")
        lines.extend(f"  - `{p}`" for p in cfg.scope_paths)

    lines.append("- 提交区间变更文件清单：")
    lines.extend(_format_changed_files(cfg.changed_files))

    lines.extend([
        "",
        "## 取码与隔离红线（必须严格遵守）",
        f"1. 主工作区可能存在其他并行会话的未提交改动；**禁止把工作区当前文件当作已提交快照**。请使用 `git show <commit>:<path>` 把待对照源码提取到 `{verify_str}` 进行对比验证。",
        f"2. 复现脚本、输出日志与临时数据目录一律放在 `{verify_str}`。",
        f"3. 运行任何 Python 测试或脚本前，必须设置 `TEMP={temp_root}`、`TMP={temp_root}` 与 `AIONSHOME_DATA_DIR=<临时子目录>`；在任何 `aion-chat` 模块导入之前，脚本开头必须断言 `config.DATA_DIR`、`config.DB_PATH`、`database.DB_PATH` 均落在临时目录内。",
        "4. 严禁读取、修改或清理 `aion-chat/data/` 与真实生活日记目录（若涉及日记模块，必须用 `AIONSHOME_LIFE_DIARY_ROOT` 指向临时目录隔离）。",
        "5. 只跑相关增量测试，严禁跑全量测试（`run-tests.ps1 -Suite all`），也严禁修改仓库业务代码或测试代码；环境、依赖与被测代码未变的周边已通过测试直接采信、不重跑。",
    ])

    if cfg.mode == "verify":
        lines.extend([
            "6. 每条待复核 issue 仍须按真实运行路径做「修前失败 → 修后通过」或独立边界反例复现；仅通过静态阅读不得判为 `verified`。整改后复审聚焦原问题是否解决及是否引入新回归，除非发现明确新风险不扩大范围。同一根因下的新样例/边界/变体视为同一问题（不靠拆分或重编号重置整改轮次）；经两轮整改仍未通过时标明建议升级用户裁决（含原因与降级/接受现状/撤销等选项），不推进无限整改循环。",
        ])

    lines.extend([
        "",
        "## 核心复审原则（细则见 `reviews/BRIEF-TEMPLATE.md`）",
        "- **需求与入口贯通**：核查是否满足原始需求、接入真实运行入口（前后端/跨端、异常路径、历史数据）与实际使用体验。",
        "- **架构质量与胶水代码**：检查是否从根因解决，是否新增无必要包装层/适配器/平行实现/反复转换/漏改同类路径或冗余兼容负担；合理的外部适配与必要过渡不机械消除。",
        "- **成本与必要性**：识别过度工程化或可由 Agent 直接处理的低频管理功能；复审提出的整改建议本身也须评估成本收益。",
        "- **测试有效性**：警惕恒真断言、只查字符串/Mock 自洽、放宽断言或扩大豁免掩盖问题；区分新增回归、历史遗留、环境问题与偶发失败。",
    ])

    lines.extend(["", "## 允许与禁止的文件操作"])
    if cfg.mode == "verify" and cfg.update_ledger:
        assert cfg.ledger_rel is not None
        lines.extend([
            f"- 仅允许修改台账 `{cfg.ledger_rel}` 中上述目标条目的 `status`（实测通过且无新回归则推 `verified`，否则退回或保持 `open` 并写明文件:行号与复现场景）、`evidence`（`verification` / 非空 `cmd` / 非空 `result`）与 `fix_note` 末尾追加独立复核结论及复现命令。",
            "- 严禁修改其余条目、严禁修改锁定字段（`title` / `severity` / `file` / `line` / `trigger` / `impact` / `found_by` / `fix_hint`）、`_locked_snapshot` 或 `locked_digest`，严禁调用 `seal`。",
            "- 严禁修改仓库内任何业务代码、测试代码或其他文件。",
            "- **不要执行 `git add`、`git commit`、`git checkout` 或 `git reset`**（外部执行器会统一校验并由人工/主控决定提交）。",
            "- 修改台账后请自行运行校验：",
            f"  - `{py_cmd} scripts\\review_ledger.py --ledger {cfg.ledger_rel} check"
            + (f" --baseline-ref {cfg.baseline_hash}" if cfg.baseline_hash else "")
            + "`",
            f"  - `{py_cmd} scripts\\guard-check.py --paths {cfg.ledger_rel}`",
        ])
    elif cfg.mode == "audit" and cfg.update_ledger:
        assert cfg.ledger_rel is not None
        lines.extend([
            f"- 仅允许新增或更新目标台账 `{cfg.ledger_rel}`，按 `AH-YYYYMMDD-NN` 登记独立复现出的真实问题并附复现脚本命令；不要为凑数登记无依据条目。",
            f"- 登记完成后运行 `{py_cmd} scripts\\review_ledger.py --ledger {cfg.ledger_rel} seal` 与 `check`，并运行 `{py_cmd} scripts\\guard-check.py --paths {cfg.ledger_rel}`。",
            "- 严禁修改仓库内任何业务代码、测试代码或其他文件。",
            "- **不要执行 `git add`、`git commit`、`git checkout` 或 `git reset`**。",
        ])
    else:
        lines.extend([
            "- **严格只读模式**：禁止修改仓库内任何文件（包括台账、业务代码、测试、文档与脚本），禁止运行任何会改动 git 状态的命令。",
        ])

    lines.extend([
        "",
        "## 输出要求（中文）",
        "- 先给交付裁决与关键证据；问题按四档分级：`阻断交付` / `建议本次修复` / `可以延后` / `接受现状`（结合触发条件、概率、影响、恢复难度与修复成本）。",
        "- 逐条给出明确裁定（`verified` / `open` 或按【档位】【文件:行号】【触发条件】【实际影响】【建议修法】列出问题），区分已验证事实、静态发现、合理推断及直接采信的既有可信证据，并附实际运行的命令/结果。",
        "- 明确列出离线无法覆盖的范围（如真机、真实外部模型/网络、人工交互等）。",
        "- 允许结论为无重大问题、可直接交付；禁止为凑数量刻意挑刺或追加优化。若未发现真问题，明确写明并列出实际验证过的关键路径。",
    ])
    return "\n".join(lines) + "\n"


def capture_workspace_snapshot(repo_root: Path) -> dict[str, str]:
    """抓取当前工作区所有未提交/未跟踪路径的内容指纹（用于检测越权修改）。"""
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
        paths_to_record = [_norm_rel(rel_raw)]
        if "R" in xy or "C" in xy:
            idx += 1
            if idx < len(tokens) and tokens[idx]:
                paths_to_record.append(_norm_rel(tokens[idx].decode("utf-8", errors="replace")))

        for rel in paths_to_record:
            full_path = repo_root / rel
            if full_path.is_file():
                snapshot[_path_key(rel)] = f"{xy}:FILE:{_sha256_file(full_path)}"
            elif full_path.is_dir():
                snapshot[_path_key(rel)] = f"{xy}:DIR"
            else:
                snapshot[_path_key(rel)] = f"{xy}:MISSING"
        idx += 1
    return snapshot


def detect_changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    all_keys = sorted(set(before.keys()) | set(after.keys()))
    return [key for key in all_keys if before.get(key) != after.get(key)]


def _resolve_codex_binary() -> str:
    override = os.environ.get("CODEX_BIN", "").strip()
    if override:
        override_path = Path(override)
        if override_path.is_file():
            return str(override_path)
        found = shutil.which(override)
        if found:
            return found
        raise FileNotFoundError(f"CODEX_BIN 指向的可执行文件不存在：{override}")

    for name in ("codex", "codex.cmd", "codex.exe"):
        found = shutil.which(name)
        if found:
            return found
    raise FileNotFoundError("在 PATH 中找不到 codex / codex.cmd。")


def _resolve_repo_python(repo_root: Path) -> str:
    venv_py = repo_root / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def _resolve_helper_script(repo_root: Path, script_name: str) -> Path:
    repo_script = repo_root / "scripts" / script_name
    if repo_script.is_file():
        return repo_script
    return SCRIPTS_DIR / script_name


def _run_tool_step(cmd: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 120) -> dict:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def build_codex_command(cfg: ReviewConfig, codex_bin: str, output_file: Path) -> list[str]:
    sandbox = "workspace-write" if cfg.update_ledger else "read-only"
    add_dir = cfg.out_dir.parent if cfg.out_dir.parent == DEFAULT_TEMP_ROOT else cfg.out_dir
    return [
        codex_bin,
        "exec",
        "-m",
        cfg.model,
        "-c",
        f'model_reasoning_effort="{cfg.effort}"',
        "-s",
        sandbox,
        "-C",
        str(cfg.repo_root),
        "--add-dir",
        str(add_dir),
        "-o",
        str(output_file),
        "-",
    ]


def run_review(cfg: ReviewConfig) -> int:
    prompt_text = build_prompt(cfg)
    prompt_file = cfg.out_dir / "prompt.md"
    output_file = cfg.out_dir / "codex-output.md"
    log_file = cfg.out_dir / "codex-runner.log"
    meta_file = cfg.out_dir / "meta.json"
    summary_file = cfg.out_dir / "summary.json"

    prompt_file.write_text(prompt_text, encoding="utf-8")
    prompt_sha256 = _sha256_bytes(prompt_text.encode("utf-8"))

    try:
        codex_bin = _resolve_codex_binary()
    except FileNotFoundError as exc:
        if not cfg.dry_run:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        codex_bin = "codex"

    codex_cmd = build_codex_command(cfg, codex_bin, output_file)
    meta_payload = {
        "mode": cfg.mode,
        "repo_root": str(cfg.repo_root),
        "before_hash": cfg.before_hash,
        "after_hash": cfg.after_hash,
        "baseline_hash": cfg.baseline_hash,
        "ledger_rel": cfg.ledger_rel,
        "issues": [item["id"] for item in cfg.issues],
        "scope_paths": list(cfg.scope_paths),
        "update_ledger": cfg.update_ledger,
        "model": cfg.model,
        "effort": cfg.effort,
        "prompt_file": str(prompt_file),
        "prompt_sha256": prompt_sha256,
        "output_file": str(output_file),
        "verify_dir": str(cfg.verify_dir),
        "codex_cmd": codex_cmd,
    }
    meta_file.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if cfg.dry_run:
        print(f"[DRY-RUN] mode={cfg.mode} model={cfg.model} effort={cfg.effort} update_ledger={cfg.update_ledger}")
        print(f"[DRY-RUN] prompt_file={prompt_file} (sha256={prompt_sha256[:12]})")
        print(f"[DRY-RUN] codex_cmd={' '.join(codex_cmd)}")
        print("===== PROMPT PREVIEW =====")
        print(prompt_text, end="" if prompt_text.endswith("\n") else "\n")
        print("===== PROMPT PREVIEW END =====")
        return 0

    before_snap = capture_workspace_snapshot(cfg.repo_root)

    child_env = os.environ.copy()
    temp_root = str(cfg.out_dir.parent if cfg.out_dir.parent == DEFAULT_TEMP_ROOT else cfg.out_dir)
    child_env["TEMP"] = temp_root
    child_env["TMP"] = temp_root
    child_env["PYTHONUTF8"] = "1"

    timed_out = False
    try:
        proc = subprocess.run(
            codex_cmd,
            cwd=str(cfg.repo_root),
            env=child_env,
            input=prompt_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=cfg.timeout,
            check=False,
        )
        codex_rc = proc.returncode
        log_content = f"--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n"
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        codex_rc = 124
        out_s = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
        err_s = (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
        log_content = f"--- TIMEOUT ({cfg.timeout}s) ---\n{out_s}\n--- STDERR ---\n{err_s}\n"

    log_file.write_text(log_content, encoding="utf-8")

    after_snap = capture_workspace_snapshot(cfg.repo_root)
    changed_paths = detect_changed_paths(before_snap, after_snap)
    allowed_set = {_path_key(cfg.ledger_rel)} if (cfg.update_ledger and cfg.ledger_rel) else set()
    scope_violations = [p for p in changed_paths if p not in allowed_set]

    ledger_check_res: dict | None = None
    ledger_stats_res: dict | None = None
    guard_res: dict | None = None

    if cfg.ledger_path and cfg.ledger_rel and cfg.ledger_path.is_file():
        py_bin = _resolve_repo_python(cfg.repo_root)
        ledger_script = _resolve_helper_script(cfg.repo_root, "review_ledger.py")
        guard_script = _resolve_helper_script(cfg.repo_root, "guard-check.py")

        check_cmd = [py_bin, str(ledger_script), "--ledger", str(cfg.ledger_path), "check"]
        if cfg.baseline_hash:
            check_cmd.extend(["--baseline-ref", cfg.baseline_hash])
        ledger_check_res = _run_tool_step(check_cmd, cwd=cfg.repo_root, env=child_env)
        ledger_stats_res = _run_tool_step(
            [py_bin, str(ledger_script), "--ledger", str(cfg.ledger_path), "stats"],
            cwd=cfg.repo_root,
            env=child_env,
        )
        guard_res = _run_tool_step(
            [py_bin, str(guard_script), "--repo-root", str(cfg.repo_root), "--paths", cfg.ledger_rel],
            cwd=cfg.repo_root,
            env=child_env,
        )
    elif cfg.update_ledger and cfg.ledger_path and not cfg.ledger_path.is_file():
        ledger_check_res = {
            "cmd": [],
            "returncode": 1,
            "stdout": "",
            "stderr": f"未生成目标台账文件：{cfg.ledger_rel}",
        }

    output_text = ""
    output_sha256 = ""
    if output_file.is_file():
        raw_out = output_file.read_bytes()
        output_text = raw_out.decode("utf-8", errors="replace")
        output_sha256 = _sha256_bytes(raw_out)

    passed = (
        not timed_out
        and codex_rc == 0
        and bool(output_text.strip())
        and not scope_violations
        and (ledger_check_res is None or ledger_check_res["returncode"] == 0)
        and (guard_res is None or guard_res["returncode"] == 0)
    )

    summary = {
        "passed": passed,
        "timed_out": timed_out,
        "codex_returncode": codex_rc,
        "model": cfg.model,
        "effort": cfg.effort,
        "mode": cfg.mode,
        "update_ledger": cfg.update_ledger,
        "ledger_rel": cfg.ledger_rel,
        "prompt_file": str(prompt_file),
        "prompt_sha256": prompt_sha256,
        "output_file": str(output_file),
        "output_sha256": output_sha256,
        "log_file": str(log_file),
        "changed_paths": changed_paths,
        "scope_violations": scope_violations,
        "ledger_check": ledger_check_res,
        "ledger_stats": ledger_stats_res,
        "guard_check": guard_res,
    }
    summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[codex-review] status={'PASS' if passed else 'FAIL'} mode={cfg.mode} model={cfg.model} effort={cfg.effort}")
    print(f"[codex-review] codex_rc={codex_rc} timed_out={timed_out}")
    print(f"[codex-review] prompt={prompt_file}")
    print(f"[codex-review] output={output_file}")
    print(f"[codex-review] summary={summary_file}")
    if changed_paths:
        print(f"[codex-review] changed_paths={changed_paths}")
    if scope_violations:
        print(f"[codex-review] SCOPE_VIOLATION={scope_violations}", file=sys.stderr)
    if ledger_check_res is not None:
        print(f"[codex-review] review_ledger.check rc={ledger_check_res['returncode']}: {(ledger_check_res['stdout'] or ledger_check_res['stderr']).strip()}")
    if ledger_stats_res is not None and ledger_stats_res["stdout"].strip():
        print(ledger_stats_res["stdout"].strip())
    if guard_res is not None:
        print(f"[codex-review] guard-check rc={guard_res['returncode']}: {(guard_res['stdout'] or guard_res['stderr']).strip()}")

    if output_text.strip():
        print("===== CODEX 原始结论（原文照录，严禁删改/粉饰） =====")
        print(output_text, end="" if output_text.endswith("\n") else "\n")
        print(f"===== CODEX 原始结论结束（SHA-256: {output_sha256}） =====")
    else:
        print("[codex-review] 错误：Codex 未生成有效的 codex-output.md 结论。", file=sys.stderr)

    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    try:
        cfg = parse_and_validate_args(argv)
    except ValueError as exc:
        print(f"参数或范围校验失败：{exc}", file=sys.stderr)
        return 2
    return run_review(cfg)


if __name__ == "__main__":
    raise SystemExit(main())
