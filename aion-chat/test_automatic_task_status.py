import asyncio
import ssl
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import automatic_task_status as status
import backup_service
from system_logs import router


class AutomaticTaskStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix='automatic-task-status-'))
        self.status_path = Path(folder) / 'status.json'
        self.enterContext(patch.object(status, 'STATUS_PATH', self.status_path))

    def item(self, task):
        return next(row for row in status.snapshot() if row['id'] == task)

    async def test_skip_and_failure_preserve_last_success_without_repeated_writes(self):
        self.assertEqual(self.item('calendar_main')['status'], 'unrecorded')
        self.assertFalse(self.status_path.exists())
        await status.record('calendar_main', 'success', '压缩完成。')
        success_at = self.item('calendar_main')['last_success_at']
        await status.record('calendar_main', 'failed', '压缩未完成。', retry='本轮还会再试。', retry_at=98765)
        self.assertEqual(self.item('calendar_main')['last_success_at'], success_at)
        self.assertEqual(self.item('calendar_main')['retry_at'], 98765)
        await status.record('calendar_main', 'skipped', '没发现到期任务。')
        with patch.object(status, 'atomic_write_json', wraps=status.atomic_write_json) as write:
            await status.record('calendar_main', 'skipped', '没发现到期任务。')
            write.assert_not_called()
        self.assertEqual(self.item('calendar_main')['reason'], '没发现到期任务。')
        self.assertEqual(self.item('calendar_main')['last_success_at'], success_at)

    async def test_concurrent_reporters_keep_separate_results_and_failure_is_nonfatal(self):
        await asyncio.gather(status.record('wake_aion', 'skipped', '还没到时间。'),
                             status.record('wake_connor', 'success', '醒来已完成。'))
        self.assertEqual(self.item('wake_aion')['status'], 'skipped')
        self.assertEqual(self.item('wake_connor')['status'], 'success')
        with patch.object(status, 'atomic_write_json', side_effect=OSError('磁盘不可写')), self.assertLogs(status.log):
            await status.record('wake_aion', 'success', '醒来已完成。')
        self.assertEqual(self.item('wake_aion')['status'], 'skipped')

    async def test_local_backup_success_is_independent_of_nas_failure_and_manual_does_not_report(self):
        bundle = self.status_path.parent / 'sample.zip'
        with zipfile.ZipFile(bundle, 'w') as archive:
            archive.writestr('sample.txt', 'non-sensitive sample')
        snapshot = backup_service.SnapshotResult(ok=True, path=bundle)
        cert_error = urllib.error.URLError(ssl.SSLCertVerificationError('private-server-diagnostic'))

        with patch.object(backup_service, 'create_snapshot', return_value=snapshot), patch.object(
            backup_service, 'prune_backups', return_value=[]
        ), patch.object(backup_service, 'load_webdav_credential', return_value=('u', 'p', 'https://localhost/dav')), patch.object(
            urllib.request.OpenerDirector, 'open', side_effect=cert_error
        ), patch.object(
            backup_service, 'prune_nas', return_value=(0, '')
        ), patch.object(backup_service, 'sync_log_archive_to_nas', return_value={}):
            self.assertTrue((await backup_service.run_backup_now()).ok)
            self.assertEqual(self.item('backup')['status'], 'unrecorded')
            result = await backup_service._do_one_backup(automatic=True)
            self.assertTrue(result.ok)
            self.assertEqual(result.path, bundle)
            self.assertEqual(result.message_counts['nas_sync'], 0)
            self.assertEqual(self.item('backup')['status'], 'success')
            self.assertEqual(self.item('backup_nas')['status'], 'failed')
            self.assertIn('证书校验失败', self.item('backup_nas')['reason'])
            self.assertNotIn('private-server-diagnostic', self.status_path.read_text(encoding='utf-8'))
        with zipfile.ZipFile(bundle) as archive:
            self.assertEqual(archive.read('sample.txt'), b'non-sensitive sample')

    async def test_unexpected_upload_error_does_not_replace_successful_snapshot(self):
        snapshot = backup_service.SnapshotResult(ok=True, path=self.status_path.parent / 'sample.zip')
        with patch.object(backup_service, 'create_snapshot', return_value=snapshot), patch.object(
            backup_service, 'prune_backups', return_value=[]
        ), patch.object(backup_service, 'upload_to_nas', side_effect=RuntimeError('mock failure')):
            result = await backup_service._do_one_backup(automatic=True)
        self.assertIs(result, snapshot)
        self.assertEqual(result.message_counts['nas_sync'], 0)
        self.assertEqual(self.item('backup')['status'], 'success')
        self.assertEqual(self.item('backup_nas')['status'], 'failed')

    async def test_incomplete_local_backup_is_reported_partial_not_success(self):
        snapshot = backup_service.SnapshotResult(
            ok=True, path=self.status_path.parent / 'sample.zip', warnings=['媒体文件未入包：超出预算 1 个（music_station）'],
        )
        with patch.object(backup_service, 'create_snapshot', return_value=snapshot), patch.object(
            backup_service, 'prune_backups', return_value=[]
        ), patch.object(backup_service, 'upload_to_nas', return_value=(False, '缺少 NAS 凭据')), patch.object(
            backup_service, 'prune_nas', return_value=(0, '')
        ), patch.object(backup_service, 'sync_log_archive_to_nas', return_value={}):
            result = await backup_service._do_one_backup(automatic=True)
        self.assertTrue(result.ok)
        self.assertEqual(self.item('backup')['status'], 'partial')
        self.assertIsNone(self.item('backup')['last_success_at'])
        self.assertIn('备份不完整', result.summary())

    def test_api_is_read_only_and_local_only(self):
        app = FastAPI()
        app.include_router(router)
        url = '/api/system-logs/automatic-tasks'
        with TestClient(app, base_url='http://localhost:8080', client=('127.0.0.1', 1234)) as local:
            res = local.get(url)
            self.assertEqual(res.status_code, 200)
            self.assertTrue(all(row['status'] == 'unrecorded' for row in res.json()['items']))
            self.assertFalse(self.status_path.exists())
            self.assertEqual(local.post(url).status_code, 405)
            self.assertEqual(local.get(url, headers={'Host': 'other.invalid'}).status_code, 403)
        with TestClient(app, base_url='http://localhost:8080', client=('192.0.2.42', 1234)) as remote:
            self.assertEqual(remote.get(url, headers={'X-Forwarded-For': '127.0.0.1'}).status_code, 403)
