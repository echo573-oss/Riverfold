"""
聊天数据自动备份：SQLite 在线快照 + 附件/状态打包 + 保留策略 + NAS 异地同步

设计要点
--------
1. **在线快照**：用 SQLite 的 ``Connection.backup()`` API 取一致性副本。
   服务运行中直接 copy 文件会拿到撕裂的副本（当前库是 journal_mode=delete），
   所以不能 copy，也不能改 journal_mode（仓库明确禁止改 SQLite 日志模式）。
2. **成对打包**���``chat.db`` 与 ``digest_anchor.json`` 必须来自同一时间点，
   否则两个 digest 锚点会错位（一个前进了一个没前进）。
   聊天室锚点在 chatroom_digest_anchors 表里，随数据库一起走。
3. **凭据不入库**：NAS WebDAV 的账号密码存在 Windows 凭据管理器，
   不落在项目目录、不进 git、也不进备份包本身。
   读不到凭据就只做本地快照，不阻塞主流程。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import sqlite3
import ssl
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from config import DATA_DIR, DB_PATH, DIGEST_ANCHOR_PATH, LIVE_DATA_DIR, RESTORE_PENDING_DIR
from backup_attachments import (
    CONNOR_DIR,
    VISITOR_LOUNGE_DB,
    attachment_coverage,
    connor_uploads_dir,
    coverage_totals,
    visitor_lounge_db_path,
)
from automatic_task_status import record as record_task_status

# ── 常量 ──────────────────────────────────────────

BACKUP_DIR = DATA_DIR / "backups"
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
# 辅助数据库（相对主库所在目录，存在才做 SQLite 在线快照，绝不直接 copy）
# 其中 visitor-lounge.sqlite3 在正式布局下位于仓库旁路目录 AionsHome-Visitor-Lounge/data/。
EXTRA_DBS = (
    "study.db",
    "external_activity.db",
    "qq_social/social.db",
    "future_letters.db",
    "agent_delegation/delegation.sqlite3",
    "album/album.sqlite3",
    "repair-room/repair.sqlite3",
    "theater_system_logs.db",
    "taobao.sqlite3",
    VISITOR_LOUNGE_DB,
)
# 决定房间署名与投影的状态文件：备份跨快照复核，恢复时也不能沿用目标旧值。
IDENTITY_FILES = {
    "residents.json": "居民登记",
    "group_room_options.json": "群聊设置（含匿名状态）",
}
# 快照里除了数据库还要带上这些；附件和锚点必须与 db 同时间点。
# 注：专用凭据、密钥、OAuth、DPAPI 与设备鉴权文件（如 lounge_friends.json、study_coread_oauth*.json、
# form_vault.dpapi、lounge-context-bridge.key、lan-devices.json、含小红书登录 cookie 的
# xhs_lite_config.json）严禁纳入明文备份包。settings.json 等混合配置里的接口密钥目前仍随包（见优化待办）。
EXTRA_FILES = (
    "digest_anchor.json",
    "digest_anchor.json.bak",
    "chat_status.json",
    "chatroom_config.json",
    "worldbook.json",
    "worldbook_versions.json",
    "location_config.json",
    "location_status.json",
    "settings.json",
    "cam_config.json",
    "mcp_servers.json",
    "intimacy_state.json",
    "intimacy_play_pool.json",
    "river_navigation.json",
    "coread_door.json",
    "study.json",
    "theater_personas.json",
    "theater_lorebooks.json",
    "theater_presets.json",
    "theater_director_notes.json",
    "theater_user_personas.json",
    "theater_rp_settings.json",
    "date_theater_config.json",
    "wallpaper_config.json",
    "doudizhu_state.json",
    "widget_control_state.json",
    "spicy_board_games.json",
    "agent_delegation/config.json",
    *IDENTITY_FILES,
)
# 目录按重要度从高到低排列，受 MAX_BUNDLE_BYTES 总预算约束（不纳入可再生缓存目录与密钥目录）。
# 其中包含受管 SQLite 数据库的目录（如 album/），数据库本体由 EXTRA_DBS 走在线快照，打包目录时自动跳过裸库与副文件。
EXTRA_DIRS = (
    "uploads",
    CONNOR_DIR,
    "chats",
    "album",
    "voice_keepsakes",
    "image_anchors",
    "books",
    "themes",
    "songs",
    "future_letters_attachments",
    "theater_avatars",
    "repair-room/files",
    "agent_delegation/artifacts",
    "agent_delegation/works",
    "gift_thumbnails",
    "english_corner_audio",
    "cacl",
    "billiards",
    "screenshots",
    "music_station",
)
# 凭据管理器里的目标名（Windows Credential Manager）
CRED_TARGET = "AionsHome:chat-backup:webdav"
# NAS 上的备份存放目录（相对凭据里的基础地址）。
# WebDAV 挂载点根目录通常不允许 MKCOL，需放在已有的共享子目录下（如 L-Backups/）。
REMOTE_DIR = "L-Backups/AionsHome-Backups"
LOG_ARCHIVE_REMOTE_DIR = "L-Backups/AionsHome-LogArchive"
LOG_ARCHIVE_BACKUP_DIR = BACKUP_DIR / "log-archive"
_HTTPS_ENDPOINT_ERROR = "NAS WebDAV 地址必须是有效的 HTTPS 地址。"
_TLS_CERT_ERROR = "NAS HTTPS 证书校验失败：请检查证书信任链、有效期及主机名。"
# 默认保留策略：日备 14 天 + 周备 8 周 + 月备 6 个月
KEEP_DAILY = 14
KEEP_WEEKLY = 8
KEEP_MONTHLY = 6
# 单次打包体积上限，超过就跳过附件目录（数据库本身必带）
MAX_BUNDLE_BYTES = 512 * 1024 * 1024
# 单个文件的路径校验：备份包内不允许出现越界路径
BUNDLE_ROOT_NAME = "aionshome-backup"


# ── 数据结构 ──────────────────────────────────────


@dataclass
class SnapshotResult:
    """一次快照的结果。"""

    ok: bool
    path: Path | None = None
    created_at: float = 0.0
    size_bytes: int = 0
    sha256: str = ""
    message_counts: dict[str, int] = field(default_factory=dict)
    error: str = ""
    # 备份包已生成但有内容未入包（可选库快照失败、媒体超预算或读取失败）；同步写入 manifest["incomplete_reasons"]
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if not self.ok:
            return f"备份失败：{self.error}"
        stamp = datetime.fromtimestamp(self.created_at).strftime("%Y-%m-%d %H:%M:%S")
        text = f"备份完成 {self.path.name}（{self.size_bytes / 1024 / 1024:.1f} MB，{stamp}）"
        if self.warnings:
            text += "；备份不完整：" + "；".join(self.warnings)
        return text


# ── 凭据 ──────────────────────────────────────────


def _split_target(target: str) -> tuple[str, str]:
    """把凭据目标名拆成 (用途, 基础地址)。

    目标名形如 ``<用途>|<基础地址>``。基础地址本身可能含 ``|`` 之外的字符，
    所以按**最后一个** ``|`` 切分。
    """
    if "|" not in target:
        return target, ""
    name, _, base = target.rpartition("|")
    return name, base.strip()


def load_webdav_credential() -> tuple[str, str, str] | None:
    """从 Windows 凭据管理器读取 (用户名, 密码, 基础地址)。

    凭据不存在时返回 None —— 调用方应降级为"只做本地快照"。
    """
    try:
        import win32cred  # type: ignore
    except ImportError:
        return None
    cred = None
    try:
        # 目标名里带了基础地址，所以按前缀找，而不是精确匹配。
        # 同前缀可能有多条（旧版本留下的），取第一条带基础地址的。
        for item in win32cred.CredEnumerate(None, 0):
            name = item.get("TargetName") or ""
            if not name.startswith(CRED_TARGET):
                continue
            if not _split_target(name)[1]:
                continue
            cred = item
            break
        if cred is None:
            return None
    except Exception:
        return None
    try:
        username = cred["UserName"] or ""
        password = cred["CredentialBlob"]
        if isinstance(password, bytes):
            # cmdkey 写入的是 UTF-16LE
            password = password.decode("utf-16-le").rstrip("\x00")
        base = _split_target(cred.get("TargetName") or "")[1]
        if not username or not password or not base:
            return None
        return username, password, base
    except Exception:
        return None


def save_webdav_credential(username: str, password: str, base_url: str) -> bool:
    """把 WebDAV 凭据写入 Windows 凭据管理器。

    走 cmdkey 而不是 win32cred.CredWrite —— 后者在本机稳定报
    "参数错误"（pywin32 的 CREDENTIAL 结构与 CredWrite 的期望不一致），
    而 cmdkey 是 Windows 自带工具，写进去的条目 win32cred 能正常读回。
    """
    target = f"{CRED_TARGET}|{base_url}"
    try:
        proc = subprocess.run(
            ["cmdkey", "/generic:" + target, "/user:" + username, "/pass:" + password],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        return False
    if proc.returncode != 0:
        return False
    return load_webdav_credential() is not None


# ── 快照 ──────────────────────────────────────────


def _message_counts(db_path: Path) -> dict[str, int]:
    """统计各窗口消息数，写进 manifest 方便恢复后核对。"""
    counts: dict[str, int] = {}
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT COUNT(*) FROM messages").fetchone()
            counts["private_messages"] = int(row[0]) if row else 0
            row = con.execute("SELECT COUNT(*) FROM chatroom_messages").fetchone()
            counts["chatroom_messages"] = int(row[0]) if row else 0
            row = con.execute("SELECT COUNT(*) FROM memories").fetchone()
            counts["memories"] = int(row[0]) if row else 0
            row = con.execute("SELECT COUNT(*) FROM conversations").fetchone()
            counts["conversations"] = int(row[0]) if row else 0
            row = con.execute("SELECT COUNT(*) FROM chatroom_rooms").fetchone()
            counts["chatroom_rooms"] = int(row[0]) if row else 0
        finally:
            con.close()
    except Exception:
        pass
    return counts


def _resolve_log_backup_paths(db_path: Path) -> tuple[Path, Path]:
    """根据主库位置决定成对纳入备份的 system_logs.db 与 system_logs_archive.db 路径。"""
    try:
        import system_logs
        import system_logs_archive

        active_log = Path(system_logs.LOG_DB_PATH)
        if db_path.parent == active_log.parent:
            return active_log, system_logs_archive.resolve_archive_db_path(log_db_path=active_log)
    except Exception:
        pass
    return db_path.parent / "system_logs.db", db_path.parent / "system_logs_archive.db"


def _system_log_counts(log_db: Path, archive_db: Path) -> dict[str, int]:
    """统计系统日志缓存、Outbox 与长期归档条数，写入 manifest 便于恢复核对。"""
    counts: dict[str, int] = {}
    if log_db.exists():
        try:
            con = sqlite3.connect(f"file:{log_db.as_posix()}?mode=ro", uri=True)
            try:
                row = con.execute("SELECT COUNT(*) FROM logs").fetchone()
                counts["cache_logs"] = int(row[0]) if row else 0
                has_outbox = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='log_archive_outbox'"
                ).fetchone()
                if has_outbox:
                    row = con.execute("SELECT COUNT(*) FROM log_archive_outbox").fetchone()
                    counts["outbox_pending"] = int(row[0]) if row else 0
            finally:
                con.close()
        except Exception:
            pass
    if archive_db.exists():
        try:
            con = sqlite3.connect(f"file:{archive_db.as_posix()}?mode=ro", uri=True)
            try:
                row = con.execute("SELECT COUNT(*) FROM log_archive").fetchone()
                counts["archived_logs"] = int(row[0]) if row else 0
            finally:
                con.close()
        except Exception:
            pass
    return counts


def _extra_db_source_path(db_parent: Path, rel_db: str) -> Path:
    """解析辅助数据库在磁盘上的源路径。"""
    if rel_db == VISITOR_LOUNGE_DB:
        return visitor_lounge_db_path(db_parent, LIVE_DATA_DIR)
    return db_parent / rel_db


def _managed_db_arcnames() -> frozenset[str]:
    """返回所有由在线快照接管的数据库及其 SQLite 副文件包内路径，防止目录打包裸拷覆盖。"""
    names: set[str] = set()
    for rel in ("chat.db", "system_logs.db", "system_logs_archive.db", *EXTRA_DBS):
        names.add(rel)
        for suffix in _SQLITE_SIDECAR_SUFFIXES:
            names.add(f"{rel}{suffix}")
    return frozenset(names)


def _snapshot_database(source: Path, target: Path) -> None:
    """用 SQLite 在线备份 API 生成一致性副本。

    这是本模块最关键的一步：无论 rollback journal（journal_mode=delete）还是 WAL 模式，
    运行中直接 copy 文件都可能拿到撕裂副本或遗漏未刷盘的 WAL 帧。
    ``Connection.backup()`` 在 SQLite 内部保证单文件一致性快照。
    """
    src = sqlite3.connect(str(source), timeout=15)
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _add_file(archive: zipfile.ZipFile, src: Path, arcname: str) -> int:
    """把单个文件加进压缩包，返回写入字节数。"""
    if not src.exists() or not src.is_file():
        return 0
    archive.write(src, arcname)
    return src.stat().st_size


def _add_dir(
    archive: zipfile.ZipFile,
    src: Path,
    arc_prefix: str,
    budget: int,
    *,
    skip_arcnames: frozenset[str] = frozenset(),
    omitted: dict[str, int] | None = None,
) -> int:
    """把目录加进压缩包，累计体积不超过 budget；自动跳过受管 SQLite 库与副文件。

    放不进预算或读取失败的文件不静默丢弃，按个数与字节数累计进 ``omitted``
    （``budget_files`` / ``budget_bytes`` / ``error_files``），供 manifest 记录遗漏。
    """
    stats = omitted if omitted is not None else {}
    for key in ("budget_files", "budget_bytes", "error_files"):
        stats.setdefault(key, 0)
    written = 0
    if not src.exists() or not src.is_dir():
        return 0
    root = src.resolve()
    for path in sorted(src.rglob("*")):
        if not path.is_file() or not path.resolve().is_relative_to(root):
            continue
        rel = path.relative_to(src).as_posix()
        arcname = f"{arc_prefix}/{rel}"
        if arcname in skip_arcnames or arcname.endswith(_SQLITE_SIDECAR_SUFFIXES):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            stats["error_files"] += 1
            continue
        if size > budget - written:
            stats["budget_files"] += 1
            stats["budget_bytes"] += size
            continue
        try:
            archive.write(path, arcname)
        except Exception:
            stats["error_files"] += 1
            continue
        written += size
    return written


def create_snapshot(
    now: float | None = None,
    source_db: Path | None = None,
    backup_dir: Path | None = None,
    include_dirs: tuple[str, ...] = EXTRA_DIRS,
) -> SnapshotResult:
    """生成一份完整备份包（zip），返回结果。

    备份包结构::

        manifest.json              # 版本、时间、消息计数、日志计数、各文件 sha256
        chat.db                    # 主数据库在线快照
        system_logs.db             # 系统日志热缓存 + Outbox 在线快照（存在时成对纳入）
        system_logs_archive.db     # 系统日志长期归档在线快照（存在时成对纳入）
        files/<name>               # 状态文件（digest_anchor.json 等）
        uploads/...                # 附件原图
        chats/...                  # 导出的聊天 Markdown
    """
    created = time.time() if now is None else now
    db_path = Path(source_db) if source_db else Path(DB_PATH)
    out_dir = Path(backup_dir) if backup_dir else BACKUP_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.fromtimestamp(created).strftime("%Y%m%d-%H%M%S")
    bundle = out_dir / f"aionshome-backup-{stamp}.zip"
    # 同秒手动和自动备份不能共用待核对的配置副本、数据库或压缩包。
    stamp = f"{stamp}-{time.time_ns()}"
    tmp_bundle = out_dir / f".tmp-{stamp}.zip"

    if db_path.with_name(RESTORE_PENDING_DIR).exists():
        return SnapshotResult(ok=False, error="数据恢复未完成，不能把中间状态备份为新快照")
    if not db_path.exists():
        return SnapshotResult(ok=False, error=f"数据库不存在：{db_path}")

    counts = _message_counts(db_path)
    log_db_path, archive_db_path = _resolve_log_backup_paths(db_path)
    log_counts: dict[str, int] = {}
    files_meta: list[dict] = []

    try:
        # 先把数据库快照落到临时文件，再统一打包 —— 避免在压缩过程中数据库变化。
        db_copy = out_dir / f".tmp-db-{stamp}"
        log_db_copy = out_dir / f".tmp-syslog-{stamp}"
        archive_db_copy = out_dir / f".tmp-syslog-archive-{stamp}"
        extra_db_copies: list[tuple[str, Path]] = []
        skipped_dbs: list[dict[str, str]] = []
        state_copies: list[tuple[str, Path]] = []
        try:
            # 一致切点：状态文件（digest_anchor.json 等）先于数据库快照读取。整理只在记忆提交后推进
            # 锚点，所以恢复后的锚点只会落后于库、靠覆盖登记重放补齐，不会超前跳过一段消息。
            for name in EXTRA_FILES:
                src = DATA_DIR / name
                if not src.exists() or not src.is_file():
                    continue
                tmp_state = out_dir / f".tmp-file-{name.replace('/', '_')}-{stamp}"
                state_copies.append((name, tmp_state))
                shutil.copy2(src, tmp_state)
            _snapshot_database(db_path, db_copy)

            # 库里保留真实署名。开启/揭晓匿名、变更名册时，不能用旧配置解释新消息。
            captured = dict(state_copies)
            for name, label in IDENTITY_FILES.items():
                try:
                    current = (DATA_DIR / name).read_bytes()
                except FileNotFoundError:
                    current = None
                if current != (captured[name].read_bytes() if name in captured else None):
                    raise RuntimeError(f"备份期间{label}发生变化，请重新备份")

            for rel_db in EXTRA_DBS:
                src_extra = _extra_db_source_path(db_path.parent, rel_db)
                if not src_extra.exists() or not src_extra.is_file():
                    continue
                safe_tag = rel_db.replace("/", "_").replace("\\", "_")
                tmp_extra = out_dir / f".tmp-extdb-{safe_tag}-{stamp}"
                try:
                    _snapshot_database(src_extra, tmp_extra)
                    extra_db_copies.append((rel_db, tmp_extra))
                except Exception as exc:  # noqa: BLE001
                    print(f"[backup] 可选数据库 {rel_db} 快照跳过：{exc!r}", flush=True)
                    skipped_dbs.append({"name": rel_db, "error": repr(exc)})
                    if tmp_extra.exists():
                        tmp_extra.unlink(missing_ok=True)

            # 一致性协调：先冲刷待归档 Outbox，并在写锁保护下连续快照 system_logs.db 与 system_logs_archive.db，
            # 防止“已写入归档、未删 Outbox”或“跨快照删除 Outbox”造成的恢复缺口。
            from system_logs_archive import archive_snapshot_guard

            with archive_snapshot_guard(log_db_path, archive_db_path):
                if log_db_path.exists():
                    _snapshot_database(log_db_path, log_db_copy)
                log_counts = _system_log_counts(
                    log_db_copy if log_db_copy.exists() else log_db_path,
                    archive_db_path,
                )

            with zipfile.ZipFile(tmp_bundle, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                archive.write(db_copy, "chat.db")
                files_meta.append(
                    {
                        "name": "chat.db",
                        "size": db_copy.stat().st_size,
                        "sha256": _sha256_file(db_copy),
                    }
                )
                if log_db_copy.exists():
                    archive.write(log_db_copy, "system_logs.db")
                    files_meta.append(
                        {
                            "name": "system_logs.db",
                            "size": log_db_copy.stat().st_size,
                            "sha256": _sha256_file(log_db_copy),
                        }
                    )
                for rel_db, tmp_extra in extra_db_copies:
                    archive.write(tmp_extra, rel_db)
                    files_meta.append(
                        {
                            "name": rel_db,
                            "size": tmp_extra.stat().st_size,
                            "sha256": _sha256_file(tmp_extra),
                        }
                    )

                for name, src in state_copies:
                    archive.write(src, f"files/{name}")
                    files_meta.append(
                        {"name": f"files/{name}", "size": src.stat().st_size, "sha256": _sha256_file(src)}
                    )

                budget = MAX_BUNDLE_BYTES
                managed_db_arcnames = _managed_db_arcnames()
                media_omissions: list[dict] = []
                # 预算用尽后仍逐目录走完，只计数不入包，保证每个被截断的目录都有遗漏记录。
                for dname in include_dirs:
                    src = (connor_uploads_dir(db_path.parent, LIVE_DATA_DIR)
                           if dname == CONNOR_DIR else DATA_DIR / dname)
                    omitted: dict[str, int] = {}
                    used = _add_dir(archive, src, dname, budget, skip_arcnames=managed_db_arcnames,
                                    omitted=omitted)
                    budget -= used
                    if omitted["budget_files"] or omitted["error_files"]:
                        media_omissions.append({"dir": dname, **omitted})

                incomplete_reasons: list[str] = []
                if skipped_dbs:
                    incomplete_reasons.append(
                        f"{len(skipped_dbs)} 个数据库快照失败未入包（"
                        + "、".join(item["name"] for item in skipped_dbs) + "）"
                    )
                if media_omissions:
                    over = sum(item["budget_files"] for item in media_omissions)
                    errors = sum(item["error_files"] for item in media_omissions)
                    parts = []
                    if over:
                        parts.append(f"超出 {MAX_BUNDLE_BYTES // (1024 * 1024)} MB 媒体预算 {over} 个")
                    if errors:
                        parts.append(f"读取失败 {errors} 个")
                    incomplete_reasons.append(
                        "媒体文件未入包：" + "，".join(parts) + "（"
                        + "、".join(item["dir"] for item in media_omissions) + "）"
                    )
                for reason in incomplete_reasons:
                    print(f"[backup] 备份不完整：{reason}", flush=True)

                members = set(archive.namelist())
                coverage = attachment_coverage(db_copy, members.__contains__)
                present, missing = coverage_totals(coverage)
                if missing or coverage["unreadable_rows"]:
                    print(f"[backup] 聊天附件：入包 {present}，未入包 {missing}，"
                          f"无法解析的记录 {coverage['unreadable_rows']} 条", flush=True)
                manifest = {
                    "format": 1,
                    "created_at": created,
                    "created_at_text": datetime.fromtimestamp(created).isoformat(timespec="seconds"),
                    "database": str(db_path),
                    "message_counts": counts,
                    "system_log_counts": log_counts,
                    "files": files_meta,
                    "attachment_coverage": coverage,
                    "media_budget": {
                        "limit_bytes": MAX_BUNDLE_BYTES,
                        "used_bytes": MAX_BUNDLE_BYTES - budget,
                    },
                }
                if skipped_dbs:
                    manifest["skipped_dbs"] = skipped_dbs
                if media_omissions:
                    manifest["media_omissions"] = media_omissions
                if incomplete_reasons:
                    manifest["incomplete_reasons"] = incomplete_reasons
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        finally:
            for tmp_file in (db_copy, log_db_copy, archive_db_copy, *(p for _, p in extra_db_copies),
                             *(p for _, p in state_copies)):
                if tmp_file.exists():
                    tmp_file.unlink(missing_ok=True)

        os.replace(tmp_bundle, bundle)
    except Exception as exc:  # noqa: BLE001
        if tmp_bundle.exists():
            tmp_bundle.unlink(missing_ok=True)
        return SnapshotResult(ok=False, error=repr(exc))

    size = bundle.stat().st_size
    return SnapshotResult(
        ok=True,
        path=bundle,
        created_at=created,
        size_bytes=size,
        sha256=_sha256_file(bundle),
        message_counts=counts,
        warnings=incomplete_reasons,
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── 保留策略 ──────────────────────────────────────


def _slot_for(created_at: float, now: float) -> str:
    """判断一份备份属于哪个保留槽位。

    越老越往"周备 / 月备"升级，保证长期至少留一份历史存档。
    """
    tz = ZoneInfo("Asia/Shanghai")
    dt = datetime.fromtimestamp(created_at, tz)
    ref = datetime.fromtimestamp(now, tz)
    age_days = (ref.date() - dt.date()).days
    if age_days >= 28:
        return "monthly"
    if age_days >= 7:
        return "weekly"
    return "daily"


def select_keep_set(
    mtimes: list[tuple[str, float]],
    now: float | None = None,
    keep_daily: int = KEEP_DAILY,
    keep_weekly: int = KEEP_WEEKLY,
    keep_monthly: int = KEEP_MONTHLY,
) -> set[str]:
    """按保留策略挑出该留的文件名集合。

    策略（标准的"日备 / 周备 / 月备"轮转）：

    * 最近 ``keep_daily`` 份每天一份，全留；
    * 之外按自然周去重，每周留最新一份，共 ``keep_weekly`` 周；
    * 再之外按自然月去重，每月留最新一份，共 ``keep_monthly`` 个月；
    * 其余删除。

    本地和 NAS 用同一套规则 —— 远端不清理的话，NAS 上会无限堆积。
    """
    if not mtimes:
        return set()
    tz = ZoneInfo("Asia/Shanghai")
    ordered = sorted(mtimes, key=lambda item: item[1], reverse=True)
    keep: set[str] = set()

    # 1) 最近的 keep_daily 份全留
    keep.update(name for name, _ in ordered[:keep_daily])

    # 2) 剩余的按自然周去重
    seen_weeks: set[tuple[int, int]] = set()
    weekly_kept = 0
    for name, mtime in ordered[keep_daily:]:
        if weekly_kept >= keep_weekly:
            break
        iso = datetime.fromtimestamp(mtime, tz).isocalendar()
        key = (iso[0], iso[1])
        if key in seen_weeks:
            continue
        seen_weeks.add(key)
        keep.add(name)
        weekly_kept += 1

    # 3) 再剩余的按自然月去重
    seen_months: set[tuple[int, int]] = set()
    monthly_kept = 0
    for name, mtime in ordered[keep_daily:]:
        if monthly_kept >= keep_monthly:
            break
        dt = datetime.fromtimestamp(mtime, tz)
        key = (dt.year, dt.month)
        if key in seen_months:
            continue
        seen_months.add(key)
        keep.add(name)
        monthly_kept += 1

    return keep


def prune_backups(backup_dir: Path | None = None, now: float | None = None) -> list[Path]:
    """按保留策略清理本地旧备份，返回被删除的路径列表。"""
    out_dir = Path(backup_dir) if backup_dir else BACKUP_DIR
    if not out_dir.exists():
        return []
    ref = time.time() if now is None else now

    bundles = list(out_dir.glob("aionshome-backup-*.zip"))
    if not bundles:
        return []
    mtimes = [(p.name, p.stat().st_mtime) for p in bundles]
    keep = select_keep_set(mtimes, now=ref)

    removed: list[Path] = []
    for bundle in bundles:
        if bundle.name in keep:
            continue
        try:
            bundle.unlink()
            removed.append(bundle)
        except Exception:
            continue
    return removed


# ── NAS 同步 ──────────────────────────────────────


def _https_webdav_base(base_url: str | None) -> str | None:
    if not base_url or any(ch.isspace() or ord(ch) < 32 or ch in "\\?#" for ch in base_url):
        return None
    try:
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
            return None
        if parsed.port == 0:
            return None
    except ValueError:
        return None
    return base_url.rstrip("/")


class _NoWebDavRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 不把认证头或备份内容交给重定向目标（包括同主机和降级到 HTTP）。
        return None


class WebDavClient:
    """备份上传与远端留存共用的 HTTPS WebDAV 客户端。"""

    def __init__(self, base_url: str, username: str, password: str, use_proxy: bool | None = None):
        endpoint = _https_webdav_base(base_url)
        if endpoint is None:
            raise ValueError(_HTTPS_ENDPOINT_ERROR)
        self.base_url = endpoint
        self.username = username
        self.password = password
        self.last_error = ""
        self._context = ssl.create_default_context()
        if use_proxy is None:
            # 内网地址不走代理：本机代理（Clash）对内网 WebDAV 的转发不可靠，
            # 而且备份是本机 -> NAS，走代理没有任何意义。
            use_proxy = not self._is_lan()
        self._opener = self._build_opener(use_proxy)

    def _is_lan(self) -> bool:
        host = urlsplit(self.base_url).hostname or ""
        return host in ("localhost", "127.0.0.1", "::1") or host.startswith("192.168.")

    def _build_opener(self, use_proxy: bool):
        handlers = [urllib.request.HTTPSHandler(context=self._context), _NoWebDavRedirect()]
        if use_proxy:
            handlers.append(urllib.request.ProxyHandler())
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        return urllib.request.build_opener(*handlers)

    def _auth_header(self) -> str:
        import base64

        token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        return "Basic " + token

    def probe(self) -> int | None:
        """一次轻量认证探测：只发 1 个 PROPFIND，返回 HTTP 状态码。

        用途是**在真正上传前**确认这个端点 + 这份凭据能不能用，
        这样凭据坏掉时最多只留 1 条失败记录，而不是整串 MKCOL/PROPFIND/PUT。
        返回 None 表示连不上（网络问题）。
        """
        status, _ = self._request("PROPFIND", self.base_url + "/", depth="0", max_bytes=512)
        return status

    def _request(
        self,
        method: str,
        url: str,
        body: bytes | object | None = None,
        depth: str | None = None,
        max_bytes: int = 2000,
        content_length: int | None = None,
        timeout: int = 120,
    ):
        self.last_error = ""
        if not url.startswith(self.base_url + "/"):
            self.last_error = _HTTPS_ENDPOINT_ERROR
            return None, b""
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", self._auth_header())
        if depth:
            req.add_header("Depth", depth)
        if content_length is not None:
            req.add_header("Content-Length", str(content_length))
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read(max_bytes)
        except urllib.error.HTTPError as exc:
            with exc:
                if 300 <= exc.code < 400:
                    self.last_error = f"NAS WebDAV 返回重定向（HTTP {exc.code}）；请配置最终 HTTPS 地址。"
                return exc.code, b""
        except (urllib.error.URLError, OSError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            self.last_error = (
                _TLS_CERT_ERROR if isinstance(reason, ssl.SSLCertVerificationError) else "无法连接 NAS WebDAV。"
            )
            return None, b""

    def ensure_dir(self, path: str) -> bool:
        """逐级创建目录。

        UGOS 的 WebDAV 挂载点根目录不允许 MKCOL（返回 405），但子目录里可以。
        所以 405 一律当作"已存在或不可创建"，最后用 PROPFIND 复核。
        """
        parts = [p for p in path.strip("/").split("/") if p]
        current = self.base_url
        for part in parts:
            current = f"{current}/{part}"
            status, _ = self._request("MKCOL", current)
            if status in (201, 405, 409):
                continue
            return False
        # 复核：目录必须真的能列出来
        status, _ = self._request("PROPFIND", current, depth="0")
        return status in (200, 207)

    def put_file(self, path: str, file_path: Path, timeout: int = 300) -> bool:
        """流式上传本地文件到 WebDAV，避免大归档整包读入内存。"""
        size = Path(file_path).stat().st_size
        with Path(file_path).open("rb") as fh:
            status, _ = self._request(
                "PUT",
                path,
                body=fh,
                content_length=size,
                timeout=timeout,
            )
        return status in (200, 201, 204)

    def delete(self, path: str) -> bool:
        status, _ = self._request("DELETE", path)
        return status in (204, 404)

    def list_dir(self, path: str) -> list[str]:
        status, body = self._request("PROPFIND", path, depth="1", max_bytes=200000)
        if status != 207:
            return []
        import re

        return re.findall(r"<[a-zA-Z:]*:?href>([^<]+)</", body.decode("utf-8", "replace"))

    def list_files_with_mtime(self, path: str) -> list[tuple[str, float]]:
        """列出目录下的文件及其修改时间 [(文件名, mtime)]。

        WebDAV 的 PROPFIND 响应里有 ``<D:getlastmodified>``，
        UGOS 返回 RFC 1123 格式（如 ``Fri, 13 Nov 2026 07:16:37 GMT``）。
        """
        status, body = self._request("PROPFIND", path, depth="1", max_bytes=500000)
        if status != 207:
            return []
        import re
        from email.utils import parsedate_to_datetime

        text = body.decode("utf-8", "replace")
        results: list[tuple[str, float]] = []
        # 按 <D:response> 块拆开，逐块取 href 与 lastmodified
        for block in re.findall(r"<[a-zA-Z:]*:?response[^>]*>(.*?)</[a-zA-Z:]*:?response>", text, re.S):
            href = re.search(r"<[a-zA-Z:]*:?href>([^<]+)</", block)
            if not href:
                continue
            name = href.group(1).rstrip("/").split("/")[-1]
            if not name or "." not in name:
                continue
            modified = re.search(
                r"<[a-zA-Z:]*:?getlastmodified>([^<]+)</", block, re.IGNORECASE
            )
            mtime = 0.0
            if modified:
                try:
                    mtime = parsedate_to_datetime(modified.group(1)).timestamp()
                except Exception:
                    mtime = 0.0
            results.append((name, mtime))
        return results


def _webdav_probe_error(client: WebDavClient) -> str:
    status = client.probe()
    if status in (200, 207):
        return ""
    if status in (401, 403):
        return f"认证被拒（HTTP {status}）。"
    return client.last_error or f"NAS WebDAV 探测失败（HTTP {status}）。"


def upload_to_nas(
    bundle: Path,
    remote_dir: str,
    base_url: str | None = None,
    username: str | None = None,
    password: str | None = None,
) -> tuple[bool, str]:
    """把备份包上传到唯一配置的 HTTPS 端点，不影响本地备份结果。"""
    if base_url is None or username is None or password is None:
        cred = load_webdav_credential()
        if cred:
            username, password, base_url = cred
    if not (username and password):
        return False, "缺少 NAS 凭据（Windows 凭据管理器无条目）"
    endpoint = _https_webdav_base(base_url)
    if endpoint is None:
        return False, _HTTPS_ENDPOINT_ERROR

    client = WebDavClient(endpoint, username, password)
    if error := _webdav_probe_error(client):
        return False, error
    if not client.ensure_dir(remote_dir):
        return False, client.last_error or "无法访问 NAS 备份目录。"
    remote_path = f"{client.base_url}/{remote_dir.strip('/')}/{bundle.name}"
    try:
        if client.put_file(remote_path, bundle):
            return True, remote_path
    except OSError:
        return False, "无法读取本地备份包。"
    return False, client.last_error or "NAS 未确认收到备份包。"


def prune_nas(
    remote_dir: str,
    base_url: str | None = None,
    username: str | None = None,
    password: str | None = None,
    now: float | None = None,
) -> tuple[int, str]:
    """按同一套保留策略清理 NAS 上的旧备份，返回 (删除数量, 说明)。

    远端不清理的话，NAS 上会无限堆积 —— 本地清了、远端不清，等于白清。
    """
    if username is None or password is None:
        cred = load_webdav_credential()
        if cred:
            username, password, base_url = cred
    if not (username and password):
        return 0, "缺少 NAS 凭据"

    endpoint = _https_webdav_base(base_url)
    if endpoint is None:
        return 0, _HTTPS_ENDPOINT_ERROR
    client = WebDavClient(endpoint, username, password)
    if error := _webdav_probe_error(client):
        return 0, error
    remote_path = f"{client.base_url}/{remote_dir.strip('/')}"
    if not client.ensure_dir(remote_dir):
        return 0, client.last_error or "无法访问 NAS 备份目录。"

    ref = time.time() if now is None else now
    entries = [
        (name, mtime)
        for name, mtime in client.list_files_with_mtime(remote_path)
        if name.startswith("aionshome-backup-") and name.endswith(".zip")
    ]
    if not entries:
        return 0, client.last_error or "远端暂无备份"
    keep = select_keep_set(entries, now=ref)
    removed = 0
    for name, _ in entries:
        if name in keep:
            continue
        if client.delete(f"{remote_path}/{name}"):
            removed += 1
        elif client.last_error:
            return removed, client.last_error
    return removed, f"已清理 {removed} 份（共 {len(entries)} 份）"


def _archive_bundle_name(month: str) -> str:
    return f"system-logs-archive-{month}.zip"


def _load_log_archive_sync_state(state_path: Path) -> dict[str, dict]:
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            months = data.get("months")
            if isinstance(months, dict):
                return months
    except Exception:
        pass
    return {}


def _save_log_archive_sync_state(state_path: Path, months: dict[str, dict]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "format": 1,
        "updated_at": time.time(),
        "months": months,
    }
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, state_path)


def _month_entry_metrics(entry: dict, *, current_month: str) -> tuple[str, int, float, float, float, bool]:
    month = str(entry["month"])
    count = int(entry["count"])
    min_ts = float(entry["min_ts"]) if entry.get("min_ts") is not None else 0.0
    max_ts = float(entry["max_ts"]) if entry.get("max_ts") is not None else 0.0
    max_updated_at = float(entry["max_updated_at"]) if entry.get("max_updated_at") is not None else 0.0
    sealed = (month == "legacy") or (month < current_month)
    return month, count, min_ts, max_ts, max_updated_at, sealed


def _month_state_matches(prev: object, *, count: int, max_ts: float, max_updated_at: float, sealed: bool) -> bool:
    return (
        isinstance(prev, dict)
        and int(prev.get("count", -1)) == count
        and float(prev.get("max_ts", -1.0)) == max_ts
        and float(prev.get("max_updated_at", -1.0)) == max_updated_at
        and (sealed or bool(prev.get("sealed")) == sealed)
    )


def _export_local_month_shards(
    months: list[dict],
    *,
    stage_dir: Path,
    current_month: str,
    local_state_path: Path,
    log_path: Path,
    archive_path: Path,
    export_month_archive_bundle,
) -> tuple[list[str], dict[str, dict]]:
    """无条件先把发生变化的月度归档分片导出到本地 staging 目录，即使无 NAS 凭据或离线也能用于本地恢复。"""
    local_state = _load_log_archive_sync_state(local_state_path)
    exported: list[str] = []
    metas: dict[str, dict] = {}
    state_dirty = False
    for entry in months:
        month, count, min_ts, max_ts, max_updated_at, sealed = _month_entry_metrics(entry, current_month=current_month)
        bundle_name = _archive_bundle_name(month)
        local_bundle = stage_dir / bundle_name
        prev_local = local_state.get(month)
        if local_bundle.exists() and _month_state_matches(
            prev_local, count=count, max_ts=max_ts, max_updated_at=max_updated_at, sealed=sealed
        ):
            metas[month] = {
                "count": count,
                "min_ts": min_ts,
                "max_ts": max_ts,
                "max_updated_at": max_updated_at,
                "path": local_bundle,
            }
            continue
        meta = export_month_archive_bundle(
            month,
            local_bundle,
            sealed=sealed,
            log_db_path=log_path,
            archive_db_path=archive_path,
        )
        if int(meta.get("count", 0)) <= 0:
            continue
        meta_min = float(meta["min_ts"]) if meta.get("min_ts") is not None else min_ts
        meta_max = float(meta["max_ts"]) if meta.get("max_ts") is not None else max_ts
        local_state[month] = {
            "count": int(meta["count"]),
            "min_ts": meta_min,
            "max_ts": meta_max,
            "max_updated_at": max_updated_at,
            "sealed": sealed,
            "bundle": bundle_name,
            "exported_at": time.time(),
        }
        state_dirty = True
        exported.append(month)
        metas[month] = {
            "count": int(meta["count"]),
            "min_ts": meta_min,
            "max_ts": meta_max,
            "max_updated_at": max_updated_at,
            "path": local_bundle,
        }
    if state_dirty:
        _save_log_archive_sync_state(local_state_path, local_state)
    return exported, metas


def sync_log_archive_to_nas(
    *,
    remote_dir: str = LOG_ARCHIVE_REMOTE_DIR,
    local_dir: Path | str | None = None,
    log_db_path: Path | str | None = None,
    archive_db_path: Path | str | None = None,
    base_url: str | None = None,
    username: str | None = None,
    password: str | None = None,
    now: float | None = None,
) -> dict:
    """按月将长期运行日志归档分片导出到本地并同步到 NAS（不做自动淘汰）。

    - 即使未配置 NAS 凭据或 NAS 离线，也会先把各月分片导出到 local_dir 以便离线恢复。
    - 历史已封存月份（month < 当月，或 legacy）：仅在远端缺失或本地条数/时间/更新时间变化时上传。
    - 当月：条数、最新时间或更新时间变化时覆盖同名分片。
    - 401/403 立即中止；无凭据或 NAS 离线时安全返回 ok=False，不影响主备份与本地归档。
    """
    from system_logs_archive import (
        export_month_archive_bundle,
        list_archive_months,
        resolve_archive_db_path,
        resolve_log_db_path,
    )

    log_path = resolve_log_db_path(log_db_path)
    archive_path = resolve_archive_db_path(archive_db_path, log_db_path=log_path)
    months = list_archive_months(log_db_path=log_path, archive_db_path=archive_path)
    if not months:
        return {"ok": True, "synced": [], "skipped": [], "local_exported": [], "note": "暂无长期运行日志"}

    ref_ts = time.time() if now is None else now
    current_month = datetime.fromtimestamp(ref_ts, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    stage_dir = Path(local_dir) if local_dir else LOG_ARCHIVE_BACKUP_DIR
    stage_dir.mkdir(parents=True, exist_ok=True)
    local_exported, local_metas = _export_local_month_shards(
        months,
        stage_dir=stage_dir,
        current_month=current_month,
        local_state_path=stage_dir / "local_state.json",
        log_path=log_path,
        archive_path=archive_path,
        export_month_archive_bundle=export_month_archive_bundle,
    )

    if username is None or password is None:
        cred = load_webdav_credential()
        if cred:
            username, password, base_url = cred
    def failed(note: str) -> dict:
        return {
            "ok": False,
            "synced": [],
            "skipped": [],
            "local_exported": local_exported,
            "note": note,
        }

    if not (username and password):
        return failed("缺少 NAS 凭据")
    endpoint = _https_webdav_base(base_url)
    if endpoint is None:
        return failed(_HTTPS_ENDPOINT_ERROR)
    client = WebDavClient(endpoint, username, password)
    if error := _webdav_probe_error(client):
        return failed(error)

    remote_path = f"{client.base_url}/{remote_dir.strip('/')}"
    if not client.ensure_dir(remote_dir):
        return failed(client.last_error or "无法访问 NAS 归档目录。")

    remote_files = {name for name, _ in client.list_files_with_mtime(remote_path)}
    if client.last_error:
        return failed(client.last_error)
    state_path = stage_dir / "sync_state.json"
    state = _load_log_archive_sync_state(state_path)
    synced: list[str] = []
    skipped: list[str] = []

    for entry in months:
        month, count, min_ts, max_ts, max_updated_at, sealed = _month_entry_metrics(
            entry, current_month=current_month
        )
        bundle_name = _archive_bundle_name(month)
        prev = state.get(month)
        if (
            _month_state_matches(prev, count=count, max_ts=max_ts, max_updated_at=max_updated_at, sealed=sealed)
            and bundle_name in remote_files
        ):
            skipped.append(month)
            continue

        local_bundle = stage_dir / bundle_name
        meta = local_metas.get(month)
        if meta is None or not local_bundle.exists():
            exported_meta = export_month_archive_bundle(
                month,
                local_bundle,
                sealed=sealed,
                log_db_path=log_path,
                archive_db_path=archive_path,
            )
            if int(exported_meta.get("count", 0)) <= 0:
                skipped.append(month)
                continue
            meta = {
                "count": int(exported_meta["count"]),
                "min_ts": float(exported_meta["min_ts"]) if exported_meta.get("min_ts") is not None else min_ts,
                "max_ts": float(exported_meta["max_ts"]) if exported_meta.get("max_ts") is not None else max_ts,
                "max_updated_at": max_updated_at,
            }

        if not client.put_file(f"{remote_path}/{bundle_name}", local_bundle):
            return failed(client.last_error or f"月份 {month} 的归档上传失败。")

        state[month] = {
            "count": int(meta["count"]),
            "min_ts": float(meta["min_ts"]),
            "max_ts": float(meta["max_ts"]),
            "max_updated_at": max_updated_at,
            "sealed": sealed,
            "bundle": bundle_name,
            "synced_at": time.time(),
        }
        _save_log_archive_sync_state(state_path, state)
        synced.append(month)

    return {
        "ok": True,
        "synced": synced,
        "skipped": skipped,
        "local_exported": local_exported,
        "remote_dir": remote_path,
        "note": f"已同步 {len(synced)} 个月度分片，跳过 {len(skipped)} 个未变化分片",
    }


# ── 定时任务 ──────────────────────────────────────

BACKUP_RUN_HOUR = 13
BACKUP_RUN_MINUTE = 0


def _loop_sleep_seconds(
    now: float | None = None, *, run_hour: int = BACKUP_RUN_HOUR, run_minute: int = BACKUP_RUN_MINUTE,
) -> float:
    """距离下一次自动备份还有多少秒（上海时间）。"""
    tz = ZoneInfo("Asia/Shanghai")
    ref = datetime.fromtimestamp(now, tz) if now is not None else datetime.now(tz)
    target = ref.replace(hour=run_hour, minute=run_minute, second=0, microsecond=0)
    if target <= ref:
        target = target + timedelta(days=1)
    return (target - ref).total_seconds()


def latest_snapshot_time(backup_dir: Path | None = None) -> float:
    """最新一份本地备份的创建时间；没有则返回 0。"""
    out_dir = Path(backup_dir) if backup_dir else BACKUP_DIR
    if not out_dir.exists():
        return 0.0
    bundles = list(out_dir.glob("aionshome-backup-*.zip"))
    if not bundles:
        return 0.0
    return max(p.stat().st_mtime for p in bundles)


def latest_snapshot_date(backup_dir: Path | None = None) -> date | None:
    """最新一份本地备份的日期（按 Asia/Shanghai 归日）；没有则返回 None。"""
    latest = latest_snapshot_time(backup_dir)
    if latest <= 0:
        return None
    return datetime.fromtimestamp(latest, ZoneInfo("Asia/Shanghai")).date()


def needs_catchup(
    now: float | None = None,
    backup_dir: Path | None = None,
) -> bool:
    """判断是否需要补一次备份。

    场景：机器关机 / 服务没跑，导致预定时间点被整个跳过。

    判定用**日期**而不是"距今多少小时"：
    每天跑一次，正常情况下最新备份的日期就是"昨天或今天"；
    如果最新备份的日期早于昨天，说明中间整天都没备份（关机过夜 / 服务没起），
    这才需要补。

    为什么不用小时阈值：两次定时备份间隔本来就接近 24 小时，
    用"超过 20 小时就补"会让每次下午重启都多出一份重复备份。
    用日期判定则只有真正缺了一整天才会补。

    注意待机（Modern Standby）不需要额外处理 —— ``asyncio.sleep`` 走系统时钟，
    唤醒后定时器已到期会立即触发，实测唤醒后十几秒内就补上了。
    """
    tz = ZoneInfo("Asia/Shanghai")
    ref = datetime.fromtimestamp(now, tz) if now is not None else datetime.now(tz)
    latest = latest_snapshot_date(backup_dir)
    if latest is None:
        return True
    # 今天或昨天备份过，就不另作启动补备份。
    return latest < (ref - timedelta(days=1)).date()


async def _do_one_backup(remote_dir: str = REMOTE_DIR, reason: str = "", *, automatic=False) -> SnapshotResult:
    """执行一次备份：本地快照 -> 清理旧档 -> 同步 NAS -> 清理 NAS 旧档。"""
    label = f"[backup]{(' ' + reason) if reason else ''}"
    stage = 'backup'
    result = None
    try:
        result = await asyncio.to_thread(create_snapshot)
        print(f"{label} {result.summary()}", flush=True)
        if result.ok and result.path:
            if automatic:
                if result.warnings:
                    await record_task_status('backup', 'partial', '本地备份已保存，但有内容未入包。')
                else:
                    await record_task_status('backup', 'success', '本地备份已保存。')
            stage = 'backup_nas'
            result.message_counts["nas_sync"] = 0
            removed = await asyncio.to_thread(prune_backups)
            for path in removed:
                print(f"[backup] 已清理本地旧备份 {path.name}", flush=True)
            ok, detail = await asyncio.to_thread(upload_to_nas, result.path, remote_dir)
            print(f"{label} NAS 同步：{'成功 ' + detail if ok else '跳过/失败 - ' + detail}", flush=True)
            if automatic:
                if ok:
                    await record_task_status('backup_nas', 'success', '备份已同步到 NAS。')
                elif detail.startswith('缺少 NAS 凭据'):
                    await record_task_status('backup_nas', 'skipped', '未配置 NAS 同步凭据；本地备份已保存。')
                else:
                    status_reason = detail if detail in (_HTTPS_ENDPOINT_ERROR, _TLS_CERT_ERROR) else 'NAS 未收到这份备份。'
                    await record_task_status('backup_nas', 'failed', status_reason + '本地备份已保存。')
            stage = ''  # 后续归档或清理异常不覆盖已记录的同步结果。
            result.message_counts["nas_sync"] = 1 if ok else 0
            # NAS 端同样按保留策略清理，否则远端会无限堆积
            count, note = await asyncio.to_thread(prune_nas, remote_dir)
            print(f"[backup] NAS 清理：{note}", flush=True)
            result.message_counts["nas_pruned"] = count
            archive_sync = await asyncio.to_thread(sync_log_archive_to_nas)
            print(f"[backup] 长期日志归档 NAS 同步：{archive_sync.get('note', '')}", flush=True)
            result.message_counts["log_archive_synced"] = len(archive_sync.get("synced") or [])
        elif automatic:
            await record_task_status('backup', 'failed', '本地备份未完成。')
            await record_task_status('backup_nas', 'skipped', '本地备份未完成，未同步。')
        return result
    except Exception as exc:  # noqa: BLE001
        print(f"[backup] 本轮异常：{exc!r}", flush=True)
        if automatic and stage == 'backup':
            await record_task_status('backup', 'failed', '本地备份未完成。')
            await record_task_status('backup_nas', 'skipped', '本地备份未完成，未同步。')
        elif automatic and stage == 'backup_nas':
            await record_task_status('backup_nas', 'failed', '备份未完成 NAS 同步；本地备份已保存。')
        if result is not None and result.ok and result.path:
            return result
        return SnapshotResult(ok=False, error=repr(exc))


async def backup_loop(run_hour: int = BACKUP_RUN_HOUR, run_minute: int = BACKUP_RUN_MINUTE) -> None:
    """每天在指定时间跑一次备份。NAS 失败不影响下一轮，也不影响服务。

    服务启动时，若没有备份或最近一次早于昨天，立刻补一份。
    """
    # 启动补备份：开机晚了或关机过夜时，把缺的那次补上
    if needs_catchup():
        await _do_one_backup(reason="（启动补备份）", automatic=True)
    else:
        print("[backup] 最近备份仍在有效期内，无需补备份", flush=True)

    while True:
        await asyncio.sleep(_loop_sleep_seconds(run_hour=run_hour, run_minute=run_minute))
        await _do_one_backup(automatic=True)


async def run_backup_now(remote_dir: str = REMOTE_DIR) -> SnapshotResult:
    """立即执行一次备份（供手动触发 / 测试使用）。"""
    return await _do_one_backup(remote_dir=remote_dir, reason="（手动）")
