"""从备份包恢复 AionsHome 数据。

用法::

    # 列出可用备份
    python scripts/restore_backup.py --list

    # 恢复到默认位置（会先自动备份当前状态）
    python scripts/restore_backup.py --bundle aionshome-backup-20261112-030000.zip

    # 先向空临时目录恢复核对，不要整目录覆盖正式数据
    python scripts/restore_backup.py --bundle xxx.zip --target D:\\tmp\\restore_check

安全约束
--------
* 恢复前**必定**把当前的 chat.db 与状态文件另存一份（``--no-backup-current`` 可关闭，
  但强烈不建议）。
* 核心文件替换失败自动回退；异常中断留下恢复目录时，禁止带着混合状态启动。
* 解包时校验每个成员的路径，禁止 ``../`` 越界写入。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import tomllib
import zipfile
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from config import (  # noqa: E402
    DATA_DIR, LIVE_DATA_DIR, RESTORE_PENDING_DIR,
    DIGEST_ANCHOR_PATH, DIGEST_ANCHOR_BACKUP_PATH, _read_anchor_value,
)
from backup_attachments import (  # noqa: E402
    CONNOR_DIR,
    VISITOR_LOUNGE_DB,
    attachment_coverage,
    connor_uploads_dir,
    coverage_totals,
    visitor_lounge_db_path,
)
from backup_service import EXTRA_DBS, EXTRA_FILES, IDENTITY_FILES, _managed_db_arcnames, _snapshot_database  # noqa: E402

BACKUP_DIR = DATA_DIR / "backups"
# 单一来源：与 backup_service.EXTRA_FILES / EXTRA_DBS 保持一致，避免备份与恢复清单漂移。
STATE_FILES = EXTRA_FILES
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def list_bundles(backup_dir: Path | None = None) -> list[Path]:
    out_dir = Path(backup_dir) if backup_dir else BACKUP_DIR
    if not out_dir.exists():
        return []
    return sorted(out_dir.glob("aionshome-backup-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_members(archive: zipfile.ZipFile, target: Path) -> list[zipfile.ZipInfo]:
    """过滤出安全成员，拒绝绝对路径与 ``..`` 越界。"""
    safe = []
    base = target.resolve()
    for info in archive.infolist():
        name = info.filename.replace("\\", "/")
        if name.startswith("/") or ".." in Path(name).parts:
            print(f"  跳过可疑路径：{info.filename}")
            continue
        resolved = (base / name).resolve()
        if not resolved.is_relative_to(base):
            print(f"  跳过越界路径：{info.filename}")
            continue
        safe.append(info)
    return safe


def _is_sqlite_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _db_target_path(target: Path, db_name: str) -> Path:
    base = target.resolve()
    if db_name == VISITOR_LOUNGE_DB:
        return visitor_lounge_db_path(base, LIVE_DATA_DIR)
    return base / db_name


def _backup_db_file(src: Path, dst: Path) -> None:
    """优先用 SQLite 在线快照备份现有库（保留未刷盘 WAL），坏库或非 SQLite 时回退原样复制。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if _is_sqlite_file(src):
        try:
            _snapshot_database(src, dst)
            return
        except (sqlite3.Error, OSError):
            dst.unlink(missing_ok=True)
    shutil.copy2(src, dst)
    for suffix in _SQLITE_SIDECAR_SUFFIXES:
        sidecar = Path(f"{src}{suffix}")
        if sidecar.exists() and sidecar.is_file():
            shutil.copy2(sidecar, Path(f"{dst}{suffix}"))


def _verify_sqlite_file(path: Path) -> str | None:
    """只读校验恢复后的 SQLite 文件完整性（immutable=1 不在目标目录生成额外 -wal/-shm）。"""
    if not path.exists() or not path.is_file():
        return "文件不存在"
    if not _is_sqlite_file(path):
        return "不是有效的 SQLite 数据库文件"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro&immutable=1", uri=True)
        rows = con.execute("PRAGMA quick_check").fetchall()
        if rows != [("ok",)]:
            return f"quick_check 未通过：{rows[:3]}"
        return None
    except sqlite3.Error as exc:
        return repr(exc)
    finally:
        if con is not None:
            con.close()


