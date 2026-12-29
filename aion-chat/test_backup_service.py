"""聊天数据自动备份的测试。

覆盖重点：
* SQLite 在线快照在**写入进行中**也能拿到一致性副本（这是不能用 copy 的原因）
* 备份包结构完整，manifest 与 sha256 对得上
* digest_anchor.json 与 chat.db 一起进包（两个锚点不能错位）
* 保留策略按 daily/weekly/monthly 分槽位
* NAS 同步失败不抛异常、不影响本地备份
* 恢复脚本能还原数据，且拒绝越界路径
"""

import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import ssl
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from email.message import Message
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import backup_service
from scripts import restore_backup


def _make_db(path: Path, rows: int = 5) -> None:
    """造一个最小可用的聊天库。"""
    con = sqlite3.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS messages "
            "(id TEXT PRIMARY KEY, conv_id TEXT, role TEXT, content TEXT, created_at REAL)"
        )
        con.execute("CREATE TABLE IF NOT EXISTS chatroom_messages (id TEXT PRIMARY KEY, room_id TEXT, content TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY, content TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, title TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS chatroom_rooms (id TEXT PRIMARY KEY, title TEXT)")
        for i in range(rows):
            con.execute(
                "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?)",
                (f"m{i}", "conv1", "user", f"内容{i}", 1700000000.0 + i),
            )
        con.commit()
    finally:
        con.close()


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-test-")
        self.root = Path(self.tmp.name)
        self.db = self.root / "chat.db"
        _make_db(self.db, rows=8)
        self.backup_dir = self.root / "backups"

    def tearDown(self):
        self.tmp.cleanup()

    def test_snapshot_produces_valid_bundle(self):
        result = backup_service.create_snapshot(
            source_db=self.db, backup_dir=self.backup_dir
        )
        self.assertTrue(result.ok, result.error)
        self.assertTrue(result.path.exists())
        self.assertGreater(result.size_bytes, 0)

        with zipfile.ZipFile(result.path) as archive:
            names = archive.namelist()
            self.assertIn("chat.db", names)
            self.assertIn("manifest.json", names)
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["format"], 1)
            self.assertEqual(manifest["message_counts"]["private_messages"], 8)

            # manifest 里登记的文件必须都在包里，且 sha256 对得上
            for item in manifest["files"]:
                self.assertIn(item["name"], names)
                digest = hashlib.sha256(archive.read(item["name"])).hexdigest()
                self.assertEqual(digest, item["sha256"], f"校验失败：{item['name']}")

    def test_snapshot_database_is_readable_and_complete(self):
        result = backup_service.create_snapshot(
            source_db=self.db, backup_dir=self.backup_dir
        )
        self.assertTrue(result.ok, result.error)
        with zipfile.ZipFile(result.path) as archive:
            archive.extract("chat.db", self.root / "unpacked")
        con = sqlite3.connect(str(self.root / "unpacked" / "chat.db"))
        try:
            count = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(count, 8)

    def test_snapshot_is_consistent_while_writing(self):
        """写入进行中取快照，得到的副本必须能打开且内容自洽。

        这是不能用 shutil.copy 的根本原因：copy 可能拿到写了一半的库。
        """
        stop = threading.Event()
        errors = []

        def writer():
            con = sqlite3.connect(str(self.db))
            i = 0
            try:
                while not stop.is_set():
                    i += 1
                    con.execute(
                        "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?)",
                        (f"w{i}", "conv1", "user", "x" * 200, 1700000000.0 + i),
                    )
                    con.commit()
                    time.sleep(0.002)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                con.close()

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        try:
            time.sleep(0.05)
            result = backup_service.create_snapshot(
                source_db=self.db, backup_dir=self.backup_dir
            )
        finally:
            stop.set()
            thread.join(timeout=5)

        self.assertTrue(result.ok, result.error)
        self.assertFalse(errors, f"写入线程出错：{errors}")
        with zipfile.ZipFile(result.path) as archive:
            archive.extract("chat.db", self.root / "unpacked2")
        con = sqlite3.connect(str(self.root / "unpacked2" / "chat.db"))
        try:
            # 快照必须能被正常读取，且行数不少于初始的 8 条
            count = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(integrity, "ok")
        self.assertGreaterEqual(count, 8)

    def test_snapshot_includes_digest_anchor_with_database(self):
        """digest_anchor.json 必须与 chat.db 一起进包。

        主私聊锚点是 JSON 文件、聊天室锚点在数据库里，两者必须同时间点，
        否则两个 digest 会错位（一个前进一个没前进）。
        """
        with patch.object(backup_service, "DATA_DIR", self.root):
            (self.root / "digest_anchor.json").write_text(
                json.dumps({"last_digest_ts": 1700000000.0}), encoding="utf-8"
            )
            result = backup_service.create_snapshot(
                source_db=self.db, backup_dir=self.backup_dir
            )
        self.assertTrue(result.ok, result.error)
        with zipfile.ZipFile(result.path) as archive:
            self.assertIn("files/digest_anchor.json", archive.namelist())
            anchor = json.loads(archive.read("files/digest_anchor.json").decode("utf-8"))
            self.assertEqual(anchor["last_digest_ts"], 1700000000.0)

    def test_snapshot_missing_database_fails_cleanly(self):
        result = backup_service.create_snapshot(
            source_db=self.root / "nope.db", backup_dir=self.backup_dir
        )
        self.assertFalse(result.ok)
        self.assertIn("数据库不存在", result.error)

    def test_snapshot_no_temp_files_left_behind(self):
        backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        leftovers = [p.name for p in self.backup_dir.iterdir() if p.name.startswith(".tmp-")]
        self.assertEqual(leftovers, [], f"残留临时文件：{leftovers}")


class PruneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-prune-")
        self.backup_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make(self, name: str, mtime: float) -> Path:
        path = self.backup_dir / name
        path.write_bytes(b"x" * 10)
        os.utime(path, (mtime, mtime))
        return path

    def test_prune_keeps_recent_daily_backups(self):
        """连续 20 天的日备：最近 KEEP_DAILY 份必须全留。"""
        now = time.time()
        paths = []
        for i in range(20):
            paths.append(self._make(f"aionshome-backup-{i}.zip", now - i * 86400))
        backup_service.prune_backups(self.backup_dir, now=now)
        remaining = {p.name for p in self.backup_dir.glob("aionshome-backup-*.zip")}
        # 最新的 14 份（i=0..13）必须都在
        for i in range(backup_service.KEEP_DAILY):
            self.assertIn(f"aionshome-backup-{i}.zip", remaining, f"第 {i} 份不该被删")

    def test_prune_keeps_weekly_and_monthly_history(self):
        """长期存档不能被清光：跨周、跨月的旧备份要各留一份。"""
        now = time.time()
        # 每 40 天一份，横跨约 400 天（覆盖多周多月）
        for i in range(10):
            self._make(f"aionshome-backup-{i}.zip", now - i * 40 * 86400)
        backup_service.prune_backups(self.backup_dir, now=now)
        remaining = list(self.backup_dir.glob("aionshome-backup-*.zip"))
        self.assertGreaterEqual(len(remaining), 2, "跨月的历史备份应保留若干份")

    def test_prune_is_idempotent(self):
        now = time.time()
        for i in range(20):
            self._make(f"aionshome-backup-{i}.zip", now - i * 86400)
        first = backup_service.prune_backups(self.backup_dir, now=now)
        second = backup_service.prune_backups(self.backup_dir, now=now)
        self.assertTrue(first, "首轮应有清理")
        self.assertEqual(len(second), 0, "第二次清理不该再删东西")

    def test_select_keep_set_bounds_total(self):
        """长期日备下保留份数必须有上限，不能无限增长。"""
        now = time.time()
        entries = [(f"aionshome-backup-{i}.zip", now - i * 86400) for i in range(730)]
        keep = backup_service.select_keep_set(entries, now=now)
        self.assertLessEqual(len(keep), backup_service.KEEP_DAILY + backup_service.KEEP_WEEKLY + backup_service.KEEP_MONTHLY)
        self.assertGreater(len(keep), 0)

    def test_select_keep_set_keeps_newest(self):
        now = time.time()
        entries = [(f"aionshome-backup-{i}.zip", now - i * 86400) for i in range(5)]
        keep = backup_service.select_keep_set(entries, now=now)
        self.assertIn("aionshome-backup-0.zip", keep)

    def test_select_keep_set_empty(self):
        self.assertEqual(backup_service.select_keep_set([], now=time.time()), set())


class BackupScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_loop_waits_for_next_1300_shanghai_slot(self):
        tz = ZoneInfo("Asia/Shanghai")
        for hour, minute, expected in ((12, 59, 60), (13, 1, 23 * 3600 + 59 * 60)):
            with self.subTest(hour=hour, minute=minute), patch.object(
                backup_service, "datetime", wraps=datetime,
            ) as clock, patch.object(backup_service, "needs_catchup", return_value=False), patch.object(
                backup_service.asyncio, "sleep", new_callable=AsyncMock, side_effect=asyncio.CancelledError,
            ) as sleep, patch.object(backup_service, "_do_one_backup", new_callable=AsyncMock) as backup:
                clock.now.return_value = datetime(2026, 11, 29, hour, minute, tzinfo=tz)
                with self.assertRaises(asyncio.CancelledError):
                    await backup_service.backup_loop()
                clock.now.assert_called_once_with(tz)
                sleep.assert_awaited_once_with(expected)
                backup.assert_not_awaited()


