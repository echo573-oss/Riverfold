#!/usr/bin/env python
"""AionsHome 提交前机械质检脚本。

把 AGENTS.md 里反复强调、容易靠人工漏看的工程红线沉淀为自动检查：
1. forbidden_paths: 拦截 data/ 真实数据、附件缓存、备份目录、凭据、根目录临时脚本
2. static_version_sync: 核对改动到的 static/*.js|css 引用处 ?v= 版本号，以及 html 的失效引用
3. ctx_transcript_guard: 阻止在 context_builder.py 之外构造 CTX_TRANSCRIPT 或混用 _timeline_sender
4. bare_sqlite_db_path: 阻止新增裸连 sqlite3.connect(DB_PATH / LOG_DB_PATH)
5. system_logs_slice_markers: 守住 test_system_logs.js 依赖的 chat.js / chatroom.js 切片边界
6. private_info_leak: 拦截 CGNAT IP、API 密钥字面量、硬编码本机私人路径

存量历史问题可登记在 scripts/guard-baseline.json（欠账只许减少），新代码零容忍。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE_REL = "scripts/guard-baseline.json"

ALLOWED_DATA_PATHS = {
    "aion-chat/data/intimacy_play_pool.json",
}

ROOT_SCRATCH_RE = re.compile(r"^_[A-Za-z0-9_.-]+\.(?:py|b64|zip|ps1|tmp|log)$")
ENV_SECRET_RE = re.compile(r"(?:^|/)\.env(?:\.[^/]+)?$")
KEY_FILE_RE = re.compile(r"\.(?:pem|key|p12)$", re.IGNORECASE)

CTX_MESSAGE_CONSTRUCT_RE = re.compile(r"\bcontext_message\s*\(\s*CTX_TRANSCRIPT\b")
CTX_DICT_KEY_RE = re.compile(r"""["']_ctx["']\s*:\s*CTX_TRANSCRIPT\b""")
CTX_WORD_RE = re.compile(r"\bCTX_TRANSCRIPT\b")
CTX_READ_COMPARE_RE = re.compile(r"(?:==|!=)\s*CTX_TRANSCRIPT\b|\bCTX_TRANSCRIPT\s*(?:==|!=)")
TIMELINE_SENDER_WRITE_RE = re.compile(
    r"""(?:["']_timeline_sender["']\s*:|\[["']_timeline_sender["']\]\s*=)"""
)

BARE_SQLITE_RE = re.compile(r"""\bsqlite3\.connect\s*\([^)]*\b(?:DB_PATH|LOG_DB_PATH)\b""")

IPV4_RE = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
API_KEY_PATTERNS = (
    ("openai-like-key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("openai-scoped-key", re.compile(r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}")),
    ("github-pat", re.compile(r"\b(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]{30,}")),
    ("google-api-key", re.compile(r"\bAIzaSy[A-Za-z0-9_-]{30,}\b")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("private-key-header", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
)
PRIVATE_USER_PATH_RE = re.compile(
    r"""[A-Za-z]:\\+Users\\+([^\\\s"'`<>]+)\\+""",
    re.IGNORECASE,
)
OBVAULT_PATH_RE = re.compile(r"""[Dd]:\\+obvault\b""")
PLACEHOLDER_USER_NAMES = {"<user>", "user", "yourname", "username", "example", "demo", "xxx"}

SYSTEM_LOGS_MARKERS = {
    "aion-chat/static/chat.js": (
        "// ── 系统日志 ──",
        "// ── 星标消息 ──",
    ),
    "aion-chat/static/chatroom.js": (
        "function crHandleDebug(",
        "async function fetchChatroomModels()",
    ),
}

SKIP_TEXT_PREFIXES = (
    "vendor/",
    ".venv/",
    ".git/",
    "public/",
    "aion-chat/_ondemand_tts_backup/",
    ".codex-attachments/",
)
TEXT_EXTENSIONS = {
    ".py", ".js", ".css", ".html", ".md", ".txt", ".json", ".jsonl",
    ".ps1", ".bat", ".cmd", ".yml", ".yaml", ".toml", ".ini", ".cfg",
    ".java", ".kt", ".xml", ".properties", ".gradle",
}


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str
    fix_hint: str
    fingerprint: str | None = None  # 非 None 表示允许登记到基线欠账

    def format_line(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line > 0 else self.path
        return f"[{self.rule}] {loc} — {self.message} | 修法：{self.fix_hint}"


def _norm_rel(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _run_git(repo_root: Path, args: list[str], *, strict: bool = False) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if strict:
            raise RuntimeError(f"git 命令执行失败（git {' '.join(args)}）：{exc}") from exc
        return []
    if proc.returncode != 0:
        if strict:
            detail = (proc.stderr or proc.stdout).strip()
            raise RuntimeError(f"git 命令返回非零（{proc.returncode}）：git {' '.join(args)} — {detail}")
        return []
    return [_norm_rel(line.strip()) for line in proc.stdout.splitlines() if line.strip()]


def _is_test_file(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return (
        "/test/" in f"/{rel}"
        or "/tests/" in f"/{rel}"
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith("_test.js")
    )


def decode_source_text(raw: bytes) -> str | None:
    """统一解码工作区文本与暂存 blob；先识别 BOM，再跳过带 NUL 的非文本。"""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if b"\x00" in raw:
        return None
    return raw.decode("utf-8", errors="replace")


def _read_text(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    return decode_source_text(raw)


def _load_bump_module(bump_script: Path):
    spec = importlib.util.spec_from_file_location("_aionshome_bump_static", bump_script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载静态版本号脚本：{bump_script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check_forbidden_paths(targets: Iterable[str]) -> list[Violation]:
    violations: list[Violation] = []
    for rel in targets:
        low = rel.lower()
        if low.startswith("aion-chat/data/"):
            if low in ALLOWED_DATA_PATHS or low.endswith("/.gitkeep"):
                continue
            violations.append(Violation(
                rule="forbidden_paths",
                path=rel,
                line=0,
                message="禁止提交 aion-chat/data/ 下的真实聊天/记忆/照片/库文件",
                fix_hint="从暂存区移除（git reset HEAD <路径>），实验请放到临时目录",
            ))
            continue

        if low.startswith(".codex-attachments/"):
            violations.append(Violation(
                rule="forbidden_paths",
                path=rel,
                line=0,
                message="禁止提交附件缓存目录 .codex-attachments/",
                fix_hint="从暂存区移除并保持 .gitignore 忽略",
            ))
            continue

        if low.startswith("aion-chat/_ondemand_tts_backup/"):
            violations.append(Violation(
                rule="forbidden_paths",
                path=rel,
                line=0,
                message="禁止修改或提交旧版备份目录 aion-chat/_ondemand_tts_backup/",
                fix_hint="恢复或移除该路径改动，改现行代码即可",
            ))
            continue

        if ENV_SECRET_RE.search(low) and not low.endswith(".env.example"):
            violations.append(Violation(
                rule="forbidden_paths",
                path=rel,
                line=0,
                message="禁止提交 .env 环境配置或凭据文件",
                fix_hint="从暂存区移除，仅保留 .env.example 模板",
            ))
            continue

        if KEY_FILE_RE.search(low):
            violations.append(Violation(
                rule="forbidden_paths",
                path=rel,
                line=0,
                message="禁止提交私钥或证书文件",
                fix_hint="从暂存区移除并通过本机私有路径加载",
            ))
            continue

        if "/" not in low and ROOT_SCRATCH_RE.match(low):
            violations.append(Violation(
                rule="forbidden_paths",
                path=rel,
                line=0,
                message="禁止把根目录一次性排查/补丁残留文件提交进 git",
                fix_hint="移除暂存，临时脚本请放到系统/项目外临时目录",
            ))
    return violations


def check_ctx_transcript(repo_root: Path, targets: Iterable[str]) -> list[Violation]:
    violations: list[Violation] = []
    for rel in targets:
        if not rel.endswith(".py") or rel == "scripts/guard-check.py" or _is_test_file(rel):
            continue
        text = _read_text(repo_root / rel)
        if text is None:
            continue
        lines = text.splitlines()
        if rel != "aion-chat/context_builder.py":
            for idx, line in enumerate(lines, start=1):
                stripped = line.lstrip()
                if stripped.startswith("#"):
                    continue
                if CTX_MESSAGE_CONSTRUCT_RE.search(line) or CTX_DICT_KEY_RE.search(line):
                    violations.append(Violation(
                        rule="ctx_transcript_guard",
                        path=rel,
                        line=idx,
                        message="禁止在 context_builder.py 之外构造 CTX_TRANSCRIPT 消息",
                        fix_hint="历史消息只写 _timeline_sender，读法说明统一由 context_builder.py 构造",
                    ))
        for idx, line in enumerate(lines, start=1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            if not CTX_WORD_RE.search(line) or CTX_READ_COMPARE_RE.search(line):
                continue
            if "context_message(" not in line and "_ctx" not in line:
                continue
            window_start = max(0, idx - 3)
            window_end = min(len(lines), idx + 2)
            window_text = "\n".join(lines[window_start:window_end])
            if TIMELINE_SENDER_WRITE_RE.search(window_text):
                violations.append(Violation(
                    rule="ctx_transcript_guard",
                    path=rel,
                    line=idx,
                    message="同一上下文块内禁止同时设置 CTX_TRANSCRIPT 与 _timeline_sender",
                    fix_hint="历史消息只写 _timeline_sender，绝不设置 _ctx=CTX_TRANSCRIPT",
                ))
    return violations


_PRIVATE_SQL = re.compile(r"\b(?:(?:insert(?:\s+or\s+\w+)?|replace)\s+into|update|delete\s+from)\s+[\x60\"\[]?messages\b", re.I)
_ROOM_INSERT = re.compile(r"\b(?:insert(?:\s+or\s+\w+)?|replace)\s+into\s+[\x60\"\[]?chatroom_messages\b", re.I)
# 写聊天室前必须先在同一函数里核对房间；生活功能的 require_life_room 内含 check_room，同样算数。
# 存储边界 room_messages 只管写入与补读登记，核对由调用方做：调用 insert_room_message 与直接写 SQL 同一要求。
_ROOM_CHECKS = ("scenes.check_room", "resident_scenes.check_room",
                "scenes.require_life_room", "resident_scenes.require_life_room")
_ROOM_STORE = "aion-chat/room_messages.py"
_MEMORY_SQL = re.compile(r"\b(?:from|join|into|update)\s+[\x60\"\[]?(?:chatroom_)?memories\b", re.I)
# 房间成对列（aion_model 等）在成员表接管后冻结：运行时 SQL 不得再读写它们，只有迁移模块例外。
_ROOM_SLOT_SQL = re.compile(r"\b(?:select|insert|update|set)\b[\s\S]*\b(?:aion|connor)_(?:model|persona)\b", re.I)
_ID_FIELD = re.compile(r"(?:^|[._])(actor|who|resident|sender|speaker|author|owner|ai_name|display_name)(?:_id)?$")


def check_resident_boundaries(repo_root: Path, targets: Iterable[str]) -> list[Violation]:
    """按函数、表达式及相同写法的出现序号记债，不按命中总数抵扣。"""
    issues = []
    for rel in targets:
        if (not rel.startswith("aion-chat/") or not rel.endswith(".py") or _is_test_file(rel)
                or rel == "aion-chat/residents.py"):
            continue
        source = _read_text(repo_root / rel)
        if not source:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            issues.append(Violation("resident_boundary", rel, exc.lineno or 0, "无法检查居民边界", "修复语法"))
            continue
        seen = {}
        scopes = {tree: ""}
        # 只认当前函数显式等待的房间校验，嵌套函数或写入后的检查不能抵扣。
        room_checks = {}
        for node in ast.walk(tree):
            scope = scopes[node]
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                scope += "." + node.name
            for child in ast.iter_child_nodes(node):
                scopes[child] = scope
            if (isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
                    and ast.unparse(node.value.func) in _ROOM_CHECKS):
                room_checks[scope] = min(room_checks.get(scope, node.lineno), node.lineno)
            reason = ""
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _PRIVATE_SQL.search(node.value) and rel != "aion-chat/private_messages.py":
                    reason = "private_write"
                elif (_ROOM_INSERT.search(node.value) and rel != _ROOM_STORE
                      and room_checks.get(scope, node.lineno) >= node.lineno):
                    reason = "room_write"
                elif _MEMORY_SQL.search(node.value) and rel != "aion-chat/memory_store.py":
                    reason = "memory_sql"
                elif ("chatroom_rooms" in node.value and _ROOM_SLOT_SQL.search(node.value)
                      and rel != "aion-chat/scene_migration.py"):
                    reason = "room_slot_sql"
            elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                if {"aion", "connor"} <= {v.value for v in node.elts if isinstance(v, ast.Constant)}:
                    reason = "member_list"
            elif isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
                labels = {v.value for v in operands if isinstance(v, ast.Constant) and isinstance(v.value, str)}
                if labels & {"aion", "connor", "connor_1v1"} or (
                    labels - {"user", "system", "assistant", ""} and
                    any(_ID_FIELD.search(ast.unparse(v)) for v in operands)
                ):
                    reason = "identity_branch"
            elif isinstance(node, (ast.IfExp, ast.BoolOp)):
                values = [node.body, node.orelse] if isinstance(node, ast.IfExp) else node.values
                if any(isinstance(v, ast.Constant) and v.value in ("aion", "connor") for v in values):
                    reason = "identity_default"
            elif isinstance(node, ast.Call):
                func = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if func == "insert_room_message" and room_checks.get(scope, node.lineno) >= node.lineno:
                    reason = "room_write"
                if func in ("mark_covered", "covered_message_ids", "filter_uncovered_messages"):
                    args = node.args[1:2] + [kw.value for kw in node.keywords if kw.arg == "owner_id"]
                    if any(isinstance(v, ast.Constant) for v in args):
                        reason = "coverage_owner"
                if func == "get" and len(node.args) == 2 and isinstance(node.args[1], ast.Constant):
                    if node.args[1].value in ("aion", "connor"):
                        reason = "identity_default"
            if reason:
                digest = hashlib.sha256((scope + ast.dump(node)).encode()).hexdigest()[:16]
                key = f"resident::{reason}::{rel}::{digest}"
                seen[key] = seen.get(key, 0) + 1
                issues.append(Violation("resident_boundary", rel, node.lineno, reason,
                                        "使用居民与场景适配、记忆作用域或已有私聊事务写口",
                                        f"{key}:{seen[key]}"))
    return issues


_PRIVATE_MESSAGE_EVENTS = ("msg_created", "msg_updated", "msg_deleted")
_ROOM_MESSAGE_EVENTS = ("chatroom_msg_created", "chatroom_msg_updated", "chatroom_msg_deleted")


def check_private_broadcast(repo_root: Path, targets: Iterable[str]) -> list[Violation]:
    """拦截私聊事件裸发（含 web_cards 原来的条件别名）；运行时仍校验实际游标。"""
    return _bare_message_broadcasts(repo_root, targets, "private_broadcast", _PRIVATE_MESSAGE_EVENTS,
                                    "私聊消息广播未携带事务游标")


def check_room_broadcast(repo_root: Path, targets: Iterable[str]) -> list[Violation]:
    """聊天室消息同样只广播写事务里登记过的事件（room_messages）；存量写口显式走 broadcast_after_commit。"""
    return _bare_message_broadcasts(repo_root, targets, "room_broadcast", _ROOM_MESSAGE_EVENTS,
                                    "聊天室消息广播未携带事务游标")


def _bare_message_broadcasts(repo_root: Path, targets: Iterable[str], rule: str, kinds: tuple[str, ...],
                             message: str) -> list[Violation]:
    issues = []
    for rel in targets:
        if not rel.startswith("aion-chat/") or not rel.endswith(".py") or _is_test_file(rel):
            continue
        text = _read_text(repo_root / rel)
        if not text or "broadcast" not in text or "msg_" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            issues.append(Violation(rule, rel, exc.lineno or 0, "无法检查广播路径", "修复 Python 语法"))
            continue
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            values = {n.targets[0].id: n.value for n in ast.walk(fn)
                      if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
            for call in ast.walk(fn):
                if not isinstance(call, ast.Call) or not call.args:
                    continue
                name = getattr(call.func, "attr", None) or getattr(call.func, "id", None)
                if name not in ("broadcast", "_broadcast", "broadcast_synced"):
                    continue
                if name == "broadcast_synced" and (len(call.args) != 2 or any(k.arg == "seq" for k in call.keywords)):
                    continue
                event = call.args[1 if name == "broadcast_synced" else 0]
                if isinstance(event, ast.Name):
                    event = values.get(event.id)
                if not isinstance(event, ast.Dict):
                    continue
                fields = {k.value: v for k, v in zip(event.keys, event.values) if isinstance(k, ast.Constant)}
                kind = fields.get("type")
                if isinstance(kind, ast.Name):
                    kind = values.get(kind.id)
                if not kind or "sync_seq" in fields:
                    continue
                if any(isinstance(n, ast.Constant) and n.value in kinds for n in ast.walk(kind)):
                    issues.append(Violation(rule, rel, call.lineno, message,
                                            "在写事务中生成事件，提交后广播返回值"))
    return issues


def check_bare_sqlite(repo_root: Path, targets: Iterable[str]) -> list[Violation]:
    violations: list[Violation] = []
    for rel in targets:
        if not rel.endswith(".py") or rel == "scripts/guard-check.py":
            continue
        text = _read_text(repo_root / rel)
        if text is None:
            continue
        for idx, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if "guard: allow-bare-sqlite" in stripped or "?mode=ro" in stripped:
                continue
            if BARE_SQLITE_RE.search(stripped):
                norm = " ".join(stripped.split())
                violations.append(Violation(
                    rule="bare_sqlite_db_path",
                    path=rel,
                    line=idx,
                    message="检测到直接 sqlite3.connect(DB_PATH/LOG_DB_PATH)",
                    fix_hint=(
                        "改走 await init_db() 与 database.get_db()；"
                        "若确为独立库/只读场景请加 # guard: allow-bare-sqlite"
                    ),
                    fingerprint=f"bare_sqlite_db_path::{rel}::{norm}",
                ))
    return violations


def check_system_logs_markers(repo_root: Path, targets: Iterable[str]) -> list[Violation]:
    violations: list[Violation] = []
    target_set = set(targets)
    for rel, (start_marker, end_marker) in SYSTEM_LOGS_MARKERS.items():
        if rel not in target_set:
            continue
        file_path = repo_root / rel
        if not file_path.is_file():
            continue
        text = _read_text(file_path)
        if text is None:
            continue
        pos_start = text.find(start_marker)
        pos_end = text.find(end_marker)
        if pos_start == -1 or pos_end == -1 or pos_start >= pos_end:
            violations.append(Violation(
                rule="system_logs_slice_markers",
                path=rel,
                line=1,
                message=(
                    f"test_system_logs.js 依赖的切片标记缺失或顺序错乱："
                    f"{start_marker!r} .. {end_marker!r}"
                ),
                fix_hint="保留两个边界标记及先后顺序，勿删除或调换位置",
            ))
    return violations


def _opaque_fp(kind: str, rel: str, secret_value: str) -> str:
    """对私人路径/IP/凭据生成不可逆摘要指纹，避免基线文件反向泄露敏感内容。"""
    digest = hashlib.sha256(f"{kind}:{rel}:{secret_value}".encode("utf-8")).hexdigest()[:12]
    return f"private_info_leak::{kind}::{rel}::{digest}"


def check_private_info(repo_root: Path, targets: Iterable[str]) -> list[Violation]:
    violations: list[Violation] = []
    skip_exact = {
        "scripts/sanitize-network-endpoints.ps1",
        "scripts/guard-check.py",
        "scripts/guard-baseline.json",
    }
    for rel in targets:
        if rel in skip_exact or _is_test_file(rel):
            continue
        if any(rel.startswith(prefix) for prefix in SKIP_TEXT_PREFIXES):
            continue
        ext = Path(rel).suffix.lower()
        if ext not in TEXT_EXTENSIONS:
            continue
        text = _read_text(repo_root / rel)
        if text is None:
            continue
        lines = text.splitlines()
        for idx, line in enumerate(lines, start=1):
            for match in IPV4_RE.finditer(line):
                ip = match.group(0)
                parts = [int(p) for p in ip.split(".")]
                if any(p > 255 for p in parts):
                    continue
                if parts[0] == 100 and 64 <= parts[1] <= 127:
                    if ip == "100.64.0.1":
                        continue
                    if ip == "100.64.0.0" and line[match.start():].startswith("100.64.0.0/10"):
                        continue
                    violations.append(Violation(
                        rule="private_info_leak",
                        path=rel,
                        line=idx,
                        message=f"疑似内网/组网地址 {ip}",
                        fix_hint="改放环境变量或 data/ 下不入库的本地配置文件",
                        fingerprint=_opaque_fp("ip", rel, ip),
                    ))

            for key_kind, pattern in API_KEY_PATTERNS:
                for match in pattern.finditer(line):
                    raw_key = match.group(0)
                    redacted = raw_key[:6] + "***"
                    violations.append(Violation(
                        rule="private_info_leak",
                        path=rel,
                        line=idx,
                        message=f"疑似硬编码凭据（{key_kind}: {redacted}）",
                        fix_hint="从环境变量或本机未跟踪配置读取，严禁明文写入仓库",
                        fingerprint=_opaque_fp(key_kind, rel, raw_key),
                    ))

            allow_local_path_doc = (
                rel == "AGENTS.md"
                or rel.startswith("docs/")
                or rel == "aion-chat/life_diary.py"
            )
            if not allow_local_path_doc:
                for match in PRIVATE_USER_PATH_RE.finditer(line):
                    user_seg = match.group(1).strip().lower()
                    if user_seg in PLACEHOLDER_USER_NAMES:
                        continue
                    violations.append(Violation(
                        rule="private_info_leak",
                        path=rel,
                        line=idx,
                        message=f"疑似硬编码本机私人用户路径（Users\\{match.group(1)}）",
                        fix_hint="改用环境变量、配置项或相对路径",
                        fingerprint=_opaque_fp("user_path", rel, user_seg),
                    ))
                if OBVAULT_PATH_RE.search(line):
                    violations.append(Violation(
                        rule="private_info_leak",
                        path=rel,
                        line=idx,
                        message="疑似硬编码本机私人日记目录 D:\\obvault",
                        fix_hint="请通过配置或 AIONSHOME_LIFE_DIARY_ROOT 读取，勿硬编码",
                        fingerprint=_opaque_fp("obvault", rel, "obvault"),
                    ))
    return violations


def check_static_versions(
    repo_root: Path,
    targets: Iterable[str],
    *,
    all_mode: bool,
) -> list[Violation]:
    target_list = list(targets)
    static_targets = [
        rel for rel in target_list
        if rel.startswith("aion-chat/static/") and rel.endswith((".js", ".css", ".html"))
    ]
    if not static_targets:
        return []

    bump_script = repo_root / "scripts" / "bump-static-versions.py"
    if not bump_script.is_file():
        bump_script = DEFAULT_REPO_ROOT / "scripts" / "bump-static-versions.py"
    if not bump_script.is_file():
        return []
    bump = _load_bump_module(bump_script)
    bump.REPO_ROOT = repo_root
    bump.STATIC_DIR = repo_root / "aion-chat" / "static"
    if not bump.STATIC_DIR.is_dir():
        return []

    versions, usage, missing = bump.scan()
    violations: list[Violation] = []
    target_set = set(static_targets)

    # 1. 目标 HTML 里的失效 /static/*.js|css 引用
    target_html_names = {
        Path(rel).name for rel in static_targets if rel.endswith(".html")
    }
    for item in sorted(set(missing)):
        src_name = item.split(" -> ", 1)[0]
        if src_name in target_html_names:
            violations.append(Violation(
                rule="static_version_sync",
                path=f"aion-chat/static/{src_name}",
                line=0,
                message=f"引用了不存在的静态资源：{item}",
                fix_hint="核对文件名或移除无效引用",
            ))

    # 2. 目标 JS/CSS 资源在所有 HTML/JS/CSS 引用处的 ?v= 核对
    for rel in sorted(target_set):
        if not rel.endswith((".js", ".css")):
            continue
        per_page = usage.get(rel)
        expected = versions.get(rel, "")
        if not per_page or not expected:
            continue
        expected_hash = expected.rsplit("-", 1)[-1]
        stale: list[str] = []
        for page_name, values in sorted(per_page.items()):
            if all_mode:
                # 全仓基线模式下仅对比 6 位内容哈希，避免未提交改动把日期切到今天造成误报
                has_match = any(v.endswith(f"-{expected_hash}") for v in values if v)
            else:
                has_match = expected in values
            if not has_match:
                first_val = sorted(values)[0] or "<缺失>"
                stale.append(f"{page_name}={first_val}")
        if stale:
            violations.append(Violation(
                rule="static_version_sync",
                path=rel,
                line=0,
                message=f"?v= 版本号过期或缺失（应包含 {expected_hash} / {expected}；{', '.join(stale)}）",
                fix_hint=(
                    "运行 D:\\AionsHome\\.venv\\Scripts\\python.exe "
                    "scripts\\bump-static-versions.py 更新版本号（并行改代码时只更新本次改动的资源引用）"
                ),
                fingerprint=f"static_version_sync::{rel}::{expected_hash}",
            ))
    return violations


def load_baseline(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"基线欠账文件损坏或无法读取：{path} — {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("debt", []), list):
        raise RuntimeError(f"基线欠账文件格式非法（应为含 debt 数组的 JSON 对象）：{path}")
    return {str(item) for item in data.get("debt", []) if isinstance(item, str)}


def save_baseline(path: Path, fingerprints: list[str]) -> None:
    payload = {
        "description": "AionsHome 机械质检脚本的历史存量欠账清单；只许减少，新代码一处也不许新增。",
        "debt": sorted(set(fingerprints)),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def collect_targets(repo_root: Path, args: argparse.Namespace) -> tuple[list[str], bool]:
    if args.all:
        if (repo_root / ".git").exists():
            return _run_git(repo_root, ["ls-files"], strict=True), True
        files = [
            _norm_rel(str(p.relative_to(repo_root)))
            for p in repo_root.rglob("*")
            if p.is_file()
            and not any(_norm_rel(str(p.relative_to(repo_root))).startswith(prefix) for prefix in SKIP_TEXT_PREFIXES)
        ]
        return sorted(files), True

    if args.paths:
        normalized: list[str] = []
        for raw in args.paths:
            p = Path(raw)
            if p.is_absolute():
                try:
                    rel = _norm_rel(str(p.resolve().relative_to(repo_root.resolve())))
                except ValueError:
                    rel = _norm_rel(raw)
            else:
                rel = _norm_rel(raw)
            normalized.append(rel)
        return normalized, False

    staged = _run_git(repo_root, ["diff", "--cached", "--name-only", "--diff-filter=ACMR"], strict=True)
    return staged, False


def run_checks(
    repo_root: Path,
    targets: list[str],
    *,
    all_mode: bool,
    baseline_path: Path | None = None,
    include_static: bool = True,
) -> tuple[list[Violation], int]:
    all_violations: list[Violation] = []
    all_violations.extend(check_forbidden_paths(targets))
    all_violations.extend(check_ctx_transcript(repo_root, targets))
    all_violations.extend(check_bare_sqlite(repo_root, targets))
    all_violations.extend(check_private_broadcast(repo_root, targets))
    all_violations.extend(check_room_broadcast(repo_root, targets))
    all_violations.extend(check_resident_boundaries(repo_root, targets))
    all_violations.extend(check_system_logs_markers(repo_root, targets))
    all_violations.extend(check_private_info(repo_root, targets))
    if include_static:
        all_violations.extend(check_static_versions(repo_root, targets, all_mode=all_mode))

    baseline = load_baseline(baseline_path) if baseline_path else set()
    active: list[Violation] = []
    debt_hits = 0
    for item in all_violations:
        if item.fingerprint and item.fingerprint in baseline:
            debt_hits += 1
            continue
        active.append(item)
    return active, debt_hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AionsHome 提交前机械质检脚本")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="检查 git 暂存区文件（默认）")
    mode.add_argument("--paths", nargs="+", help="检查指定文件列表")
    mode.add_argument("--all", action="store_true", help="扫描仓库全部跟踪文件")
    parser.add_argument("--baseline", default="", help="基线欠账 JSON 路径")
    parser.add_argument("--update-baseline", action="store_true", help="将当前 --all 扫描出的可记欠账写入基线")
    parser.add_argument("--allow-increase", action="store_true", help="允许基线条目增加（仅首次建基线时使用）")
    parser.add_argument("--repo-root", default="", help="仓库根目录（默认自动定位）")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve() if args.repo_root else DEFAULT_REPO_ROOT
    baseline_path = Path(args.baseline) if args.baseline else (repo_root / DEFAULT_BASELINE_REL)
    if not baseline_path.is_absolute():
        baseline_path = (repo_root / baseline_path).resolve()

    if args.update_baseline and not args.all:
        print("错误：--update-baseline 只能与 --all 一起使用。", file=sys.stderr)
        return 2

    try:
        targets, all_mode = collect_targets(repo_root, args)
    except RuntimeError as exc:
        print(f"质检无法完成：{exc}", file=sys.stderr)
        return 2
    if not targets:
        print("待检查文件为空，跳过（0 处问题）。")
        return 0

    try:
        if args.update_baseline:
            raw_violations, _ = run_checks(repo_root, targets, all_mode=True, baseline_path=None)
            hard_errors = [v for v in raw_violations if v.fingerprint is None]
            if hard_errors:
                print("发现不可记为欠账的零容忍违规，拒绝生成基线：", file=sys.stderr)
                for item in hard_errors:
                    print(f"  {item.format_line()}", file=sys.stderr)
                return 1
            new_debt = {v.fingerprint for v in raw_violations if v.fingerprint}
            old_debt = load_baseline(baseline_path)
            added = sorted(new_debt - old_debt)
            if old_debt and added and not args.allow_increase:
                print("错误：检测到新增违规条目，欠账只许减少不允许增加：", file=sys.stderr)
                for fp in added:
                    print(f"  + {fp}", file=sys.stderr)
                return 1
            save_baseline(baseline_path, sorted(new_debt))
            print(f"已更新基线 {baseline_path}（共 {len(new_debt)} 条存量欠账）。")
            return 0

        violations, debt_hits = run_checks(
            repo_root,
            targets,
            all_mode=all_mode,
            baseline_path=baseline_path,
        )
    except RuntimeError as exc:
        print(f"质检无法完成：{exc}", file=sys.stderr)
        return 2
    if violations:
        print(f"质检未通过：发现 {len(violations)} 处问题（检查文件 {len(targets)} 个）：")
        for item in violations:
            print(f"  {item.format_line()}")
        return 1

    debt_note = f"；命中历史欠账 {debt_hits} 条" if debt_hits else ""
    print(f"质检通过（检查文件 {len(targets)} 个，0 处新增违规{debt_note}）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