def backup_current(target_data_dir: Path, stamp: str) -> Path | None:
    """把当前状态另存一份，恢复出错也能退回去。"""
    target_data_dir.mkdir(parents=True, exist_ok=True)
    out = target_data_dir / f"pre-restore-{stamp}"
    out.mkdir(parents=True)
    copied = False
    for db_name in _DB_FILENAMES:
        db = _db_target_path(target_data_dir, db_name)
        if db.exists() and db.is_file():
            _backup_db_file(db, out / db_name)
            copied = True
    for name in STATE_FILES:
        src = target_data_dir / name
        if src.exists() and src.is_file():
            dst = out / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied = True
    return out if copied else None


def verify_bundle(bundle: Path) -> dict:
    """校验包内 manifest 与各文件 sha256，并拦截重复成员覆盖风险。"""
    with zipfile.ZipFile(bundle) as archive:
        names = archive.namelist()
        if "manifest.json" not in names:
            raise SystemExit("备份包缺少 manifest.json，可能不是有效备份")
        name_counts: dict[str, int] = {}
        for member_name in names:
            name_counts[member_name] = name_counts.get(member_name, 0) + 1
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        problems = []
        for item in manifest.get("files", []):
            member = item.get("name")
            if not member or member not in names:
                problems.append(f"缺失成员：{member}")
                continue
            if name_counts.get(member, 0) > 1:
                problems.append(f"重复成员：{member}")
                continue
            digest = hashlib.sha256(archive.read(member)).hexdigest()
            if digest != item.get("sha256"):
                problems.append(f"校验不通过：{member}")
        manifest["_problems"] = problems
        return manifest


def _target_name_for(member: str) -> str:
    """把包内成员名映射到数据目录下的相对路径。

    备份包结构::

        chat.db                -> chat.db
        files/<name>           -> <name>          (状态文件散在数据目录根)
        uploads/...            -> uploads/...
        chats/...              -> chats/...
    """
    if member.startswith("files/"):
        return member[len("files/"):]
    return member


def _restored_path(target: Path, member: str) -> Path:
    base = target.resolve()
    if member.startswith(CONNOR_DIR + "/"):
        root = connor_uploads_dir(base, LIVE_DATA_DIR)
        path = root / member.removeprefix(CONNOR_DIR + "/")
    elif member == VISITOR_LOUNGE_DB:
        path = visitor_lounge_db_path(base, LIVE_DATA_DIR)
        root = path.parent
    else:
        root = base
        path = base / member
    if root.resolve() != root or not path.resolve().is_relative_to(root):
        raise ValueError("恢复成员的目的地超出允许的目录")
    return path


_DB_FILENAMES = (
    "chat.db",
    "system_logs.db",
    "system_logs_archive.db",
    *EXTRA_DBS,
)
_MANAGED = _managed_db_arcnames().union(STATE_FILES)
_ANCHORS = (DIGEST_ANCHOR_PATH.name, DIGEST_ANCHOR_BACKUP_PATH.name)
_DEFAULT_SERVER_PORT = 8080
# 会客室是独立进程（访客口 + 管理口），不随一键关闭停止；端口以其 config/visitor-lounge.toml 为准。
_DEFAULT_VISITOR_LOUNGE_PORTS = (8001, 8002)


class RestoreAborted(Exception):
    """恢复失败，附带目标状态及处理提示。"""


def _visitor_lounge_ports(lounge_db: Path) -> tuple[int, ...]:
    config_file = lounge_db.parent.parent / "config" / "visitor-lounge.toml"
    try:
        raw = tomllib.loads(config_file.read_text(encoding="utf-8"))
        ports = tuple(int(raw[section]["port"]) for section in ("visitor", "admin")
                      if isinstance(raw.get(section), dict) and "port" in raw[section])
    except (OSError, ValueError, TypeError, tomllib.TOMLDecodeError):
        ports = ()
    return ports or _DEFAULT_VISITOR_LOUNGE_PORTS