class CatchupTests(unittest.TestCase):
    """关机 / 服务未运行时，错过预定时间点的补备份逻辑。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-catchup-")
        self.backup_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make(self, name: str, mtime: float) -> Path:
        path = self.backup_dir / name
        path.write_bytes(b"x" * 10)
        os.utime(path, (mtime, mtime))
        return path

    def _at(self, day_offset: int, hour: int) -> float:
        """相对今天第 day_offset 天、hour 点的 Unix 时间戳。"""
        tz = ZoneInfo("Asia/Shanghai")
        today = datetime.now(tz).date()
        target = datetime.combine(today + timedelta(days=day_offset), datetime.min.time(), tz)
        return target.replace(hour=hour).timestamp()

    def test_no_backup_at_all_needs_catchup(self):
        self.assertTrue(backup_service.needs_catchup(backup_dir=self.backup_dir))

    def test_todays_backup_does_not_need_catchup(self):
        """今天已经备过 —— 不该重复备份。"""
        self._make("aionshome-backup-today.zip", self._at(0, 13))
        self.assertFalse(backup_service.needs_catchup(now=self._at(0, 14), backup_dir=self.backup_dir))

    def test_yesterdays_backup_does_not_need_catchup(self):
        """昨天备过、今天还没到 13 点 —— 属于正常情况，不补。"""
        self._make("aionshome-backup-yesterday.zip", self._at(-1, 13))
        self.assertFalse(backup_service.needs_catchup(now=self._at(0, 12), backup_dir=self.backup_dir))

    def test_two_days_old_backup_needs_catchup(self):
        """关机一整夜、隔天才开机 —— 必须补一份。"""
        self._make("aionshome-backup-old.zip", self._at(-2, 13))
        self.assertTrue(backup_service.needs_catchup(backup_dir=self.backup_dir))

    def test_latest_snapshot_time_picks_newest(self):
        now = time.time()
        self._make("aionshome-backup-a.zip", now - 5000)
        newest = self._make("aionshome-backup-b.zip", now - 100)
        latest = backup_service.latest_snapshot_time(self.backup_dir)
        self.assertAlmostEqual(latest, newest.stat().st_mtime, delta=2)

    def test_latest_snapshot_time_empty_dir(self):
        self.assertEqual(backup_service.latest_snapshot_time(self.backup_dir), 0.0)

    def test_latest_snapshot_date(self):
        self._make("aionshome-backup-today.zip", self._at(0, 3))
        got = backup_service.latest_snapshot_date(self.backup_dir)
        self.assertEqual(got, datetime.now(ZoneInfo("Asia/Shanghai")).date())


class NasSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-nas-")
        self.bundle = Path(self.tmp.name) / "aionshome-backup-test.zip"
        self.bundle.write_bytes(b"payload")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_credential_returns_failure_not_exception(self):
        with patch.object(backup_service, "load_webdav_credential", return_value=None):
            ok, detail = backup_service.upload_to_nas(self.bundle, "x")
        self.assertFalse(ok)
        self.assertIn("凭据", detail)

    def test_http_and_malformed_endpoints_are_rejected_before_request(self):
        for endpoint in ("http://nas.invalid/dav", "https:///dav", "https://nas.invalid:abc/dav",
                         "https://u:p@nas.invalid/dav", "https://nas.invalid/dav?query"):
            with self.subTest(endpoint=endpoint), patch.object(backup_service, "WebDavClient") as client:
                with patch.object(backup_service, "load_webdav_credential", return_value=("u", "p", endpoint)):
                    ok, detail = backup_service.upload_to_nas(self.bundle, "dir")
                self.assertFalse(ok)
                self.assertIn("HTTPS", detail)
                client.assert_not_called()

    def test_certificate_and_hostname_verification_remain_enabled(self):
        client = backup_service.WebDavClient("https://localhost/dav", "u", "p")
        self.assertTrue(client._context.check_hostname)
        self.assertEqual(client._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(client._is_lan())

    def test_probe_failure_stops_without_retry_or_put(self):
        errors = [
            (urllib.error.HTTPError("https://localhost/dav/", 401, "", {}, io.BytesIO()), "认证被拒"),
            (urllib.error.URLError(ConnectionRefusedError()), "无法连接"),
            (urllib.error.URLError(ssl.SSLCertVerificationError("untrusted certificate")), "证书校验失败"),
        ]
        for error, expected in errors:
            with self.subTest(expected=expected), patch.object(
                urllib.request.OpenerDirector, "open", side_effect=error
            ) as request:
                ok, detail = backup_service.upload_to_nas(self.bundle, "dir", "https://localhost/dav", "u", "p")
                self.assertFalse(ok)
                self.assertIn(expected, detail)
                request.assert_called_once()
                self.assertEqual(request.call_args.args[0].get_method(), "PROPFIND")

    def test_redirect_does_not_contact_target(self):
        for target in ("http://localhost/other", "https://other.invalid/dav"):
            with self.subTest(target=target):
                headers = Message()
                headers["Location"] = target
                response = urllib.response.addinfourl(io.BytesIO(), headers, "https://localhost/dav/", 302)
                response.msg = "Found"
                with patch.object(urllib.request.HTTPSHandler, "https_open", return_value=response) as https, patch.object(
                    urllib.request.HTTPHandler, "http_open", side_effect=AssertionError("HTTP 请求不应发出")
                ) as http:
                    ok, detail = backup_service.upload_to_nas(self.bundle, "dir", "https://localhost/dav", "u", "p")
                self.assertFalse(ok)
                self.assertIn("重定向", detail)
                https.assert_called_once()
                http.assert_not_called()

    def test_only_confirmed_put_counts_as_success(self):
        endpoint = "https://localhost/mounted/dav"
        for failure in (None, urllib.error.URLError(ConnectionResetError()),
                        urllib.error.URLError(ssl.SSLCertVerificationError("hostname mismatch"))):
            calls = []

            def request(req, *, timeout):
                calls.append((req.get_method(), req.full_url))
                status = {"PROPFIND": 207, "MKCOL": 201, "PUT": 201}[req.get_method()]
                if req.get_method() == "PUT":
                    self.assertEqual(req.data.read(), self.bundle.read_bytes())
                    self.assertEqual(req.get_header("Content-length"), str(self.bundle.stat().st_size))
                    if failure:
                        raise failure
                response = io.BytesIO()
                response.status = status
                return response

            with self.subTest(failure=failure), patch.object(urllib.request.OpenerDirector, "open", side_effect=request):
                ok, detail = backup_service.upload_to_nas(self.bundle, "dir", endpoint + "/", "u", "p")
                self.assertEqual(ok, failure is None)
                if failure:
                    expected = "证书校验失败" if isinstance(failure.reason, ssl.SSLCertVerificationError) else "无法连接"
                    self.assertIn(expected, detail)
                else:
                    self.assertEqual(detail, endpoint + "/dir/" + self.bundle.name)
                self.assertEqual(calls, [
                    ("PROPFIND", endpoint + "/"), ("MKCOL", endpoint + "/dir"),
                    ("PROPFIND", endpoint + "/dir"), ("PUT", endpoint + "/dir/" + self.bundle.name),
                ])

    def test_prune_nas_without_credential_is_safe(self):
        with patch.object(backup_service, "load_webdav_credential", return_value=None):
            count, note = backup_service.prune_nas("dir")
        self.assertEqual(count, 0)
        self.assertIn("凭据", note)

    def test_prune_stops_on_auth_failure(self):
        with patch.object(backup_service, "WebDavClient") as client:
            client.return_value.probe.return_value = 401
            count, note = backup_service.prune_nas("dir", "https://nas.invalid/dav", "u", "p")
        self.assertEqual(count, 0)
        self.assertIn("认证被拒", note)
        client.assert_called_once()
        client.return_value.ensure_dir.assert_not_called()

    def test_prune_nas_deletes_excess_files(self):
        """远端超过保留份数的要被删掉 —— 否则 NAS 会无限堆积。"""
        now = time.time()
        entries = [
            (f"aionshome-backup-{i}.zip", now - i * 86400) for i in range(40)
        ]

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.base_url = "https://nas.invalid/dav"

            def probe(self):
                return 207

            def ensure_dir(self, path):
                return True

            def list_files_with_mtime(self, path):
                return entries

            def delete(self, path):
                name = path.split("/")[-1]
                entries[:] = [e for e in entries if e[0] != name]
                return True

        with patch.object(backup_service, "WebDavClient", FakeClient), patch.object(
            backup_service, "load_webdav_credential", return_value=("u", "p", "https://nas.invalid/dav")
        ):
            count, note = backup_service.prune_nas("dir", now=now)

        self.assertGreater(count, 0, "超出的远端备份应被删除")
        keep = backup_service.select_keep_set(entries, now=now)
        self.assertEqual(len(entries), len(keep))

    def test_credential_roundtrip_in_windows_credential_manager(self):
        """凭据能写进 Windows 凭据管理器并读回来。

        必须用临时目标名 —— 直接写生产目标名会覆盖用户真实的 NAS 凭据。
        """
        import backup_service as module

        temp_target = module.CRED_TARGET + "|test://roundtrip"
        original = module.CRED_TARGET
        module.CRED_TARGET = temp_target
        try:
            ok = module.save_webdav_credential(
                "backup-test-user", "backup-test-pass", "http://example.invalid/dav"
            )
            if not ok:
                self.skipTest("当前环境无法写入 Windows 凭据管理器")
            cred = module.load_webdav_credential()
            self.assertIsNotNone(cred)
            username, password, base = cred
            self.assertEqual(username, "backup-test-user")
            self.assertEqual(password, "backup-test-pass")
            self.assertEqual(base, "http://example.invalid/dav")
        finally:
            module.CRED_TARGET = original
            self._delete_credential(temp_target)

    @staticmethod
    def _delete_credential(target: str) -> None:
        """清理测试写入的凭据条目，避免残留污染真实凭据库。"""
        try:
            import win32cred  # type: ignore

            for item in win32cred.CredEnumerate(None, 0):
                if (item.get("TargetName") or "").startswith(target):
                    win32cred.CredDelete(item["TargetName"], item["Type"])
        except Exception:
            pass


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-restore-")
        self.root = Path(self.tmp.name)
        self.db = self.root / "chat.db"
        _make_db(self.db, rows=6)
        self.backup_dir = self.root / "backups"

    def tearDown(self):
        self.tmp.cleanup()

    def _make_bundle(self) -> Path:
        result = backup_service.create_snapshot(
            source_db=self.db, backup_dir=self.backup_dir
        )
        self.assertTrue(result.ok, result.error)
        return result.path

    def test_daybook_progress_and_setting_roundtrip(self):
        settings = {"ai_prompt_capabilities": {"life_diary": True}}
        (self.root / "settings.json").write_text(json.dumps(settings), "utf8")
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE life_diary_jobs(source_id TEXT, model_output TEXT);
                INSERT INTO life_diary_jobs VALUES ('private:demo', 'pending-plan');
                CREATE TABLE life_diary_fragments(source_ids TEXT);
                INSERT INTO life_diary_fragments VALUES ('private:demo');
                CREATE TABLE life_diary_state(key TEXT, value TEXT);
                INSERT INTO life_diary_state VALUES ('last_daily_run', '2024-02-29');
            """)
        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        target = self.root / "restored"
        self.assertEqual(restore_backup.restore(bundle, target, do_backup_current=False), 0)
        self.assertEqual(json.loads((target / "settings.json").read_text("utf8")), settings)
        with contextlib.closing(sqlite3.connect(target / "chat.db")) as db:
            self.assertEqual(db.execute("SELECT j.model_output, s.value FROM life_diary_jobs j "
                                        "JOIN life_diary_fragments f ON f.source_ids=j.source_id "
                                        "JOIN life_diary_state s ON s.key='last_daily_run'").fetchone(),
                             ("pending-plan", "2024-02-29"))

    def test_resident_registry_must_match_database_cut(self):
        registry = self.root / "residents.json"
        snapshot = backup_service._snapshot_database
        data = {"residents": [{"id": "814ada32-2e3a-4bc2-9f13-bd9ea88d791e", "name": "小满"}]}

        def register_before_snapshot(source, target):
            registry.write_text(json.dumps(data), encoding="utf-8")
            snapshot(source, target)

        with patch.object(backup_service, "DATA_DIR", self.root):
            for initial in (None, '{"residents": []}'):
                if initial is not None:
                    registry.write_text(initial, encoding="utf-8")
                with patch.object(backup_service, "_snapshot_database", register_before_snapshot):
                    result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
                self.assertFalse(result.ok)
                self.assertIn("居民登记", result.error)
                self.assertFalse(list(self.backup_dir.glob("*.zip")))
            bundle = self._make_bundle()
        target = self.root / "restored"
        self.assertEqual(restore_backup.restore(bundle, target, do_backup_current=False), 0)
        self.assertEqual(json.loads((target / "residents.json").read_text("utf-8")), data)

    def test_anonymous_cut_rejects_start_and_reveal_then_roundtrips_visible_identity(self):
        import config
        import group_anonymous as anonymous
        import group_room_options as options

        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("ALTER TABLE chatroom_messages ADD COLUMN sender TEXT")
            db.execute("ALTER TABLE chatroom_messages ADD COLUMN seq INTEGER")
            db.execute("INSERT INTO chatroom_messages VALUES ('before', 'g', 'old', 'connor', 1)")
            db.commit()

        snapshot = backup_service._snapshot_database
        def racing_snapshot(src, dst):
            if src == self.db:
                if reveal:
                    anonymous.reveal_anonymous("g", 2)
                else:
                    anonymous.start_anonymous("g", ("aion", "connor"), 1)
                    with contextlib.closing(sqlite3.connect(src)) as db:
                        db.execute("INSERT INTO chatroom_messages VALUES ('during', 'g', 'sample', 'connor', 2)")
                        db.commit()
            snapshot(src, dst)

        with patch.object(config, "DATA_DIR", self.root), patch.object(backup_service, "DATA_DIR", self.root):
            for reveal in (False, True):
                out = self.backup_dir / str(reveal)
                with patch.object(backup_service, "_snapshot_database", racing_snapshot):
                    result = backup_service.create_snapshot(source_db=self.db, backup_dir=out)
                self.assertFalse(result.ok)
                self.assertIn("匿名", result.error)
                self.assertEqual(list(out.iterdir()), [])
                if not reveal:
                    alias = anonymous.get_active_session("g")["aliases"]["connor"]
                target = self.root / f"restored-{reveal}"
                self.assertEqual(restore_backup.restore(self._make_bundle(), target), 0)
                with patch.object(config, "DATA_DIR", target), contextlib.closing(sqlite3.connect(target / "chat.db")) as db:
                    db.row_factory = sqlite3.Row
                    opt = options.get_room_options("g")
                    before, during = [anonymous.mask_message_for_client(dict(row), opt)
                                      for row in db.execute("SELECT * FROM chatroom_messages ORDER BY seq")]
                    self.assertEqual(before["sender"], "connor")
                    if reveal:
                        self.assertEqual(during["sender"], "connor")
                        self.assertEqual(during["revealed_anonymous_alias"], alias)
                    else:
                        self.assertEqual(during["sender"], f"anon:{alias}")

    def test_legacy_backup_cannot_mix_in_unrelated_target_identities(self):
        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        for name in ("residents.json", "group_room_options.json"):
            target = self.root / name.replace(".", "-")
            target.mkdir()
            (target / name).write_text("{}", encoding="utf-8")
            _make_db(target / "chat.db", rows=2)
            before = (target / "chat.db").read_bytes()
            self.assertEqual(restore_backup.restore(bundle, target), 1)
            self.assertEqual((target / "chat.db").read_bytes(), before)
            self.assertEqual((target / name).read_text(encoding="utf-8"), "{}")

    def test_unlisted_identity_or_anchor_cannot_supplement_a_verified_bundle(self):
        for name in ("group_room_options.json", "residents.json", "digest_anchor.json.bak"):
            with patch.object(backup_service, "DATA_DIR", self.root):
                bundle = self._make_bundle()
            with zipfile.ZipFile(bundle, "a") as archive:
                archive.writestr("files/" + name, "{}")
            target = self.root / "target"
            self.assertEqual(restore_backup.restore(bundle, target, do_backup_current=False), 1)
            self.assertFalse((target / "chat.db").exists())

    def test_restore_roundtrip_preserves_messages(self):
        bundle = self._make_bundle()
        target = self.root / "restored"
        code = restore_backup.restore(bundle, target, do_backup_current=False)
        self.assertEqual(code, 0)
        con = sqlite3.connect(str(target / "chat.db"))
        try:
            count = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(count, 6)

    def test_restore_backs_up_current_state_first(self):
        bundle = self._make_bundle()
        target = self.root / "live"
        target.mkdir()
        (target / "chat.db").write_bytes(b"old-db")
        code = restore_backup.restore(bundle, target, do_backup_current=True)
        self.assertEqual(code, 0)
        pre = list(target.glob("pre-restore-*"))
        self.assertEqual(len(pre), 1, "恢复前应留一份当前状态")
        self.assertTrue((pre[0] / "chat.db").exists())

    def test_failed_install_restores_old_database_registry_and_newly_created_files(self):
        import residents

        actor = "814ada32-2e3a-4bc2-9f13-bd9ea88d791e"
        def registry(name):
            return json.dumps({"residents": [{"id": actor, "name": name}]})

        (self.root / "residents.json").write_text(registry("新名"), encoding="utf-8")
        (self.root / "digest_anchor.json").write_text('{"last_digest_ts": 12}', encoding="utf-8")
        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        for preserve in (True, False):
            target = self.root / str(preserve)
            target.mkdir()
            _make_db(target / "chat.db", rows=2)
            roster = target / "residents.json"
            roster.write_text(registry("原名"), encoding="utf-8")
            old = (target / "chat.db").read_bytes()
            replace = os.replace
            def fail(src, dst):
                if Path(dst) == roster and str(src).endswith(".restore-tmp"):
                    self.assertNotEqual((target / "chat.db").read_bytes(), old)
                    raise PermissionError("名册被占用")
                return replace(src, dst)

            with patch.object(os, "replace", fail):
                self.assertEqual(restore_backup.restore(bundle, target, preserve), 1)
            self.assertEqual((target / "chat.db").read_bytes(), old)
            self.assertEqual(residents.load_directory(roster).require(actor), actor)
            self.assertEqual(residents.load_directory(roster).history(actor).name, "原名")
            self.assertFalse((target / "digest_anchor.json").exists())
            self.assertFalse(list(target.rglob("*.restore-tmp")))
            self.assertEqual(len(list(target.glob("pre-restore-*/chat.db"))), int(preserve))
            self.assertEqual(restore_backup.restore(bundle, target, preserve), 0)
            self.assertEqual(residents.load_directory(roster).history(actor).name, "新名")
            with contextlib.closing(sqlite3.connect(target / "chat.db")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 6)

    def test_restore_rolls_back_database_sidecars_and_preserves_failed_rollback(self):
        (self.root / "worldbook.json").write_text("{}", encoding="utf-8")
        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        replace = os.replace
        for fail_undo in (False, True):
            target = self.root / f"sidecars-{fail_undo}"
            target.mkdir()
            (target / "chat.db").write_bytes(b"old")
            (target / "chat.db-journal").write_bytes(b"old-journal")
            def fail(src, dst):
                if Path(dst).name == "worldbook.json" or (fail_undo and Path(src) == holding / "chat.db"):
                    raise PermissionError("故障注入")
                return replace(src, dst)

            holding = target / restore_backup.RESTORE_PENDING_DIR
            with patch.object(os, "replace", fail):
                self.assertEqual(restore_backup.restore(bundle, target, do_backup_current=False), 1)
            self.assertEqual(holding.exists(), fail_undo)
            previous = holding if fail_undo else target
            self.assertEqual((previous / "chat.db").read_bytes(), b"old")
            self.assertEqual((previous / "chat.db-journal").read_bytes(), b"old-journal")
            if fail_undo:
                restore_backup.recover_pending(target)
                self.assertEqual((target / "chat.db").read_bytes(), b"old")
                self.assertEqual((target / "chat.db-journal").read_bytes(), b"old-journal")
                self.assertFalse(holding.exists())

    def test_cleanup_error_cannot_turn_a_completed_install_or_rollback_into_mixed_data(self):
        (self.root / "residents.json").write_text('{"residents":[]}', encoding="utf-8")
        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        replace, rmtree = os.replace, shutil.rmtree
        for rollback in (False, True):
            target = self.root / f"cleanup-{rollback}"
            target.mkdir()
            _make_db(target / "chat.db", rows=2)

            def install(src, dst):
                if rollback and Path(dst).name == "residents.json":
                    raise PermissionError("模拟名册拒写")
                return replace(src, dst)

            def cleanup(path, *args, **kwargs):
                if Path(path).parent == target:
                    raise PermissionError("模拟清理占用")
                return rmtree(path, *args, **kwargs)

            out = io.StringIO()
            with patch.object(os, "replace", install), patch.object(shutil, "rmtree", cleanup), contextlib.redirect_stdout(out):
                code = restore_backup.restore(bundle, target)
            self.assertEqual(code, int(rollback), out.getvalue())
            self.assertIn("已回退" if rollback else "已全部换入", out.getvalue())
            self.assertIn("模拟清理占用", out.getvalue())
            self.assertNotIn("可能已部分替换", out.getvalue())
            if not rollback:
                self.assertIn("恢复完成：messages 表 6 条", out.getvalue())
            self.assertFalse((target / restore_backup.RESTORE_PENDING_DIR).exists())
            with contextlib.closing(sqlite3.connect(target / "chat.db")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2 if rollback else 6)
            with patch.object(backup_service, "DATA_DIR", target):
                self.assertTrue(backup_service.create_snapshot(source_db=target / "chat.db", backup_dir=target / "backups").ok)
            self.assertEqual(restore_backup.restore(bundle, target), 0)

    def test_locked_holding_can_be_released_without_undoing_success(self):
        target = self.root / "occupied"
        target.mkdir()
        _make_db(target / "chat.db", rows=2)
        holding = target / restore_backup.RESTORE_PENDING_DIR
        rename = Path.rename

        def occupied(src, dst):
            if src == holding:
                raise PermissionError("目录占用")
            return rename(src, dst)

        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        out = io.StringIO()
        with patch.object(Path, "rename", occupied), contextlib.redirect_stdout(out):
            self.assertEqual(restore_backup.restore(bundle, target), 1)
        self.assertIn("已全部换入", out.getvalue())
        self.assertIn("仍拦截启动", out.getvalue())
        self.assertIn("messages 表 6 条", out.getvalue())
        self.assertTrue(holding.exists())
        restore_backup.recover_pending(target)
        self.assertFalse(holding.exists())
        with contextlib.closing(sqlite3.connect(target / "chat.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 6)
        pre, = target.glob("pre-restore-*")
        self.assertEqual(restore_backup.restore(pre, target), 1)

    def test_emergency_does_not_guess_which_files_were_new_in_legacy_holding(self):
        target = self.root / "legacy"
        holding = target / restore_backup.RESTORE_PENDING_DIR
        holding.mkdir(parents=True)
        (holding / "chat.db").write_bytes(b"old")
        (target / "chat.db").write_bytes(b"new")
        with self.assertRaises(restore_backup.RestoreAborted):
            restore_backup.recover_pending(target)
        self.assertEqual((target / "chat.db").read_bytes(), b"new")
        self.assertEqual((holding / "chat.db").read_bytes(), b"old")

    def test_emergency_undo_keeps_unmanaged_assets_and_restores_external_database(self):
        target = self.root / "layout" / "aion-chat" / "data"
        target.mkdir(parents=True)
        _make_db(target / "chat.db", rows=2)
        lounge = self.root / "layout" / "AionsHome-Visitor-Lounge" / "data" / "visitor-lounge.sqlite3"
        lounge.parent.mkdir(parents=True)
        lounge.write_bytes(b"original")
        Path(f"{lounge}-journal").write_bytes(b"original-journal")
        for rel in ("security_access/keep", "uploads/keep", "backups/keep", "residents.json"):
            path = target / rel
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"keep")
        before = {path: path.read_bytes() for path in (self.root / "layout").rglob("*") if path.is_file()}
        _make_db(self.root / lounge.name, rows=3)
        (self.root / "digest_anchor.json").write_text('{"last_digest_ts": 10}', encoding="utf-8")
        (self.root / "residents.json").write_text('{"residents":[]}', encoding="utf-8")
        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        replace = os.replace

        def interrupt(src, dst):
            if Path(dst) == target / "residents.json":
                raise KeyboardInterrupt
            return replace(src, dst)

        with patch.object(restore_backup, "LIVE_DATA_DIR", target):
            with patch.object(os, "replace", interrupt), self.assertRaises(KeyboardInterrupt):
                restore_backup.restore(bundle, target, do_backup_current=False)
            self.assertTrue((target / "digest_anchor.json").exists())
            self.assertNotEqual(lounge.read_bytes(), b"original")
            restore_backup.recover_pending(target)
        after = {path: path.read_bytes() for path in (self.root / "layout").rglob("*") if path.is_file()}
        self.assertEqual(after, before)

    def test_interrupted_install_blocks_startup_before_opening_a_mixed_database(self):
        import config
        import database

        target = self.root / "interrupted"
        (self.root / "residents.json").write_text('{"residents":[]}', encoding="utf-8")
        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        replace = os.replace
        def interrupt(src, dst):
            if Path(dst) == target / "residents.json":
                raise KeyboardInterrupt
            return replace(src, dst)

        with patch.object(os, "replace", interrupt), self.assertRaises(KeyboardInterrupt):
            restore_backup.restore(bundle, target)
        db_path = target / "chat.db"
        before = db_path.read_bytes()
        with patch.multiple(config, DATA_DIR=target, DB_PATH=db_path), patch.object(database, "DB_PATH", db_path):
            with self.assertRaisesRegex(RuntimeError, "恢复未完成"):
                asyncio.run(database.init_db())
            self.assertFalse(backup_service.create_snapshot(source_db=db_path, backup_dir=target / "backups").ok)
        self.assertEqual(restore_backup.restore(bundle, target), 1)
        self.assertEqual(db_path.read_bytes(), before)
        restore_backup.recover_pending(target)
        self.assertFalse(db_path.exists(), "原先没有主库，不能把新库留在旧状态里")
        self.assertFalse((target / restore_backup.RESTORE_PENDING_DIR).exists())
        self.assertEqual(restore_backup.restore(bundle, target), 0)

    def test_missing_pair_cannot_inherit_either_target_anchor_even_with_force(self):
        import config

        with patch.object(backup_service, "DATA_DIR", self.root):
            bundle = self._make_bundle()
        for suffix in ("", ".bak"):
            target = self.root / ("older" + suffix)
            target.mkdir()
            _make_db(target / "chat.db", rows=2)
            before = (target / "chat.db").read_bytes()
            primary = target / "digest_anchor.json"
            backup = target / "digest_anchor.json.bak"
            (backup if suffix else primary).write_text('{"last_digest_ts":9999999999}', encoding="utf-8")
            with patch.multiple(config, DIGEST_ANCHOR_PATH=primary, DIGEST_ANCHOR_BACKUP_PATH=backup):
                self.assertEqual(restore_backup.restore(bundle, target, do_backup_current=False, force=True), 1)
                self.assertEqual(config.load_digest_anchor(), 9999999999)
            self.assertEqual((target / "chat.db").read_bytes(), before)

    def test_all_bundled_anchors_invalid_preserves_target_database_and_progress(self):
        import config

        target = self.root / "existing"
        target.mkdir()
        _make_db(target / "chat.db", rows=2)
        primary = target / "digest_anchor.json"
        backup = target / "digest_anchor.json.bak"
        primary.write_text('{"last_digest_ts":200}', encoding="utf-8")
        backup.write_text('{"last_digest_ts":100}', encoding="utf-8")
        before = {p.name: p.read_bytes() for p in target.iterdir()}
        (self.root / primary.name).write_text("{", encoding="utf-8")
        for with_backup in (False, True):
            with self.subTest(with_backup=with_backup), patch.object(backup_service, "DATA_DIR", self.root):
                if with_backup:
                    (self.root / backup.name).write_text('{"last_digest_ts":"NaN"}', encoding="utf-8")
                bundle = self._make_bundle()
                self.assertEqual(restore_backup.verify_bundle(bundle)["_problems"], [])
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = restore_backup.restore(bundle, target, do_backup_current=False, force=True)
                self.assertEqual(code, 1, out.getvalue())
                self.assertIn("缺少可用的整理锚点", out.getvalue())
                self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()}, before)
                with patch.multiple(config, DIGEST_ANCHOR_PATH=primary, DIGEST_ANCHOR_BACKUP_PATH=backup):
                    self.assertEqual(config.load_digest_anchor(), 200)

    def test_restore_anchor_pair_never_falls_back_to_target_progress(self):
        import config

        for index, (main, previous, expected, fallback) in enumerate((
            (20, 10, 20, 10), (20, None, 20, 20), (None, 10, 10, 10), ("broken", 10, 10, 10),
        )):
            target = self.root / f"pair-{index}"
            target.mkdir()
            for name, value in (("digest_anchor.json", main), ("digest_anchor.json.bak", previous)):
                (target / name).write_text('{"last_digest_ts":9999999999}', encoding="utf-8")
                path = self.root / name
                if value is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(json.dumps({"last_digest_ts": value}), encoding="utf-8")
            with patch.object(backup_service, "DATA_DIR", self.root):
                bundle = self._make_bundle()
            self.assertEqual(restore_backup.restore(bundle, target), 0)
            primary = target / "digest_anchor.json"
            with patch.multiple(config, DIGEST_ANCHOR_PATH=primary,
                                DIGEST_ANCHOR_BACKUP_PATH=target / "digest_anchor.json.bak"):
                self.assertEqual(config.load_digest_anchor(), expected)
                primary.write_text("{", encoding="utf-8")
                self.assertEqual(config.load_digest_anchor(), fallback)
                config.save_digest_anchor(30)
                self.assertEqual(config.load_digest_anchor(), 30)

    def test_restore_refuses_nonempty_target_without_force(self):
        bundle = self._make_bundle()
        target = self.root / "live"
        target.mkdir()
        (target / "something.txt").write_text("x", encoding="utf-8")
        code = restore_backup.restore(bundle, target, do_backup_current=False)
        self.assertEqual(code, 0, "恢复覆盖是预期行为，不应因为目录非空而拒绝")

    def test_restore_rejects_path_traversal(self):
        """打包里如果有 ../ 越界成员，恢复时必须拒绝写出。"""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        bundle = self.backup_dir / "evil.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("manifest.json", json.dumps({"format": 1, "files": []}))
            archive.writestr("../escaped.txt", "pwned")
        target = self.root / "evil_target"
        restore_backup.restore(bundle, target, do_backup_current=False)
        self.assertFalse((self.root / "escaped.txt").exists(), "越界文件不应被写出")
        self.assertFalse((target.parent / "escaped.txt").exists())

    def test_verify_bundle_detects_tampering(self):
        bundle = self._make_bundle()
        manifest = restore_backup.verify_bundle(bundle)
        self.assertEqual(manifest.get("_problems"), [])

        # 篡改包内文件后校验必须报错
        tampered = self.backup_dir / "tampered.zip"
        with zipfile.ZipFile(bundle) as src, zipfile.ZipFile(tampered, "w") as dst:
            for item in src.infolist():
                data = src.read(item.filename)
                if item.filename == "chat.db":
                    data = data + b"tampered"
                dst.writestr(item, data)
        bad = restore_backup.verify_bundle(tampered)
        self.assertTrue(bad.get("_problems"), "被篡改的包应报告校验失败")


class LogArchiveBackupConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-log-arc-")
        self.root = Path(self.tmp.name)
        self.db = self.root / "chat.db"
        _make_db(self.db, rows=4)
        self.log_db = self.root / "system_logs.db"
        self.archive_db = self.root / "system_logs_archive.db"
        self.backup_dir = self.root / "backups"

    def tearDown(self):
        self.tmp.cleanup()

    def test_snapshot_syncs_pending_outbox_and_restores_archive_consistently(self):
        import system_logs
        import system_logs_archive as arc

        with (
            patch.object(system_logs, "LOG_DB_PATH", self.log_db),
            patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", self.archive_db),
            patch.object(system_logs, "_broadcast", return_value=None),
        ):
            # 1) 先正常写一条归档日志，再手动写入一条仅停留在 Outbox、尚未写入归档库的待处理任务
            system_logs.save_log({
                "log_id": "arc_done_1",
                "model": "gpt-b",
                "started_at": 1700000100.0,
                "status": "success",
                "output_text": "已落盘归档",
            })
            with arc.connect_cache(self.log_db) as ldb:
                arc.enqueue_outbox_task(
                    ldb,
                    "arc_pending_outbox_2",
                    json.dumps(
                        {
                            "log_id": "arc_pending_outbox_2",
                            "model": "gpt-b",
                            "started_at": 1700000200.0,
                            "status": "success",
                            "output_text": "快照前仍在 Outbox 的日志",
                        },
                        ensure_ascii=False,
                    ),
                )

            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
            self.assertTrue(result.ok, result.error)
            manifest = restore_backup.verify_bundle(result.path)
            self.assertEqual(manifest.get("_problems"), [])
            file_names = [f["name"] for f in manifest["files"]]
            self.assertIn("system_logs.db", file_names)
            # 长期归档已解耦出主备份包，改由独立月度分片同步到 NAS
            self.assertNotIn("system_logs_archive.db", file_names)
            # 快照前已同步 Outbox，两条都必须一致进入归档库统计
            self.assertEqual(manifest["system_log_counts"]["archived_logs"], 2)
            self.assertEqual(manifest["system_log_counts"]["outbox_pending"], 0)

            # 导出当月/对应月份分片到备份包旁 log-archive/，验证 restore 自动合并恢复
            months = arc.list_archive_months(log_db_path=self.log_db, archive_db_path=self.archive_db)
            self.assertEqual(len(months), 1)
            log_archive_dir = self.backup_dir / "log-archive"
            arc.export_month_archive_bundle(
                months[0]["month"],
                log_archive_dir / f"system-logs-archive-{months[0]['month']}.zip",
                sealed=True,
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
            )

        # 目标目录先放旧状态，验证恢复前备份旧日志且恢复后归档完整可读
        target = self.root / "live"
        target.mkdir()
        (target / "chat.db").write_bytes(b"old-chat")
        (target / "system_logs.db").write_bytes(b"old-logs")
        (target / "system_logs_archive.db").write_bytes(b"old-archive")

        code = restore_backup.restore(result.path, target, do_backup_current=True)
        self.assertEqual(code, 0)
        pre_dirs = list(target.glob("pre-restore-*"))
        self.assertEqual(len(pre_dirs), 1)
        self.assertTrue((pre_dirs[0] / "system_logs.db").exists())
        self.assertTrue((pre_dirs[0] / "system_logs_archive.db").exists())

        d1 = arc.get_archive_log_detail(
            "arc_done_1",
            log_db_path=target / "system_logs.db",
            archive_db_path=target / "system_logs_archive.db",
        )
        d2 = arc.get_archive_log_detail(
            "arc_pending_outbox_2",
            log_db_path=target / "system_logs.db",
            archive_db_path=target / "system_logs_archive.db",
        )
        self.assertIsNotNone(d1)
        self.assertIsNotNone(d2)
        self.assertEqual(d2["output_text"], "快照前仍在 Outbox 的日志")

    def test_restore_replays_pending_outbox_rows_from_snapshot(self):
        """即使历史备份包中意外带有未消费的 Outbox 记录，恢复时也会自动补齐到长期归档库。"""
        import system_logs_archive as arc

        with arc.connect_archive(self.archive_db, log_db_path=self.log_db) as adb:
            adb.execute(
                "INSERT INTO archive_meta (key, value) VALUES ('coverage_start_ts', '1700000100.0')"
            )
        with arc.connect_cache(self.log_db) as ldb:
            arc.enqueue_outbox_task(
                ldb,
                "arc_from_outbox_restore",
                json.dumps(
                    {
                        "log_id": "arc_from_outbox_restore",
                        "model": "gpt-restore",
                        "started_at": 1700000300.0,
                        "status": "success",
                        "output_text": "恢复补消费成功",
                    },
                    ensure_ascii=False,
                ),
            )
        # 构造一个直接拷贝双库（绕过正常 create_snapshot）的模拟异常备份包，验证 restore 的兜底补处理
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        bundle = self.backup_dir / "outbox-only.zip"
        files_meta = []
        with zipfile.ZipFile(bundle, "w") as zf:
            for name, p in [
                ("chat.db", self.db),
                ("system_logs.db", self.log_db),
                ("system_logs_archive.db", self.archive_db),
            ]:
                data = p.read_bytes()
                zf.writestr(name, data)
                files_meta.append({
                    "name": name,
                    "size_bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                })
            zf.writestr("manifest.json", json.dumps({"format": 1, "files": files_meta}))

        target = self.root / "restored"
        code = restore_backup.restore(bundle, target, do_backup_current=False)
        self.assertEqual(code, 0)
        got = arc.get_archive_log_detail(
            "arc_from_outbox_restore",
            log_db_path=target / "system_logs.db",
            archive_db_path=target / "system_logs_archive.db",
        )
        self.assertIsNotNone(got)
        self.assertEqual(got["output_text"], "恢复补消费成功")

    def test_monthly_nas_archive_sync_skips_unchanged_sealed_and_updates_current_month(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import system_logs

        tz = ZoneInfo("Asia/Shanghai")
        oct_ts = datetime(2026, 10, 15, 12, 0, tzinfo=tz).timestamp()
        nov_ts1 = datetime(2026, 11, 10, 12, 0, tzinfo=tz).timestamp()
        nov_ts2 = datetime(2026, 11, 15, 12, 0, tzinfo=tz).timestamp()
        now_ts = datetime(2026, 11, 16, 3, 0, tzinfo=tz).timestamp()

        remote_store: dict[str, bytes] = {}
        put_calls: list[str] = []

        class _FakeWebDavClient:
            last_error = ""

            def __init__(self, base_url, username, password):
                self.base_url = base_url.rstrip("/")

            def probe(self):
                return 207

            def ensure_dir(self, remote_dir):
                return True

            def list_files_with_mtime(self, remote_path):
                prefix = remote_path.rstrip("/") + "/"
                return [
                    (k[len(prefix):], 1700000000.0)
                    for k in remote_store
                    if k.startswith(prefix)
                ]

            def put_file(self, path, file_path, timeout=300):
                put_calls.append(path)
                remote_store[path] = Path(file_path).read_bytes()
                return True

        stage_dir = self.backup_dir / "log-archive"
        with (
            patch.object(system_logs, "LOG_DB_PATH", self.log_db),
            patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", self.archive_db),
            patch.object(system_logs, "_broadcast", return_value=None),
            patch.object(backup_service, "WebDavClient", _FakeWebDavClient),
        ):
            system_logs.save_log({"log_id": "m_oct_1", "model": "m", "started_at": oct_ts, "status": "success"})
            system_logs.save_log({"log_id": "m_nov_1", "model": "m", "started_at": nov_ts1, "status": "success"})

            res1 = backup_service.sync_log_archive_to_nas(
                local_dir=stage_dir,
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
                base_url="https://nas.invalid/dav",
                username="u",
                password="p",
                now=now_ts,
            )
            self.assertTrue(res1["ok"], res1)
            self.assertEqual(res1["synced"], ["2026-10", "2026-11"])
            self.assertEqual(len(put_calls), 2)

            # 第二轮无变化：两个月均跳过，不重复上传
            res2 = backup_service.sync_log_archive_to_nas(
                local_dir=stage_dir,
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
                base_url="https://nas.invalid/dav",
                username="u",
                password="p",
                now=now_ts,
            )
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(res2["synced"], [])
            self.assertEqual(res2["skipped"], ["2026-10", "2026-11"])
            self.assertEqual(len(put_calls), 2)

            # 当月新增一条日志：只重新上传当月分片
            system_logs.save_log({"log_id": "m_nov_2", "model": "m", "started_at": nov_ts2, "status": "success"})
            res3 = backup_service.sync_log_archive_to_nas(
                local_dir=stage_dir,
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
                base_url="https://nas.invalid/dav",
                username="u",
                password="p",
                now=now_ts,
            )
            self.assertTrue(res3["ok"], res3)
            self.assertEqual(res3["synced"], ["2026-11"])
            self.assertEqual(res3["skipped"], ["2026-10"])
            self.assertEqual(len(put_calls), 3)

            # 若远端历史分片意外缺失，能自动补传
            oct_key = next(k for k in remote_store if k.endswith("system-logs-archive-2026-10.zip"))
            del remote_store[oct_key]
            res4 = backup_service.sync_log_archive_to_nas(
                local_dir=stage_dir,
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
                base_url="https://nas.invalid/dav",
                username="u",
                password="p",
                now=now_ts,
            )
            self.assertTrue(res4["ok"], res4)
            self.assertEqual(res4["synced"], ["2026-10"])
            self.assertEqual(res4["skipped"], ["2026-11"])

    def test_monthly_nas_archive_sync_aborts_on_401_and_skips_offline(self):
        import system_logs

        probed: list[str] = []

        class _AuthFailClient:
            def __init__(self, base_url, username, password):
                self.base_url = base_url

            def probe(self):
                probed.append(self.base_url)
                return 401

        with (
            patch.object(system_logs, "LOG_DB_PATH", self.log_db),
            patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", self.archive_db),
            patch.object(system_logs, "_broadcast", return_value=None),
            patch.object(backup_service, "WebDavClient", _AuthFailClient),
        ):
            system_logs.save_log({"log_id": "m_auth_1", "model": "m", "started_at": 1700000100.0, "status": "success"})
            res = backup_service.sync_log_archive_to_nas(
                local_dir=self.backup_dir / "log-archive",
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
                base_url="https://nas.invalid/dav",
                username="u",
                password="bad",
            )
            self.assertFalse(res["ok"])
            self.assertIn("401", res["note"])
            # 认证被拒立即中止，不再尝试第二个端点
            self.assertEqual(len(probed), 1)

        class _OfflineClient:
            last_error = "无法连接 NAS WebDAV。"

            def __init__(self, base_url, username, password):
                self.base_url = base_url

            def probe(self):
                return None

        with (
            patch.object(system_logs, "LOG_DB_PATH", self.log_db),
            patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", self.archive_db),
            patch.object(system_logs, "_broadcast", return_value=None),
            patch.object(backup_service, "WebDavClient", _OfflineClient),
        ):
            res_off = backup_service.sync_log_archive_to_nas(
                local_dir=self.backup_dir / "log-archive",
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
                base_url="https://nas.invalid/dav",
                username="u",
                password="p",
            )
            self.assertFalse(res_off["ok"])
            self.assertIn("无法连接", res_off["note"])
            local_zips = list((self.backup_dir / "log-archive").glob("system-logs-archive-*.zip"))
            self.assertEqual(len(local_zips), 1, "即使 NAS 离线也应导出本地月度分片")

            # 无凭据时也应导出新增/缺失的本地分片，同时明确提示缺少凭据
            expected_local_zip = local_zips[0]
            expected_local_zip.unlink(missing_ok=True)
            with patch.object(backup_service, "load_webdav_credential", return_value=None):
                res_nocred = backup_service.sync_log_archive_to_nas(
                    local_dir=self.backup_dir / "log-archive",
                    log_db_path=self.log_db,
                    archive_db_path=self.archive_db,
                )
            self.assertFalse(res_nocred["ok"])
            self.assertIn("缺少 NAS 凭据", res_nocred["note"])
            self.assertTrue(expected_local_zip.exists())

    def test_monthly_nas_archive_sync_detects_updated_at_change(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import system_logs
        import system_logs_archive as arc

        tz = ZoneInfo("Asia/Shanghai")
        oct_ts = datetime(2026, 10, 15, 12, 0, tzinfo=tz).timestamp()
        now_ts = datetime(2026, 11, 16, 3, 0, tzinfo=tz).timestamp()
        remote_store: dict[str, bytes] = {}
        put_calls: list[str] = []

        class _FakeWebDavClient:
            last_error = ""

            def __init__(self, base_url, username, password):
                self.base_url = base_url.rstrip("/")

            def probe(self):
                return 207

            def ensure_dir(self, remote_dir):
                return True

            def list_files_with_mtime(self, remote_path):
                prefix = remote_path.rstrip("/") + "/"
                return [
                    (k[len(prefix):], 1700000000.0)
                    for k in remote_store
                    if k.startswith(prefix)
                ]

            def put_file(self, path, file_path, timeout=300):
                put_calls.append(path)
                remote_store[path] = Path(file_path).read_bytes()
                return True

        stage_dir = self.backup_dir / "log-archive"
        with (
            patch.object(system_logs, "LOG_DB_PATH", self.log_db),
            patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", self.archive_db),
            patch.object(system_logs, "_broadcast", return_value=None),
            patch.object(backup_service, "WebDavClient", _FakeWebDavClient),
        ):
            system_logs.save_log({"log_id": "m_oct_upd", "model": "m", "started_at": oct_ts, "status": "success"})
            res1 = backup_service.sync_log_archive_to_nas(
                local_dir=stage_dir,
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
                base_url="https://nas.invalid/dav",
                username="u",
                password="p",
                now=now_ts,
            )
            self.assertTrue(res1["ok"])
            self.assertEqual(len(put_calls), 1)

            # 条数和 started_at 不变，仅 updated_at 延后（如异步回写结果/时间）：应触发重新同步
            with arc.connect_archive(self.archive_db, log_db_path=self.log_db) as adb:
                adb.execute(
                    "UPDATE log_archive SET updated_at = updated_at + 120 WHERE id = ?",
                    ("m_oct_upd",),
                )
            res2 = backup_service.sync_log_archive_to_nas(
                local_dir=stage_dir,
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
                base_url="https://nas.invalid/dav",
                username="u",
                password="p",
                now=now_ts,
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["synced"], ["2026-10"])
            self.assertEqual(len(put_calls), 2)

    def test_restore_preserves_existing_archive_months_and_aborts_when_target_db_locked(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import system_logs
        import system_logs_archive as arc

        tz = ZoneInfo("Asia/Shanghai")
        sep_ts = datetime(2026, 9, 10, 12, 0, tzinfo=tz).timestamp()
        nov_ts = datetime(2026, 11, 10, 12, 0, tzinfo=tz).timestamp()

        with (
            patch.object(system_logs, "LOG_DB_PATH", self.log_db),
            patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", self.archive_db),
            patch.object(system_logs, "_broadcast", return_value=None),
        ):
            system_logs.save_log({"log_id": "m_nov_only", "model": "m", "started_at": nov_ts, "status": "success"})
            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
            self.assertTrue(result.ok, result.error)
            shard_dir = self.backup_dir / "log-archive"
            arc.export_month_archive_bundle(
                "2026-11",
                shard_dir / "system-logs-archive-2026-11.zip",
                sealed=False,
                log_db_path=self.log_db,
                archive_db_path=self.archive_db,
            )

        # 目标目录预先已有一个较老月份（2026-09）的 archive 库，恢复只有 2026-11 分片时不能把 2026-09 抹掉
        target = self.root / "partial_restore_target"
        target.mkdir(parents=True, exist_ok=True)
        pre_log = target / "system_logs.db"
        pre_arc = target / "system_logs_archive.db"
        with (
            patch.object(system_logs, "LOG_DB_PATH", pre_log),
            patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", pre_arc),
            patch.object(system_logs, "_broadcast", return_value=None),
        ):
            system_logs.save_log({"log_id": "m_sep_keep", "model": "m", "started_at": sep_ts, "status": "success"})
            arc.flush_archive_outbox(log_db_path=pre_log, archive_db_path=pre_arc)

        code = restore_backup.restore(result.path, target, do_backup_current=False, log_archive_dir=shard_dir)
        self.assertEqual(code, 0)
        self.assertIsNotNone(arc.get_archive_log_detail("m_sep_keep", log_db_path=pre_log, archive_db_path=pre_arc))
        self.assertIsNotNone(arc.get_archive_log_detail("m_nov_only", log_db_path=pre_log, archive_db_path=pre_arc))

        # 若目标库被占用（如服务仍在写 system_logs.db），应在覆盖 chat.db 前直接中止，不能只覆一半
        lock_target = self.root / "locked_restore_target"
        lock_target.mkdir(parents=True, exist_ok=True)
        sentinel_chat = lock_target / "chat.db"
        sentinel_bytes = b"keep-existing-chat-db"
        sentinel_chat.write_bytes(sentinel_bytes)
        locked_log_db = lock_target / "system_logs.db"
        con = sqlite3.connect(str(locked_log_db))
        try:
            con.execute("CREATE TABLE IF NOT EXISTS logs (id TEXT PRIMARY KEY)")
            con.commit()
            con.execute("BEGIN IMMEDIATE")
            code_locked = restore_backup.restore(result.path, lock_target, do_backup_current=False)
            self.assertEqual(code_locked, 1)
            self.assertEqual(sentinel_chat.read_bytes(), sentinel_bytes)
            con.rollback()
        finally:
            con.close()

    def test_restore_warns_on_missing_archive_shards_and_blocks_when_server_port_running(self):
        import contextlib
        import io
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import system_logs

        tz = ZoneInfo("Asia/Shanghai")
        nov_ts = datetime(2026, 11, 10, 12, 0, tzinfo=tz).timestamp()
        with (
            patch.object(system_logs, "LOG_DB_PATH", self.log_db),
            patch.object(system_logs, "LOG_ARCHIVE_DB_PATH", self.archive_db),
            patch.object(system_logs, "_broadcast", return_value=None),
        ):
            system_logs.save_log({"log_id": "m_warn_1", "model": "m", "started_at": nov_ts, "status": "success"})
            # 确保有一条已归档日志，使 manifest 记录 archived_logs >= 1
            import system_logs_archive as arc
            arc.flush_archive_outbox(log_db_path=self.log_db, archive_db_path=self.archive_db)
            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
            self.assertTrue(result.ok, result.error)

        # 1) 不带分片恢复时，应读到 manifest 的 archived_logs 计数并发出缺失分片警告
        warn_target = self.root / "warn_target"
        warn_target.mkdir(parents=True, exist_ok=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = restore_backup.restore(result.path, warn_target, do_backup_current=False)
        self.assertEqual(code, 0)
        self.assertIn("可能缺少部分月度分片", out.getvalue())

        # 2) 服务处于空闲无句柄但 8080 端口仍在监听且目标为当前数据目录时，应在写盘前拦截
        live_target = self.root / "live_target"
        live_target.mkdir(parents=True, exist_ok=True)
        sentinel = live_target / "chat.db"
        sentinel.write_bytes(b"live-db-bytes")
        with (
            patch.object(restore_backup, "_is_port_listening", return_value=True),
            patch.object(restore_backup, "_server_targets_dir", return_value=True),
        ):
            code_live = restore_backup.restore(result.path, live_target, do_backup_current=False)
        self.assertEqual(code_live, 1)
        self.assertEqual(sentinel.read_bytes(), b"live-db-bytes")


class ConnorAttachmentBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-connor-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.live = self.root / "aion-chat" / "data"
        self.live.mkdir(parents=True)
        self.db = self.live / "chat.db"
        _make_db(self.db)
        self.media = self.root / "Connor-Codex" / "uploads"
        self.media.mkdir(parents=True)
        (self.media / "sample.jpg").write_bytes(b"photo")
        (self.media / "sample.wav").write_bytes(b"voice")
        con = sqlite3.connect(self.db)
        try:
            con.execute("ALTER TABLE chatroom_messages ADD COLUMN attachments TEXT")
            con.execute(
                "INSERT INTO chatroom_messages VALUES (?, ?, ?, ?)",
                ("r", "test-room", "", json.dumps([
                    "/cr-uploads/sample.jpg", "/cr-uploads/sample.jpg",
                    {"type": "voice", "url": "/cr-uploads/sample.wav"},
                    "/cr-uploads/missing.jpg",
                ])),
            )
            con.commit()
        finally:
            con.close()

    def snapshot(self, budget=1024):
        with patch.object(backup_service, "LIVE_DATA_DIR", self.live), \
             patch.object(backup_service, "DATA_DIR", self.live), \
             patch.object(backup_service, "MAX_BUNDLE_BYTES", budget):
            result = backup_service.create_snapshot(
                source_db=self.db, backup_dir=self.root / "backups",
            )
        self.assertTrue(result.ok, result.error)
        return result.path

    def test_backup_counts_missing_and_isolated_restore_keeps_originals(self):
        bundle = self.snapshot()
        target = self.root / "isolated"
        with patch.object(restore_backup, "LIVE_DATA_DIR", self.live):
            self.assertEqual(restore_backup.restore(bundle, target), 0)
        manifest = restore_backup.verify_bundle(bundle)
        self.assertEqual(manifest["attachment_coverage"]["routes"]["/cr-uploads/"],
                         {"present": 2, "missing": 1})
        self.assertEqual((target / "connor_uploads/sample.jpg").read_bytes(), b"photo")
        self.assertEqual((target / "connor_uploads/sample.wav").read_bytes(), b"voice")
        self.assertEqual((self.media / "sample.jpg").read_bytes(), b"photo")
        self.assertFalse((self.live / "connor_uploads").exists())

    def test_live_layout_restores_outside_data_and_preserves_replaced_file(self):
        bundle = self.snapshot()
        (self.media / "sample.jpg").write_bytes(b"replacement")
        rollback = self.live / "pre-restore-test"
        with patch.object(restore_backup, "LIVE_DATA_DIR", self.live):
            restore_backup.extract_bundle(bundle, self.live, rollback)
        self.assertEqual((self.media / "sample.jpg").read_bytes(), b"photo")
        self.assertEqual((rollback / "connor_uploads/sample.jpg").read_bytes(), b"replacement")
        self.assertFalse((self.live / "connor_uploads").exists())

    def test_budget_reports_unpacked_attachments(self):
        bundle = self.snapshot(budget=5)
        manifest = restore_backup.verify_bundle(bundle)
        self.assertEqual(manifest["attachment_coverage"]["routes"]["/cr-uploads/"],
                         {"present": 1, "missing": 2})
        with zipfile.ZipFile(bundle) as archive:
            self.assertIn("connor_uploads/sample.jpg", archive.namelist())
            self.assertNotIn("connor_uploads/sample.wav", archive.namelist())


class ExtendedBackupCoverageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-ext-")
        self.root = Path(self.tmp.name)
        self.db = self.root / "chat.db"
        _make_db(self.db, rows=3)
        self.backup_dir = self.root / "backups"

    def tearDown(self):
        self.tmp.cleanup()

    def test_snapshot_and_restore_include_extra_dbs_configs_and_media_dirs(self):
        # 1) 构造辅助数据库（含 WAL 模式下的嵌套库 qq_social/social.db）
        study_db = self.root / "study.db"
        con_study = sqlite3.connect(str(study_db))
        try:
            con_study.execute("CREATE TABLE marks (id TEXT PRIMARY KEY, note TEXT)")
            con_study.execute("INSERT INTO marks VALUES ('k1', '批注一')")
            con_study.commit()
        finally:
            con_study.close()

        social_db = self.root / "qq_social" / "social.db"
        social_db.parent.mkdir(parents=True, exist_ok=True)
        con_social = sqlite3.connect(str(social_db))
        try:
            con_social.execute("PRAGMA journal_mode=WAL")
            con_social.execute("CREATE TABLE groups (id TEXT PRIMARY KEY, name TEXT)")
            con_social.execute("INSERT INTO groups VALUES ('g1', '小家测试群')")
            con_social.commit()
            # 保持连接未关闭并继续写一条已提交但在 WAL 里的记录，验证在线快照可完整捕获
            con_social.execute("INSERT INTO groups VALUES ('g2', 'WAL未刷盘群')")
            con_social.commit()

            # 2) 构造新增配置文件与媒体目录
            (self.root / "cam_config.json").write_text(
                json.dumps({"wake_mode": "smart"}), encoding="utf-8"
            )
            (self.root / "album").mkdir(parents=True, exist_ok=True)
            (self.root / "album" / "photo1.jpg").write_bytes(b"album-bytes")
            (self.root / "voice_keepsakes").mkdir(parents=True, exist_ok=True)
            (self.root / "voice_keepsakes" / "v1.mp3").write_bytes(b"voice-bytes")

            with patch.object(backup_service, "DATA_DIR", self.root):
                result = backup_service.create_snapshot(
                    source_db=self.db, backup_dir=self.backup_dir
                )
        finally:
            con_social.close()

        self.assertTrue(result.ok, result.error)
        self.assertEqual([p.name for p in self.backup_dir.iterdir() if p.name.startswith(".tmp-")], [])

        with zipfile.ZipFile(result.path) as archive:
            names = set(archive.namelist())
            self.assertIn("study.db", names)
            self.assertIn("qq_social/social.db", names)
            self.assertIn("files/cam_config.json", names)
            self.assertIn("album/photo1.jpg", names)
            self.assertIn("voice_keepsakes/v1.mp3", names)

        manifest = restore_backup.verify_bundle(result.path)
        self.assertEqual(manifest.get("_problems"), [])
        manifest_names = {item["name"] for item in manifest["files"]}
        self.assertIn("study.db", manifest_names)
        self.assertIn("qq_social/social.db", manifest_names)
        self.assertIn("files/cam_config.json", manifest_names)

        # 3) 恢复到包含旧库、旧配置与残余 -wal 的目标目录，确认恢复前备份和恢复结果均完整
        target = self.root / "restore_target"
        (target / "qq_social").mkdir(parents=True, exist_ok=True)
        (target / "chat.db").write_bytes(b"old-chat")
        (target / "study.db").write_bytes(b"old-study")
        (target / "qq_social" / "social.db").write_bytes(b"old-social")
        (target / "qq_social" / "social.db-wal").write_bytes(b"stale-wal")
        (target / "cam_config.json").write_text('{"wake_mode": "old"}', encoding="utf-8")

        code = restore_backup.restore(result.path, target, do_backup_current=True)
        self.assertEqual(code, 0)

        pre_dirs = list(target.glob("pre-restore-*"))
        self.assertEqual(len(pre_dirs), 1)
        self.assertEqual((pre_dirs[0] / "study.db").read_bytes(), b"old-study")
        self.assertEqual((pre_dirs[0] / "qq_social" / "social.db").read_bytes(), b"old-social")
        self.assertIn("old", (pre_dirs[0] / "cam_config.json").read_text(encoding="utf-8"))

        self.assertFalse((target / "qq_social" / "social.db-wal").exists())
        self.assertEqual(json.loads((target / "cam_config.json").read_text(encoding="utf-8"))["wake_mode"], "smart")
        self.assertEqual((target / "album" / "photo1.jpg").read_bytes(), b"album-bytes")
        self.assertEqual((target / "voice_keepsakes" / "v1.mp3").read_bytes(), b"voice-bytes")

        con_restored = sqlite3.connect(str(target / "qq_social" / "social.db"))
        try:
            groups = {row[0] for row in con_restored.execute("SELECT id FROM groups").fetchall()}
        finally:
            con_restored.close()
        self.assertEqual(groups, {"g1", "g2"})


class BackupRestoreSafetyTests(unittest.TestCase):
    """数据备份与恢复安全专项回归：覆盖相册在线快照、维修室 WAL、小剧场盲区、旁路库与凭据隔离。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="backup-safety-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "chat.db"
        _make_db(self.db, rows=4)
        self.backup_dir = self.root / "backups"

    def test_backup_and_restore_lists_stay_in_sync(self):
        self.assertEqual(restore_backup.STATE_FILES, backup_service.EXTRA_FILES)
        for rel_db in backup_service.EXTRA_DBS:
            self.assertIn(rel_db, restore_backup._DB_FILENAMES)
        self.assertIn("agent_delegation/delegation.sqlite3", restore_backup._DB_FILENAMES)
        self.assertIn("agent_delegation/config.json", restore_backup.STATE_FILES)
        for secret in ("xhs_lite_config.json", "lounge_friends.json", "lounge-context-bridge.key",
                       "form_vault.dpapi", "lan-devices.json"):
            self.assertNotIn(secret, backup_service.EXTRA_FILES)

    def test_album_sqlite_uses_online_snapshot_without_raw_duplicate_or_sidecars(self):
        album_dir = self.root / "album"
        (album_dir / "images").mkdir(parents=True, exist_ok=True)
        (album_dir / "images" / "p1.jpg").write_bytes(b"album-photo-bytes")
        album_db = album_dir / "album.sqlite3"
        con = sqlite3.connect(str(album_db))
        try:
            con.execute("CREATE TABLE photos (id TEXT PRIMARY KEY, title TEXT)")
            for i in range(5):
                con.execute("INSERT INTO photos VALUES (?, ?)", (f"p{i}", f"照片{i}"))
            con.commit()
        finally:
            con.close()
        # 模拟目录内存在 SQLite 副文件，绝不能被 _add_dir 裸拷进包
        (album_dir / "album.sqlite3-journal").write_bytes(b"transient-journal")
        (album_dir / "album.sqlite3-wal").write_bytes(b"transient-wal")

        stop = threading.Event()
        writer_errors: list[Exception] = []

        def writer():
            wcon = sqlite3.connect(str(album_db), timeout=15)
            idx = 100
            try:
                while not stop.is_set():
                    idx += 1
                    wcon.execute("INSERT OR REPLACE INTO photos VALUES (?, ?)", (f"w{idx}", "写入中"))
                    wcon.commit()
                    time.sleep(0.002)
            except Exception as exc:  # noqa: BLE001
                writer_errors.append(exc)
            finally:
                wcon.close()

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        try:
            time.sleep(0.03)
            with patch.object(backup_service, "DATA_DIR", self.root):
                result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        finally:
            stop.set()
            thread.join(timeout=5)

        self.assertTrue(result.ok, result.error)
        self.assertFalse(writer_errors, f"相册写入线程异常：{writer_errors}")

        with zipfile.ZipFile(result.path) as archive:
            names = archive.namelist()
            self.assertEqual(names.count("album/album.sqlite3"), 1, "album.sqlite3 不得被目录打包重复写入")
            self.assertIn("album/images/p1.jpg", names)
            self.assertNotIn("album/album.sqlite3-journal", names)
            self.assertNotIn("album/album.sqlite3-wal", names)

        manifest = restore_backup.verify_bundle(result.path)
        self.assertEqual(manifest.get("_problems"), [])
        self.assertIn("album/album.sqlite3", {f["name"] for f in manifest["files"]})

        # 即使媒体预算耗尽，album/album.sqlite3 仍走 EXTRA_DBS 在线快照保证入包
        with patch.object(backup_service, "DATA_DIR", self.root), \
             patch.object(backup_service, "MAX_BUNDLE_BYTES", 1):
            tight = backup_service.create_snapshot(
                now=time.time() + 2, source_db=self.db, backup_dir=self.backup_dir
            )
        self.assertTrue(tight.ok, tight.error)
        with zipfile.ZipFile(tight.path) as archive:
            self.assertEqual(archive.namelist().count("album/album.sqlite3"), 1)

        # 恢复到带旧库与残留 -journal 的目录：应备份旧库、清理旧 journal 并恢复完整可读库
        target = self.root / "album_restore"
        (target / "album").mkdir(parents=True, exist_ok=True)
        (target / "album" / "album.sqlite3").write_bytes(b"old-album-db")
        (target / "album" / "album.sqlite3-journal").write_bytes(b"stale-journal")
        code = restore_backup.restore(result.path, target, do_backup_current=True)
        self.assertEqual(code, 0)
        self.assertFalse((target / "album" / "album.sqlite3-journal").exists())
        pre = list(target.glob("pre-restore-*"))
        self.assertEqual(len(pre), 1)
        self.assertEqual((pre[0] / "album" / "album.sqlite3").read_bytes(), b"old-album-db")
        chk = sqlite3.connect(f"file:{(target / 'album' / 'album.sqlite3').as_posix()}?mode=ro", uri=True)
        try:
            self.assertEqual(chk.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertGreaterEqual(chk.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 5)
        finally:
            chk.close()

    def test_repair_sqlite_wal_snapshot_secret_exclusion_and_restore_safety(self):
        repair_dir = self.root / "repair-room"
        (repair_dir / "files").mkdir(parents=True, exist_ok=True)
        (repair_dir / "codex-home").mkdir(parents=True, exist_ok=True)
        (repair_dir / "files" / "diag.txt").write_text("诊断附件", encoding="utf-8")
        # 敏感与运行态文件严禁进入备份包
        (repair_dir / "pairing-code.txt").write_text("secret-pairing-code", encoding="utf-8")
        (repair_dir / "codex-home" / "auth.json").write_text('{"token":"secret"}', encoding="utf-8")
        (repair_dir / "worker.lock").write_bytes(b"lock")
        (repair_dir / "worker.log").write_text("log", encoding="utf-8")

        repair_db = repair_dir / "repair.sqlite3"
        writer = sqlite3.connect(str(repair_db))
        reader = None
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT)")
            writer.execute("INSERT INTO tasks VALUES ('t1', '主库已有任务')")
            writer.commit()
            # 用活跃只读事务钉住 checkpoint，确保 t2 仅存在于 -wal 文件中
            reader = sqlite3.connect(str(repair_db))
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM tasks").fetchone()
            writer.execute("INSERT INTO tasks VALUES ('t2', '仅在WAL里的任务')")
            writer.commit()
            wal_file = Path(f"{repair_db}-wal")
            self.assertTrue(wal_file.exists() and wal_file.stat().st_size > 0)

            with patch.object(backup_service, "DATA_DIR", self.root):
                result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        finally:
            if reader is not None:
                reader.close()
            writer.close()

        self.assertTrue(result.ok, result.error)
        with zipfile.ZipFile(result.path) as archive:
            names = archive.namelist()
            self.assertEqual(names.count("repair-room/repair.sqlite3"), 1)
            self.assertIn("repair-room/files/diag.txt", names)
            self.assertNotIn("repair-room/repair.sqlite3-wal", names)
            self.assertNotIn("repair-room/repair.sqlite3-shm", names)
            self.assertNotIn("repair-room/pairing-code.txt", names)
            self.assertNotIn("repair-room/codex-home/auth.json", names)
            self.assertNotIn("repair-room/worker.lock", names)
            self.assertNotIn("repair-room/worker.log", names)

        # 目标目录预先存在另一个 WAL 库且有未刷盘 WAL 数据：验证 pre-restore 也能保住旧 WAL、恢复后清掉旧 WAL
        target = self.root / "repair_restore"
        target_repair = target / "repair-room" / "repair.sqlite3"
        target_repair.parent.mkdir(parents=True, exist_ok=True)
        old_w = sqlite3.connect(str(target_repair))
        old_r = None
        try:
            old_w.execute("PRAGMA journal_mode=WAL")
            old_w.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT)")
            old_w.execute("INSERT INTO tasks VALUES ('old1', '旧主库')")
            old_w.commit()
            old_r = sqlite3.connect(str(target_repair))
            old_r.execute("BEGIN")
            old_r.execute("SELECT COUNT(*) FROM tasks").fetchone()
            old_w.execute("INSERT INTO tasks VALUES ('old_wal', '旧WAL未刷盘')")
            old_w.commit()
            # 1) 写锁占用时必须拒绝恢复，且不破坏目标目录
            old_w.execute("BEGIN IMMEDIATE")
            self.assertEqual(restore_backup.restore(result.path, target, do_backup_current=True), 1)
            old_w.rollback()
            # 2) 用只读备份快照前先复制一份未 checkpoint 的磁盘形态（或直接把写锁释放、保留读锁测试 pre-restore）
            old_r.close()
            old_r = None
        finally:
            if old_r is not None:
                old_r.close()
            old_w.close()

        # 模拟进程意外退出后磁盘残留未 checkpoint 的旧 WAL（old_wal_only 仅存在于 -wal，不在主文件内）
        wal_stage = self.root / "wal_stage"
        wal_stage.mkdir(parents=True, exist_ok=True)
        stage_db = wal_stage / "repair.sqlite3"
        shutil.copy2(target_repair, stage_db)
        old_w2 = sqlite3.connect(str(stage_db))
        old_r2 = None
        try:
            old_w2.execute("PRAGMA journal_mode=WAL")
            old_r2 = sqlite3.connect(str(stage_db))
            old_r2.execute("BEGIN")
            old_r2.execute("SELECT COUNT(*) FROM tasks").fetchone()
            old_w2.execute("INSERT INTO tasks VALUES ('old_wal2', '恢复前仅在WAL里的记录')")
            old_w2.commit()
            for suffix in ("", "-wal", "-shm"):
                src_part = Path(f"{stage_db}{suffix}")
                if src_part.exists():
                    shutil.copy2(src_part, Path(f"{target_repair}{suffix}"))
        finally:
            if old_r2 is not None:
                old_r2.close()
            old_w2.close()
        # 确认主文件本身尚未包含 old_wal2，它确实只在 -wal 里
        raw_chk = sqlite3.connect(f"file:{target_repair.as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            self.assertNotIn("old_wal2", {r[0] for r in raw_chk.execute("SELECT id FROM tasks").fetchall()})
        finally:
            raw_chk.close()
        self.assertTrue(Path(f"{target_repair}-wal").exists())

        code = restore_backup.restore(result.path, target, do_backup_current=True)
        self.assertEqual(code, 0)
        self.assertFalse(Path(f"{target_repair}-wal").exists())
        self.assertFalse(Path(f"{target_repair}-shm").exists())
        self.assertEqual((target / "repair-room" / "files" / "diag.txt").read_text(encoding="utf-8"), "诊断附件")

        pre = list(target.glob("pre-restore-*"))
        self.assertEqual(len(pre), 1)
        pre_con = sqlite3.connect(f"file:{(pre[0] / 'repair-room' / 'repair.sqlite3').as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            pre_ids = {r[0] for r in pre_con.execute("SELECT id FROM tasks").fetchall()}
        finally:
            pre_con.close()
        self.assertIn("old_wal2", pre_ids, "pre-restore 备份必须捕获未刷盘的旧 WAL 记录")

        chk = sqlite3.connect(f"file:{target_repair.as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            self.assertEqual(chk.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            ids = {r[0] for r in chk.execute("SELECT id FROM tasks").fetchall()}
        finally:
            chk.close()
        self.assertEqual(ids, {"t1", "t2"})

    def test_theater_assets_retained_dbs_and_secret_exclusion_roundtrip(self):
        # 1) 小剧场全套持久化（日志库 + 词库/预设/导演便签/玩家马甲/RP 设置 + 头像目录）
        tlog = self.root / "theater_system_logs.db"
        con_t = sqlite3.connect(str(tlog))
        try:
            con_t.execute("CREATE TABLE theater_logs (id TEXT PRIMARY KEY, conv_id TEXT, started REAL, header TEXT, payload TEXT)")
            con_t.execute("INSERT INTO theater_logs VALUES ('tl1', 'c1', 1700000000.0, '{}', '{}')")
            con_t.commit()
        finally:
            con_t.close()

        # 封存但需保留历史数据的 taobao.sqlite3
        taobao_db = self.root / "taobao.sqlite3"
        con_tb = sqlite3.connect(str(taobao_db))
        try:
            con_tb.execute("CREATE TABLE wishlist (id TEXT PRIMARY KEY, title TEXT)")
            con_tb.execute("INSERT INTO wishlist VALUES ('w1', '旧心愿')")
            con_tb.commit()
        finally:
            con_tb.close()

        # agent_delegation 库与配置
        (self.root / "agent_delegation").mkdir(parents=True, exist_ok=True)
        del_db = self.root / "agent_delegation" / "delegation.sqlite3"
        con_del = sqlite3.connect(str(del_db))
        try:
            con_del.execute("CREATE TABLE runs (id TEXT PRIMARY KEY)")
            con_del.execute("INSERT INTO runs VALUES ('r1')")
            con_del.commit()
        finally:
            con_del.close()
        (self.root / "agent_delegation" / "config.json").write_text('{"enabled": true}', encoding="utf-8")

        json_samples = {
            "theater_personas.json": [{"id": "p1"}],
            "theater_lorebooks.json": [{"id": "lb1", "name": "世界书"}],
            "theater_presets.json": [{"id": "pr1", "name": "对话预设"}],
            "theater_director_notes.json": {"c1": {"note": "慢一点"}},
            "theater_user_personas.json": [{"id": "u1", "name": "玩家"}],
            "theater_rp_settings.json": {"reasoning_effort": "medium"},
            "widget_control_state.json": {"revision": 2},
            "spicy_board_games.json": {"games": {}},
        }
        for name, payload in json_samples.items():
            (self.root / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        dir_samples = {
            "theater_avatars/char1.webp": b"avatar",
            "gift_thumbnails/g1.png": b"gift",
            "english_corner_audio/e1.mp3": b"eng",
            "cacl/options.json": b'{"ok":true}',
            "billiards/g1.json": b'{"id":"g1"}',
            "screenshots/cam1.jpg": b"shot",
            "music_station/audio/s1.mp3": b"song",
        }
        for rel, content in dir_samples.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)

        # 凭据/密钥/DPAPI 文件绝不能进备份包
        secret_files = (
            "lounge_friends.json",
            "study_coread_oauth.json",
            "lounge-context-bridge.key",
            "form_vault.dpapi",
            "lan-devices.json",
            "xhs_lite_config.json",  # 含小红书登录 cookie
        )
        for name in secret_files:
            (self.root / name).write_text("DO_NOT_BACKUP_SECRET", encoding="utf-8")

        with patch.object(backup_service, "DATA_DIR", self.root):
            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        self.assertTrue(result.ok, result.error)

        with zipfile.ZipFile(result.path) as archive:
            names = set(archive.namelist())
            for name in secret_files:
                self.assertNotIn(f"files/{name}", names, f"敏感文件不应入包：{name}")
                self.assertNotIn(name, names, f"敏感文件不应入包：{name}")

        target = self.root / "full_restore"
        code = restore_backup.restore(result.path, target, do_backup_current=False)
        self.assertEqual(code, 0)

        for name, expected in json_samples.items():
            self.assertEqual(json.loads((target / name).read_text(encoding="utf-8")), expected)
        for rel, expected in dir_samples.items():
            self.assertEqual((target / rel).read_bytes(), expected)
        self.assertEqual(json.loads((target / "agent_delegation" / "config.json").read_text(encoding="utf-8")), {"enabled": True})

        for db_rel, sql, expect in (
            ("theater_system_logs.db", "SELECT COUNT(*) FROM theater_logs", 1),
            ("taobao.sqlite3", "SELECT COUNT(*) FROM wishlist", 1),
            ("agent_delegation/delegation.sqlite3", "SELECT COUNT(*) FROM runs", 1),
        ):
            con = sqlite3.connect(f"file:{(target / db_rel).as_posix()}?mode=ro&immutable=1", uri=True)
            try:
                self.assertEqual(con.execute(sql).fetchone()[0], expect)
            finally:
                con.close()

    def test_visitor_lounge_db_routes_live_vs_isolated_safely(self):
        live = self.root / "aion-chat" / "data"
        live.mkdir(parents=True)
        live_db = live / "chat.db"
        _make_db(live_db, rows=2)
        lounge_db = self.root / "AionsHome-Visitor-Lounge" / "data" / "visitor-lounge.sqlite3"
        lounge_db.parent.mkdir(parents=True)
        con = sqlite3.connect(str(lounge_db))
        try:
            con.execute("CREATE TABLE visits (id TEXT PRIMARY KEY, topic TEXT)")
            con.execute("INSERT INTO visits VALUES ('v1', '来串门')")
            con.commit()
        finally:
            con.close()

        with patch.object(backup_service, "LIVE_DATA_DIR", live), \
             patch.object(backup_service, "DATA_DIR", live):
            result = backup_service.create_snapshot(source_db=live_db, backup_dir=self.backup_dir)
        self.assertTrue(result.ok, result.error)

        # 1) 隔离恢复：写到 target/visitor-lounge.sqlite3，不碰正式会客室库
        isolated = self.root / "isolated_lounge"
        with patch.object(restore_backup, "LIVE_DATA_DIR", live):
            self.assertEqual(restore_backup.restore(result.path, isolated, do_backup_current=False), 0)
        self.assertTrue((isolated / "visitor-lounge.sqlite3").exists())
        con_iso = sqlite3.connect(f"file:{(isolated / 'visitor-lounge.sqlite3').as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            self.assertEqual(con_iso.execute("SELECT topic FROM visits WHERE id='v1'").fetchone()[0], "来串门")
        finally:
            con_iso.close()

        # 2) 正式目录恢复：备份旧会客室库并恢复到正式外部路径，不在 live/data 下生成重复副本
        con_mod = sqlite3.connect(str(lounge_db))
        try:
            con_mod.execute("UPDATE visits SET topic='已修改'")
            con_mod.commit()
        finally:
            con_mod.close()
        with patch.object(restore_backup, "LIVE_DATA_DIR", live):
            self.assertEqual(restore_backup.restore(result.path, live, do_backup_current=True), 0)
        self.assertFalse((live / "visitor-lounge.sqlite3").exists())
        con_live = sqlite3.connect(f"file:{lounge_db.as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            self.assertEqual(con_live.execute("SELECT topic FROM visits WHERE id='v1'").fetchone()[0], "来串门")
        finally:
            con_live.close()
        pre = list(live.glob("pre-restore-*"))
        self.assertEqual(len(pre), 1)
        con_pre = sqlite3.connect(f"file:{(pre[0] / 'visitor-lounge.sqlite3').as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            self.assertEqual(con_pre.execute("SELECT topic FROM visits WHERE id='v1'").fetchone()[0], "已修改")
        finally:
            con_pre.close()

    def test_verify_rejects_duplicate_members_and_restore_rejects_corrupt_extra_db(self):
        # 1) 包内若有同名重复成员（例如目录裸拷覆盖在线快照），verify_bundle 必须拦截
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        dup_bundle = self.backup_dir / "dup.zip"
        chat_bytes = self.db.read_bytes()
        with zipfile.ZipFile(dup_bundle, "w") as zf:
            zf.writestr("chat.db", chat_bytes)
            zf.writestr("album/album.sqlite3", chat_bytes)
            zf.writestr("album/album.sqlite3", b"corrupt-raw-copy")
            zf.writestr("manifest.json", json.dumps({
                "format": 1,
                "files": [
                    {"name": "chat.db", "sha256": hashlib.sha256(chat_bytes).hexdigest()},
                    {"name": "album/album.sqlite3", "sha256": hashlib.sha256(chat_bytes).hexdigest()},
                ],
            }))
        checked = restore_backup.verify_bundle(dup_bundle)
        self.assertTrue(any("重复成员" in p for p in checked.get("_problems", [])))
        self.assertEqual(restore_backup.restore(dup_bundle, self.root / "dup_target", do_backup_current=False), 1)

        # 2) sha256 一致但辅助库内容损坏时，restore 必须验出并失败
        bad_bundle = self.backup_dir / "corrupt-extra.zip"
        bad_bytes = b"SQLite format 3\x00" + b"\xff" * 4096
        with zipfile.ZipFile(bad_bundle, "w") as zf:
            zf.writestr("chat.db", chat_bytes)
            zf.writestr("album/album.sqlite3", bad_bytes)
            zf.writestr("manifest.json", json.dumps({
                "format": 1,
                "files": [
                    {"name": "chat.db", "sha256": hashlib.sha256(chat_bytes).hexdigest()},
                    {"name": "album/album.sqlite3", "sha256": hashlib.sha256(bad_bytes).hexdigest()},
                ],
            }))
        # 坏库必须在覆盖前拦下：目标目录现有主库与相册库原样保留
        bad_target = self.root / "bad_target"
        (bad_target / "album").mkdir(parents=True)
        (bad_target / "chat.db").write_bytes(b"current-chat-db")
        (bad_target / "album" / "album.sqlite3").write_bytes(b"current-album-db")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = restore_backup.restore(bad_bundle, bad_target, do_backup_current=False)
        self.assertEqual(code, 1)
        self.assertIn("目标目录未改动", out.getvalue())
        self.assertEqual((bad_target / "chat.db").read_bytes(), b"current-chat-db")
        self.assertEqual((bad_target / "album" / "album.sqlite3").read_bytes(), b"current-album-db")
        self.assertEqual(list(bad_target.rglob("*.restore-tmp")), [])

    def test_copy_failure_midway_leaves_target_untouched(self):
        (self.root / "uploads").mkdir()
        (self.root / "uploads" / "a.jpg").write_bytes(b"new-a")
        with patch.object(backup_service, "DATA_DIR", self.root):
            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        self.assertTrue(result.ok, result.error)
        target = self.root / "copy_fail_target"
        (target / "uploads").mkdir(parents=True)
        (target / "chat.db").write_bytes(b"current-chat-db")
        (target / "uploads" / "a.jpg").write_bytes(b"current-a")
        real_copy = shutil.copy2
        calls = {"n": 0}

        def flaky_copy(src, dst, *args, **kwargs):
            if str(dst).endswith(".restore-tmp"):
                calls["n"] += 1
                if calls["n"] == 2:
                    Path(dst).write_bytes(b"half")
                    raise OSError(28, "No space left on device")
            return real_copy(src, dst, *args, **kwargs)

        out = io.StringIO()
        with patch.object(restore_backup.shutil, "copy2", side_effect=flaky_copy), \
             contextlib.redirect_stdout(out):
            code = restore_backup.restore(result.path, target, do_backup_current=False)
        self.assertEqual(code, 1)
        self.assertIn("目标目录未改动", out.getvalue())
        self.assertEqual((target / "chat.db").read_bytes(), b"current-chat-db")
        self.assertEqual((target / "uploads" / "a.jpg").read_bytes(), b"current-a")
        self.assertEqual(list(target.rglob("*.restore-tmp")), [])

    def test_live_restore_with_lounge_db_requires_lounge_stopped(self):
        live = self.root / "aion-chat" / "data"
        live.mkdir(parents=True)
        lounge_cfg = self.root / "AionsHome-Visitor-Lounge" / "config"
        lounge_cfg.mkdir(parents=True)
        (lounge_cfg / "visitor-lounge.toml").write_text(
            "[visitor]\nport = 18001\n[admin]\nport = 18002\n", encoding="utf-8")
        listening = {18002}
        with patch.object(restore_backup, "LIVE_DATA_DIR", live), \
             patch.object(restore_backup, "_is_port_listening", side_effect=lambda _h, p: p in listening):
            conflict = restore_backup._find_running_server_conflict(
                live, live_data_dir=live, bundle_members={"chat.db", "visitor-lounge.sqlite3"})
            self.assertIsNotNone(conflict)
            self.assertIn("18002", conflict)
            # 包里没有会客室库时不碰会客室，不拦
            self.assertIsNone(restore_backup._find_running_server_conflict(
                live, live_data_dir=live, bundle_members={"chat.db"}))
            # 隔离恢复目录不写正式会客室库，不拦
            isolated = self.root / "isolated"
            isolated.mkdir()
            self.assertIsNone(restore_backup._find_running_server_conflict(
                isolated, live_data_dir=isolated, bundle_members={"chat.db", "visitor-lounge.sqlite3"}))

    def test_legacy_format1_bundle_without_new_managed_items_keeps_target_and_reports(self):
        # 旧版包：album.sqlite3 随目录裸拷、未登记在 manifest；没有维修室库与新增小剧场文件
        chat_bytes = self.db.read_bytes()
        album_src = self.root / "legacy_album.sqlite3"
        con = sqlite3.connect(str(album_src))
        try:
            con.execute("CREATE TABLE photos (id TEXT PRIMARY KEY)")
            con.execute("INSERT INTO photos VALUES ('legacy')")
            con.commit()
        finally:
            con.close()
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        legacy = self.backup_dir / "aionshome-backup-20261201-130000.zip"
        anchor = b'{"anchor": 1}'
        with zipfile.ZipFile(legacy, "w") as zf:
            zf.writestr("chat.db", chat_bytes)
            zf.writestr("files/digest_anchor.json", anchor)
            zf.writestr("album/album.sqlite3", album_src.read_bytes())
            zf.writestr("manifest.json", json.dumps({
                "format": 1,
                "files": [
                    {"name": "chat.db", "sha256": hashlib.sha256(chat_bytes).hexdigest()},
                    {"name": "files/digest_anchor.json", "sha256": hashlib.sha256(anchor).hexdigest()},
                ],
            }))
        target = self.root / "legacy_target"
        (target / "repair-room").mkdir(parents=True)
        current_repair = target / "repair-room" / "repair.sqlite3"
        con = sqlite3.connect(str(current_repair))
        try:
            con.execute("CREATE TABLE tasks (id TEXT)")
            con.commit()
        finally:
            con.close()
        repair_bytes = current_repair.read_bytes()
        (target / "theater_lorebooks.json").write_text("[]", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = restore_backup.restore(legacy, target, do_backup_current=True)
        self.assertEqual(code, 0, out.getvalue())
        kept_line = next(line for line in out.getvalue().splitlines() if "保持原样" in line)
        self.assertIn("repair-room/repair.sqlite3", kept_line)
        self.assertIn("theater_lorebooks.json", kept_line)
        self.assertNotIn("album/album.sqlite3", kept_line)
        self.assertEqual(current_repair.read_bytes(), repair_bytes)
        self.assertEqual((target / "digest_anchor.json").read_bytes(), anchor)
        chk = sqlite3.connect(f"file:{(target / 'album' / 'album.sqlite3').as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            self.assertEqual(chk.execute("SELECT id FROM photos").fetchone()[0], "legacy")
        finally:
            chk.close()

    def test_failed_extra_db_snapshot_is_recorded_and_not_smuggled_by_dir_copy(self):
        album_dir = self.root / "album"
        album_dir.mkdir(parents=True, exist_ok=True)
        (album_dir / "album.sqlite3").write_bytes(b"not-a-valid-sqlite-database")
        (album_dir / "ok.jpg").write_bytes(b"img")

        with patch.object(backup_service, "DATA_DIR", self.root):
            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        self.assertTrue(result.ok, result.error)
        with zipfile.ZipFile(result.path) as archive:
            names = set(archive.namelist())
            self.assertNotIn("album/album.sqlite3", names, "快照失败的坏库不得由目录打包裸拷混入")
            self.assertIn("album/ok.jpg", names)
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        skipped = manifest.get("skipped_dbs") or []
        self.assertTrue(any(item.get("name") == "album/album.sqlite3" for item in skipped))
        self.assertTrue(any("album/album.sqlite3" in reason for reason in manifest["incomplete_reasons"]))
        self.assertTrue(result.warnings)

    def test_media_budget_prioritizes_core_uploads_over_music_station(self):
        (self.root / "uploads").mkdir(parents=True, exist_ok=True)
        (self.root / "uploads" / "core.jpg").write_bytes(b"a" * 60)
        (self.root / "music_station" / "audio").mkdir(parents=True, exist_ok=True)
        (self.root / "music_station" / "audio" / "heavy.mp3").write_bytes(b"b" * 100)

        with patch.object(backup_service, "DATA_DIR", self.root), \
             patch.object(backup_service, "MAX_BUNDLE_BYTES", 80):
            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        self.assertTrue(result.ok, result.error)
        with zipfile.ZipFile(result.path) as archive:
            names = set(archive.namelist())
            self.assertIn("uploads/core.jpg", names)
            self.assertNotIn("music_station/audio/heavy.mp3", names)
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        # 截断必须留下可追溯的遗漏记录，不能被当成完整备份
        self.assertEqual(manifest["media_omissions"],
                         [{"dir": "music_station", "budget_files": 1, "budget_bytes": 100, "error_files": 0}])
        self.assertEqual(manifest["media_budget"], {"limit_bytes": 80, "used_bytes": 60})
        self.assertTrue(manifest["incomplete_reasons"])
        self.assertTrue(result.warnings)
        self.assertIn("备份不完整", result.summary())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = restore_backup.restore(result.path, self.root / "budget_restore", do_backup_current=False)
        self.assertEqual(code, 0)
        self.assertIn("这份备份不完整", out.getvalue())

    def test_complete_backup_has_no_incomplete_markers(self):
        (self.root / "uploads").mkdir(parents=True, exist_ok=True)
        (self.root / "uploads" / "core.jpg").write_bytes(b"a" * 10)
        with patch.object(backup_service, "DATA_DIR", self.root):
            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.warnings, [])
        with zipfile.ZipFile(result.path) as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        self.assertNotIn("incomplete_reasons", manifest)
        self.assertNotIn("media_omissions", manifest)

    def test_budget_exhausted_still_records_every_truncated_dir(self):
        for dname in ("uploads", "chats", "music_station"):
            (self.root / dname).mkdir(parents=True, exist_ok=True)
            (self.root / dname / "f.bin").write_bytes(b"x" * 50)
        with patch.object(backup_service, "DATA_DIR", self.root), \
             patch.object(backup_service, "MAX_BUNDLE_BYTES", 50):
            result = backup_service.create_snapshot(source_db=self.db, backup_dir=self.backup_dir)
        with zipfile.ZipFile(result.path) as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        self.assertEqual([item["dir"] for item in manifest["media_omissions"]], ["chats", "music_station"])


if __name__ == "__main__":
    unittest.main()