def _is_port_listening(host: str = "127.0.0.1", port: int = _DEFAULT_SERVER_PORT, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _server_targets_dir(target_data_dir: Path, *, live_data_dir: Path | None = None) -> bool:
    resolved_target = target_data_dir.resolve()
    configured = Path(live_data_dir if live_data_dir is not None else DATA_DIR).resolve()
    repo_default = (BASE_DIR / "data").resolve()
    # 测试隔离下本机 8080 若在线服务，它绑定的是仓库默认 data/，不阻止指向临时沙箱的恢复测试
    if "unittest" in sys.modules or "pytest" in sys.modules:
        return live_data_dir is not None and resolved_target == configured
    return resolved_target in {configured, repo_default}


def _find_running_server_conflict(
    target_data_dir: Path,
    *,
    port: int = _DEFAULT_SERVER_PORT,
    live_data_dir: Path | None = None,
    bundle_members: frozenset[str] | set[str] = frozenset(),
) -> str | None:
    """服务仍在监听且恢复目标即服务数据目录时拦截恢复，避免空闲无句柄时原地覆盖运行中的库。

    备份包带会客室库且恢复会写到正式会客室目录时，会客室服务也必须已停止。
    """
    if not _server_targets_dir(target_data_dir, live_data_dir=live_data_dir):
        return None
    if _is_port_listening("127.0.0.1", port):
        return (
            f"检测到本机 {port} 端口仍有 AionsHome 服务在运行，且恢复目标为当前数据目录（{target_data_dir}），"
            "请先关闭服务（一键关闭AionsHome.bat）后再恢复"
        )
    if VISITOR_LOUNGE_DB in bundle_members:
        lounge_db = _db_target_path(target_data_dir, VISITOR_LOUNGE_DB)
        if lounge_db != target_data_dir.resolve() / VISITOR_LOUNGE_DB:
            for lounge_port in _visitor_lounge_ports(lounge_db):
                if _is_port_listening("127.0.0.1", lounge_port):
                    return (
                        f"检测到会客室服务仍在运行（本机 {lounge_port} 端口），本次恢复会覆盖会客室数据库，"
                        "请先停止会客室后再恢复"
                    )
    return None


def _find_locked_db_files(target_data_dir: Path, db_names: tuple[str, ...] = _DB_FILENAMES) -> list[str]:
    """在覆盖目标目录前预检目标库及其 WAL/SHM/JOURNAL 是否被占用或加锁，避免只覆盖到一半失败。"""
    locked: list[str] = []
    for name in db_names:
        db_path = _db_target_path(target_data_dir, name)
        db_locked = False
        for suffix in ("", *_SQLITE_SIDECAR_SUFFIXES):
            p = Path(f"{db_path}{suffix}")
            if not p.exists() or not p.is_file():
                continue
            try:
                with open(p, "r+b"):
                    pass
                os.replace(p, p)
            except OSError:
                locked.append(p.name)
                if suffix == "":
                    db_locked = True
        if db_path.exists() and db_path.is_file() and not db_locked:
            try:
                with open(db_path, "rb") as fh:
                    header = fh.read(16)
            except OSError:
                locked.append(name)
                continue
            if header == b"SQLite format 3\x00":
                con: sqlite3.Connection | None = None
                try:
                    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=rw", uri=True, timeout=0.05)
                    con.execute("BEGIN IMMEDIATE")
                    con.execute("ROLLBACK")
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if "locked" in msg or "busy" in msg:
                        locked.append(name)
                except sqlite3.DatabaseError:
                    # 损坏库本身正是常见恢复场景，不因 page 损坏阻断覆盖
                    pass
                finally:
                    if con is not None:
                        try:
                            con.close()
                        except Exception:
                            pass
    return locked


def _pair_digest_anchors(target: Path, copies: list[tuple[Path, Path, str]], warnings: list[str]) -> None:
    """只从本包取进度；单份好值同时作为主值与回退值，不能捡到目标库的另一份。"""
    anchors = {rel: src for src, _, rel in copies if rel in _ANCHORS}
    good = {rel: src for rel, src in anchors.items() if _read_anchor_value(src) is not None}
    if not good:
        if any((target / name).exists() for name in _ANCHORS):
            raise RestoreAborted("包内缺少可用的整理锚点，不能沿用目标进度。请先恢复到空目录核对，目标目录未改动")
        warnings.append("包内没有可用的整理锚点；将按库内来源覆盖登记去重。若旧库缺少登记，整理前请核对历史进度。")
    elif len(good) == 1:
        name, src = next(iter(good.items()))
        other = next(rel for rel in _ANCHORS if rel != name)
        copies[:] = [item for item in copies if item[2] != other]
        copies.append((src, _restored_path(target, other), other))
        warnings.append(f"使用包内 {name} 同步恢复整理锚点及其备用值")


def _retire_holding(holding: Path, *, installed: bool) -> None:
    """先原子解除启动拦截，再清理旧件。清理不属于替换事务。"""
    status = "核心文件已全部换入" if installed else "核心文件已回退"
    suffix = "installed" if installed else "rolled-back"
    retired = holding.with_name(f".restore-{suffix}-{datetime.now():%Y%m%d-%H%M%S-%f}")
    try:
        holding.rename(retired)
    except OSError as exc:
        print(f"警告：{status}，暂存目录无法改名（{exc}），仍拦截启动。解除占用后按恢复说明执行 recover_pending。")
        return
    try:
        shutil.rmtree(retired)
    except OSError as exc:
        print(f"警告：{status}，仅清理失败（{exc}），不影响启动。待清理：{retired}")


def _rollback_files(target: Path) -> None:
    """仅处理本次实际动过的受管文件。逐件退还可重入，不依赖进程内的撤销列表。"""
    holding = target / RESTORE_PENDING_DIR
    for name in (*_DB_FILENAMES, *STATE_FILES):
        suffixes = ("", *_SQLITE_SIDECAR_SUFFIXES) if name in _DB_FILENAMES else ("",)
        for suffix in suffixes:
            rel = name + suffix
            old, added = holding / rel, holding / ".new" / rel
            existed, created = old.exists(), added.exists()
            if not existed and not created:
                continue
            record = old if existed else added
            if (existed and created) or not record.is_file() or record.resolve() != record:
                raise RestoreAborted(f"回退记录异常，保留原件并继续阻止启动：{rel}")
            # 会客室库及其副文件在正式布局下不在主数据目录。
            dst = Path(f"{_restored_path(target, name)}{suffix}")
            if existed:
                if dst.exists():
                    old.replace(dst)
                else:
                    old.rename(dst)
            else:
                dst.unlink(missing_ok=True)
                added.unlink()


def recover_pending(target: Path) -> None:
    """停服应急入口：已提交的只解除拦截，未提交的继续退回原件。"""
    target = Path(target).resolve()
    holding = target / RESTORE_PENDING_DIR
    added = holding / ".new"
    if added.resolve() != added or not added.is_dir():
        raise RestoreAborted("缺少可识别的恢复现场，不能判断哪些文件是新建的，请保留现场核对。")
    conflict = _find_running_server_conflict(target, bundle_members=set(_DB_FILENAMES))
    if conflict:
        raise RestoreAborted(conflict)
    installed = (holding / ".installed").is_file()
    if not installed:
        _rollback_files(target)
    _retire_holding(holding, installed=installed)
    if holding.exists():
        raise RestoreAborted("暂存目录仍被占用，尚未解除启动拦截。")
    print("已解除拦截：保留已换入的核心文件。" if installed else "已解除拦截：核心文件已回退。")


def _install_files(target: Path, pending: list[tuple[Path, Path, str]], staged_rels: set[str]) -> None:
    """先持久记录原件或原先不存在的事实，再替换；进程中断后仍可按同一规则回退。"""
    target = target.resolve()
    holding = target / RESTORE_PENDING_DIR
    holding.mkdir()  # 必须独占，不能复用上次中断的原件。

    def keep(dst: Path, rel: str) -> None:
        if dst.exists():
            if not dst.is_file():
                raise OSError(f"恢复目标不是文件：{rel}")
            old = holding / rel
            old.parent.mkdir(parents=True, exist_ok=True)
            dst.rename(old)
        else:
            added = holding / ".new" / rel
            added.parent.mkdir(parents=True, exist_ok=True)
            added.touch(exist_ok=False)

    try:
        (holding / ".new").mkdir()
        for tmp, dst, rel in pending:
            if rel in _DB_FILENAMES:
                for suffix in _SQLITE_SIDECAR_SUFFIXES:
                    if rel + suffix not in staged_rels:
                        keep(Path(f"{dst}{suffix}"), rel + suffix)
            if rel in _MANAGED:
                keep(dst, rel)
            os.replace(tmp, dst)
        (holding / ".installed").touch(exist_ok=False)
    except KeyboardInterrupt:
        print("恢复中断，已保留现场并阻止启动。请按恢复说明执行 recover_pending。")
        raise
    except OSError as exc:
        try:
            _rollback_files(target)
        except (OSError, ValueError, RestoreAborted) as rollback_error:
            raise RestoreAborted(
                f"替换失败（{exc}），回退也失败（{rollback_error}）。已阻止启动，保留原件：{holding}。"
                "排除故障后按恢复说明执行 recover_pending。"
            ) from rollback_error
        _retire_holding(holding, installed=False)
        raise RestoreAborted(f"替换失败（{exc}），核心数据库与配置已回退；已替换的媒体可能保留") from exc
    _retire_holding(holding, installed=True)


def extract_bundle(bundle: Path, target: Path, preserve_dir: Path | None = None) -> dict:
    """解包到目标目录，返回 manifest。

    先解到临时目录再搬过去 —— manifest.json 只是元数据，不该留在数据目录里。
    """
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aionshome-restore-") as staging:
        staging_dir = Path(staging)
        try:
            with zipfile.ZipFile(bundle) as archive:
                safe = _safe_members(archive, staging_dir)
                archive.extractall(staging_dir, members=safe)
        except (OSError, zipfile.BadZipFile) as exc:
            raise RestoreAborted(f"解包到临时目录失败（{type(exc).__name__}），目标目录未改动") from exc

        manifest: dict = {}
        manifest_path = staging_dir / "manifest.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        # 先检查所有目的地，再覆盖目标文件。
        copies = []
        destinations = set()
        managed_names = {Path(name): name for name in _MANAGED}
        for info in safe:
            member = info.filename.replace("\\", "/")
            if member == "manifest.json":
                continue
            src = staging_dir / member
            if not src.is_file():
                continue
            rel = _target_name_for(member)
            try:
                dst = _restored_path(target, rel)
            except ValueError as exc:
                raise RestoreAborted(f"{exc}（{rel}），目标目录未改动") from exc
            if (dst in destinations or Path(rel).parts[0].lower().startswith((".restore-", "pre-restore-"))
                    or managed_names.get(Path(rel), rel) != rel):
                raise RestoreAborted(f"重复或保留的恢复路径：{rel}，目标目录未改动")
            destinations.add(dst)
            copies.append((src, dst, rel))
        listed = {item.get("name") for item in manifest.get("files", []) if isinstance(item, dict)}
        restore_warnings: list[str] = []
        for src, _, rel in copies:
            if (rel in _ANCHORS or rel in IDENTITY_FILES) and src.relative_to(staging_dir).as_posix() not in listed:
                raise RestoreAborted(f"关键状态未登记在备份清单：{rel}，目标目录未改动")
        _pair_digest_anchors(target, copies, restore_warnings)
        staged_rels = {rel for _, _, rel in copies}
        for name, label in IDENTITY_FILES.items():
            if name not in staged_rels and (target / name).exists():
                raise RestoreAborted(f"包内缺少{label}，不能混用目标旧配置。请先恢复到空目录核对，目标目录未改动")
        manifest["_restored_rels"] = sorted(staged_rels)

        # 覆盖前先校验包内数据库：manifest 登记的在线快照坏了就整体拒绝；
        # 旧版包里随目录裸拷、未登记的库只提示，不阻断主库恢复。
        if "chat.db" not in staged_rels or "chat.db" not in listed:
            raise RestoreAborted("备份缺少已校验的主库，目标目录未改动")
        if any("chat.db" + suffix in staged_rels for suffix in _SQLITE_SIDECAR_SUFFIXES):
            raise RestoreAborted("主库快照不应带独立日志副文件，目标目录未改动")
        for db_name in _DB_FILENAMES:
            if db_name not in staged_rels:
                continue
            err = _verify_sqlite_file(staging_dir / db_name)
            if err is None:
                continue
            if db_name == "chat.db" or db_name in listed:
                raise RestoreAborted(f"备份包内的 {db_name} 完整性校验失败（{err}），目标目录未改动")
            restore_warnings.append(f"{db_name}（旧版备份按目录原样打包）完整性校验未通过：{err}")
        manifest["_restore_warnings"] = restore_warnings
        try:
            con = sqlite3.connect((staging_dir / "chat.db").as_uri() + "?mode=ro&immutable=1", uri=True)
            try:
                con.execute("SELECT 1 FROM messages LIMIT 1")
            finally:
                con.close()
        except sqlite3.Error as exc:
            raise RestoreAborted(f"主库消息表无法读取，目标目录未改动：{exc}") from exc

        for src, dst, rel in copies:
            if preserve_dir is not None and rel.startswith(CONNOR_DIR + "/") and dst.is_file():
                old = _restored_path(preserve_dir, rel)
                old.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, old)

        # 两阶段写入：先把全部文件复制成目标旁的临时文件（失败时目标原样不动），
        # 再逐个原子替换，不留下写到一半的库或附件。
        pending: list[tuple[Path, Path, str]] = []
        current: Path | None = None
        try:
            for src, dst, rel in copies:
                dst.parent.mkdir(parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(dir=dst.parent, suffix=".restore-tmp")
                current = Path(name)
                os.close(fd)
                shutil.copy2(src, current)
                pending.append((current, dst, rel))
                current = None
        except OSError as exc:
            for tmp, _, _ in pending:
                tmp.unlink(missing_ok=True)
            if current is not None:
                current.unlink(missing_ok=True)
            raise RestoreAborted(f"复制恢复文件失败（{type(exc).__name__}），目标目录未改动") from exc

        try:
            _install_files(target, pending, staged_rels)
        finally:
            for tmp, _, _ in pending:
                tmp.unlink(missing_ok=True)
        return manifest


def bundle_reader_problem(bundle: Path) -> str | None:
    """备份库要求的最低读者版本高于本版代码时拒绝恢复：旧代码读新格式数据会越权或冒名。"""
    import database
    import schema_meta

    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(bundle) as archive:
        if "chat.db" not in archive.namelist():
            return None
        copy = Path(tmp) / "chat.db"
        with archive.open("chat.db") as src, open(copy, "wb") as dst:
            shutil.copyfileobj(src, dst)
        con = sqlite3.connect(f"file:{copy.as_posix()}?mode=ro", uri=True)
        try:
            required = schema_meta.min_reader_sync(con)
        finally:
            con.close()
    if required > database.SCHEMA_VERSION:
        return (f"这份备份要求结构版本不低于 {required} 的代码读取，当前代码为 {database.SCHEMA_VERSION}；"
                "请先切换到兼容版本再恢复。")
    return None


def restore(
    bundle: Path,
    target_data_dir: Path,
    do_backup_current: bool = True,
    force: bool = False,
    log_archive_dir: Path | None = None,
) -> int:
    bundle = Path(bundle)
    if not bundle.is_file():
        print(f"请指定备份 ZIP 文件（pre-restore-* 是恢复前的文件副本，不是备份包）：{bundle}")
        return 1

    target_data_dir = Path(target_data_dir)
    if (target_data_dir / RESTORE_PENDING_DIR).exists():
        print("上次恢复仍有暂存目录，请保持停服，按恢复说明执行 recover_pending，勿直接删除标记。")
        return 1
    # 目标目录非空是常态 —— 恢复到线上数据目录时本来就有一堆数据。
    # 这里不拦，靠"恢复前先把当前状态另存一份"来兜底。
    if force:
        print("注意：--force 模式，目标目录现有内容将被覆盖")

    print(f"校验备份包：{bundle.name}")
    manifest = verify_bundle(bundle)
    problems = manifest.get("_problems") or []
    if problems:
        print("校验发现问题：")
        for item in problems:
            print(f"  - {item}")
        return 1
    print(f"  完整性校验通过，共 {len(manifest.get('files', []))} 个文件")

    reader_problem = bundle_reader_problem(bundle)
    if reader_problem:
        print(reader_problem)
        return 1

    bundle_members = {item.get("name") for item in manifest.get("files", []) if isinstance(item, dict)}
    server_conflict = _find_running_server_conflict(target_data_dir, bundle_members=bundle_members)
    if server_conflict:
        print(server_conflict)
        return 1

    locked_files = _find_locked_db_files(target_data_dir)
    if locked_files:
        print(f"目标数据库正在被占用或锁定（{', '.join(locked_files)}），请先关闭运行中的服务后再恢复")
        return 1

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    saved = None
    if do_backup_current:
        try:
            saved = backup_current(target_data_dir, stamp)
        except (OSError, sqlite3.Error) as exc:
            print(f"恢复前备份失败，未开始替换：{exc}")
            return 1
        if saved:
            print(f"已备份当前状态到：{saved}")

    print(f"解包到：{target_data_dir}")
    preserve_dir = target_data_dir / f"pre-restore-{stamp}" if do_backup_current else None
    try:
        extracted = extract_bundle(bundle, target_data_dir, preserve_dir)
    except RestoreAborted as exc:
        print(f"恢复已中止：{exc}")
        return 1
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"解包或恢复文件失败：{exc}。请保留现场，按《发布、回退与恢复》核对，勿整目录覆盖。")
        return 1
    db_file = target_data_dir / "chat.db"
    if not db_file.exists():
        print("解包后未找到 chat.db，恢复中止")
        return 1

    # 校验恢复出来的主库与辅助库均完整可读
    chat_err = _verify_sqlite_file(db_file)
    if chat_err:
        print(f"恢复后的主数据库完整性校验失败：{chat_err}")
        return 1
    try:
        con = sqlite3.connect(f"file:{db_file.resolve().as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            count = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001
        print(f"恢复后的数据库无法打开：{exc!r}")
        return 1

    manifest_file_names = {
        item.get("name") for item in extracted.get("files", []) if isinstance(item, dict)
    }
    verified_extra_dbs: list[str] = []
    for db_name in EXTRA_DBS:
        if db_name not in manifest_file_names:
            continue
        restored_extra = _db_target_path(target_data_dir, db_name)
        err = _verify_sqlite_file(restored_extra)
        if err:
            print(f"恢复后的辅助数据库 {db_name} 完整性校验失败：{err}")
            return 1
        verified_extra_dbs.append(db_name)

    restored_log_db = target_data_dir / "system_logs.db"
    restored_archive_db = target_data_dir / "system_logs_archive.db"
    archive_count = None
    replayed_outbox = 0
    merged_archive_bundles = 0

    archive_source_dir = Path(log_archive_dir) if log_archive_dir else (bundle.parent / "log-archive")
    if archive_source_dir.exists() and archive_source_dir.is_dir():
        archive_zips = sorted(archive_source_dir.glob("system-logs-archive-*.zip"))
        if archive_zips:
            # 仅当目标归档库本身损坏或非 SQLite（如恢复坏库）时才清理重建；有效库直接保留其余月份做幂等合并
            if restored_archive_db.exists():
                archive_valid = False
                con_chk: sqlite3.Connection | None = None
                try:
                    with open(restored_archive_db, "rb") as fh:
                        header = fh.read(16)
                    if header == b"SQLite format 3\x00":
                        con_chk = sqlite3.connect(f"file:{restored_archive_db.as_posix()}?mode=ro", uri=True)
                        con_chk.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
                        archive_valid = True
                except Exception:
                    archive_valid = False
                finally:
                    if con_chk is not None:
                        try:
                            con_chk.close()
                        except Exception:
                            pass
                if not archive_valid:
                    for suffix in ("", "-wal", "-shm"):
                        stale = Path(f"{restored_archive_db}{suffix}")
                        if stale.exists():
                            stale.unlink()
            try:
                from system_logs_archive import merge_archive_bundle_into_db
                for arc_zip in archive_zips:
                    merge_archive_bundle_into_db(
                        arc_zip,
                        log_db_path=restored_log_db,
                        archive_db_path=restored_archive_db,
                    )
                    merged_archive_bundles += 1
            except Exception as exc:  # noqa: BLE001
                print(f"合并长期日志归档分片失败：{exc!r}")
                return 1

    if restored_log_db.exists():
        try:
            con = sqlite3.connect(str(restored_log_db))
            try:
                con.execute("SELECT COUNT(*) FROM logs").fetchone()
            finally:
                con.close()
            from system_logs_archive import drain_outbox
            replayed_outbox = drain_outbox(log_db_path=restored_log_db, archive_db_path=restored_archive_db)
        except Exception as exc:  # noqa: BLE001
            print(f"恢复后的系统日志库校验失败：{exc!r}")
            return 1
    if restored_archive_db.exists():
        try:
            con = sqlite3.connect(str(restored_archive_db))
            try:
                has_arc = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='log_archive'"
                ).fetchone()
                archive_count = int(con.execute("SELECT COUNT(*) FROM log_archive").fetchone()[0]) if has_arc else 0
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001
            print(f"恢复后的长期归档库无法打开：{exc!r}")
            return 1

    print(f"恢复完成：messages 表 {count} 条，chat.db {db_file.stat().st_size / 1024 / 1024:.1f} MB")
    if verified_extra_dbs:
        print(f"  已校验辅助数据库（{len(verified_extra_dbs)} 个）：{', '.join(verified_extra_dbs)}")
    for skipped in extracted.get("skipped_dbs") or []:
        if isinstance(skipped, dict):
            print(f"  警告：备份时跳过可选数据库 {skipped.get('name')}（{skipped.get('error', '')}）")
    for reason in extracted.get("incomplete_reasons") or []:
        print(f"  警告：这份备份不完整，{reason}")
    for item in extracted.get("_restore_warnings") or []:
        print(f"  警告：{item}")
    # 旧包或快照失败时缺的受管库与状态文件不删除目标现有文件，明确列出以免误当成同一时间点
    restored_rels = set(extracted.get("_restored_rels") or [])
    kept = [name for name in (*EXTRA_DBS, *STATE_FILES)
            if name not in restored_rels
            and (_db_target_path(target_data_dir, name) if name in EXTRA_DBS
                 else target_data_dir / name).is_file()]
    if kept:
        print(f"  注意：备份包未包含以下 {len(kept)} 项，目标目录现有文件保持原样（不属于本次备份时间点）："
              + "、".join(kept))
    def file_available(member: str) -> bool:
        try:
            return _restored_path(target_data_dir, member).is_file()
        except (ValueError, OSError):
            return False

    coverage = attachment_coverage(db_file, file_available)
    present, missing = coverage_totals(coverage)
    print(f"  聊天附件（去重）：可找到 {present} 个，缺失 {missing} 个，"
          f"无法解析的记录 {coverage['unreadable_rows']} 条")
    for route, counts in coverage["routes"].items():
        if counts["missing"]:
            print(f"  警告：{route} 有 {counts['missing']} 个附件引用找不到文件")
    if archive_count is not None:
        print(
            f"  长期日志归档：{archive_count} 条"
            f"（合并月度分片 {merged_archive_bundles} 个，补传 Outbox {replayed_outbox} 条）"
        )
    if extracted.get("message_counts"):
        print(f"  备份时统计：{extracted['message_counts']}")
    if extracted.get("system_log_counts"):
        print(f"  备份时日志统计：{extracted['system_log_counts']}")
        expected_arc = extracted["system_log_counts"].get("archived_logs")
        if expected_arc is not None and (archive_count or 0) < int(expected_arc):
            print(
                f"  警告：恢复后的长期日志归档条数（{archive_count or 0}）少于备份清单记录（{int(expected_arc)}），"
                "可能缺少部分月度分片"
            )
    if (target_data_dir / RESTORE_PENDING_DIR).exists():
        print("核心文件已全部换入，暂存目录仍未解锁，暂勿启动。")
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="恢复 AionsHome 聊天数据备份")
    parser.add_argument("--list", action="store_true", help="列出可用备份包")
    parser.add_argument("--bundle", help="要恢复的备份包路径")
    parser.add_argument("--target", help="恢复目标数据目录（默认恢复到当前 DATA_DIR）")
    parser.add_argument("--no-backup-current", action="store_true", help="恢复前不备份当前状态")
    parser.add_argument("--force", action="store_true", help="目标目录非空时也继续")
    parser.add_argument("--log-archive-dir", help="长期运行日志月度归档分片目录（默认查找备份包旁 log-archive/）")
    args = parser.parse_args()

    if args.list or not args.bundle:
        bundles = list_bundles()
        if not bundles:
            print(f"没有找到备份包（目录：{BACKUP_DIR}）")
            return 0
        print(f"可用备份（目录：{BACKUP_DIR}）：")
        for path in bundles:
            size = path.stat().st_size / 1024 / 1024
            stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            print(f"  {path.name}  {size:8.1f} MB  {stamp}")
        if not args.bundle:
            print("\n用 --bundle <文件名> 执行恢复")
        return 0

    target = Path(args.target) if args.target else Path(DATA_DIR)
    if target == Path(DATA_DIR):
        print(f"将恢复到真实数据目录：{target}")
        print("（若只是想检查备份内容，请加 --target 指定临时目录）")
    return restore(
        Path(args.bundle),
        target,
        do_backup_current=not args.no_backup_current,
        force=args.force,
        log_archive_dir=Path(args.log_archive_dir) if args.log_archive_dir else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
