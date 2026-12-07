"""Local recovery and lifecycle tests; transcoding/SDK/procfs are simulated."""
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cpfs_pipeline_worker import WorkerStatus, completed_keys
from manage_dev_services import owns
from pipeline_common import atomic_json, read_json, sha256
from prepare_multimodal_replay import playback_files_ready, prepare


class PlaybackRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='vln-recovery-')
        self.addCleanup(self.temp.cleanup)
        self.session = Path(self.temp.name) / 'session'
        self.derived = self.session / 'derived'
        self.derived.mkdir(parents=True)
        (self.session / 'raw/bag').mkdir(parents=True)
        (self.session / 'raw/bag/recording.mcap').write_bytes(b'original raw archive')
        (self.session / 'CPFS_READY').write_text('verified', encoding='utf-8')
        self.rows, copies = [], []
        for label in ('head', 'wrist'):
            source = self.derived / (label + '.mp4')
            source.write_bytes(b'original source ' + label.encode())
            row = {'path': 'derived/' + source.name, 'fps': 2, 'frame_count': 4,
                   'duration_s': 2, 'start_offset_s': 0.5, 'label': label}
            self.rows.append(row)
            target = self.derived / (label + '_web.mp4')
            target.write_bytes(b'original browser ' + label.encode())
            copies.append({**row, 'path': 'derived/' + target.name, 'source_path': row['path'],
                           'codec': 'h264', 'bytes': target.stat().st_size,
                           'sha256': sha256(target), 'mtime_ns': target.stat().st_mtime_ns})
        atomic_json(self.derived / 'multimodal.json', {'schema_version': 'vln-multimodal-0.1', 'videos': self.rows})
        self.archives = [self.session / row['path'] for row in self.rows] + [
            self.derived / 'multimodal.json', self.session / 'raw/bag/recording.mcap']
        self.manifest = {'episode_id': 'test-run', 'files': [
            {'path': path.relative_to(self.session).as_posix(), 'bytes': path.stat().st_size, 'sha256': sha256(path)}
            for path in self.archives]}
        atomic_json(self.session / 'manifest.json', self.manifest)
        atomic_json(self.derived / 'playback.json', {'schema_version': 'vln-playback-0.1', 'status': 'ready',
                    'videos': copies, 'source_multimodal_sha256': sha256(self.derived / 'multimodal.json')})
        self.original = {path: path.read_bytes() for path in self.archives + [self.session / 'manifest.json']}
        self.transcodes = []

    def fake_transcode(self, command, **_kwargs):
        target = Path(command[-1])
        self.transcodes.append(target)
        target.write_bytes(b'rebuilt H264 fixture')
        return SimpleNamespace(returncode=0)

    def prepared(self):
        def frames(_path):
            yield {'codec': 'h264', 'duration': 2}
        ffmpeg = SimpleNamespace(get_ffmpeg_exe=lambda: 'fake-ffmpeg',
                                 count_frames_and_secs=lambda _path: (4, 2), read_frames=frames)
        with patch.dict('sys.modules', {'imageio_ffmpeg': ffmpeg}), \
                patch('prepare_multimodal_replay.subprocess.run', side_effect=self.fake_transcode):
            return prepare(self.session)

    def assert_archives_unchanged(self):
        for path, content in self.original.items():
            self.assertEqual(path.read_bytes(), content, str(path))

    def test_missing_browser_copy_is_detected_and_only_that_copy_is_rebuilt(self):
        self.assertTrue(playback_files_ready(self.session))
        healthy = self.derived / 'wrist_web.mp4'
        healthy_before = (healthy.read_bytes(), healthy.stat().st_mtime_ns)
        (self.derived / 'head_web.mp4').unlink()
        self.assertFalse(playback_files_ready(self.session))
        self.assertEqual(self.prepared()['status'], 'ready')
        self.assertEqual(len(self.transcodes), 1)
        self.assertTrue(playback_files_ready(self.session))
        self.assertEqual((healthy.read_bytes(), healthy.stat().st_mtime_ns), healthy_before)
        self.assert_archives_unchanged()

    def test_same_size_corruption_triggers_hash_validation_and_repair(self):
        target = self.derived / 'head_web.mp4'
        stat = target.stat()
        target.write_bytes(b'x' * stat.st_size)
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10000000))
        self.assertFalse(playback_files_ready(self.session))
        self.prepared()
        self.assertEqual(len(self.transcodes), 1)
        self.assertTrue(playback_files_ready(self.session))
        self.assert_archives_unchanged()

    def test_old_ready_metadata_upgrades_stat_fields_without_reencoding(self):
        sidecar = self.derived / 'playback.json'
        previous = read_json(sidecar)
        for row in previous['videos']:
            row.pop('mtime_ns')
        atomic_json(sidecar, previous)
        self.assertFalse(playback_files_ready(self.session))
        self.prepared()
        self.assertEqual(self.transcodes, [])
        self.assertTrue(playback_files_ready(self.session))
        self.assert_archives_unchanged()

    def test_source_change_prevents_any_browser_rebuild(self):
        (self.derived / 'head_web.mp4').unlink()
        (self.derived / 'wrist.mp4').write_bytes(b'tampered archived video')
        before = (self.derived / 'playback.json').read_bytes()
        with self.assertRaisesRegex(ValueError, 'synced manifest'):
            self.prepared()
        self.assertEqual(self.transcodes, [])
        self.assertEqual((self.derived / 'playback.json').read_bytes(), before)
        self.assertFalse((self.derived / 'head_web.mp4').exists())

    def test_archive_payload_cannot_be_replaced_even_at_browser_output_name(self):
        target = self.derived / 'head_web.mp4'
        self.manifest['files'].append({'path': 'derived/head_web.mp4', 'bytes': target.stat().st_size, 'sha256': sha256(target)})
        atomic_json(self.session / 'manifest.json', self.manifest)
        before = target.read_bytes()
        with self.assertRaisesRegex(ValueError, 'overwrite an archive payload'):
            self.prepared()
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self.transcodes, [])

    def test_damaged_generated_sidecar_can_be_rebuilt(self):
        (self.derived / 'playback.json').write_text('{broken generated metadata', encoding='utf-8')
        self.assertFalse(playback_files_ready(self.session))
        self.prepared()
        self.assertEqual(len(self.transcodes), 2)
        self.assertTrue(playback_files_ready(self.session))
        self.assert_archives_unchanged()


class WorkerHeartbeatTests(unittest.TestCase):
    def test_independent_heartbeat_keeps_active_phase_and_counts(self):
        with tempfile.TemporaryDirectory(prefix='vln-heartbeat-') as directory:
            path = Path(directory) / 'worker_status.json'
            heartbeat_seen = threading.Event()
            snapshots = []
            def record(file, data):
                atomic_json(file, data)
                snapshots.append(dict(data))
                if sum(item['state'] == 'preparing' for item in snapshots) >= 2:
                    heartbeat_seen.set()
            status = WorkerStatus(path, poll_seconds=8, interval=.01)
            with patch('cpfs_pipeline_worker.atomic_json', side_effect=record):
                status.start()
                try:
                    status.update('preparing', 'robot/date/run', synced_count=3, prepared_count=2)
                    self.assertTrue(heartbeat_seen.wait(timeout=2), 'heartbeat did not run independently')
                finally:
                    status.close()
            result = read_json(path)
            self.assertEqual(result['state'], 'preparing')
            self.assertEqual(result['last_session'], 'robot/date/run')
            self.assertEqual((result['synced_count'], result['prepared_count']), (3, 2))
            times = [item['updated_at'] for item in snapshots if item['state'] == 'preparing']
            self.assertGreater(len(set(times)), 1)
            self.assertFalse(status.thread.is_alive())


class CompletedKeysTests(unittest.TestCase):
    def test_worker_discovers_all_robot_ids_without_a_filter(self):
        class Client:
            def list_objects(self, bucket, prefix, recursive=True):
                self.request = (bucket, prefix, recursive)
                return [SimpleNamespace(object_name=name) for name in (
                    'vln-recordings/raw/r1/2026-09-21/run-a/_SUCCESS',
                    'vln-recordings/raw/r2/2026-09-21/run-b/_SUCCESS',
                    'vln-recordings/raw/r1/2026-09-21/run-a/derived/_SUCCESS',
                    'vln-recordings/raw/r1/2026-09-21/_SUCCESS',
                )]
        client = Client()
        self.assertEqual(list(completed_keys(client, 'bucket', 'vln-recordings')),
                         ['vln-recordings/raw/r1/2026-09-21/run-a',
                          'vln-recordings/raw/r2/2026-09-21/run-b'])
        self.assertEqual(client.request, ('bucket', 'vln-recordings/raw/', True))

    def test_worker_can_keep_a_single_robot_compatibility_filter(self):
        class Client:
            def list_objects(self, bucket, prefix, recursive=True):
                self.prefix = prefix
                return [SimpleNamespace(object_name='vln-recordings/raw/r1/2026-09-21/run-a/_SUCCESS'),
                        SimpleNamespace(object_name='vln-recordings/raw/r2/2026-09-21/run-b/_SUCCESS')]
        client = Client()
        self.assertEqual(list(completed_keys(client, 'bucket', 'vln-recordings', 'r2')),
                         ['vln-recordings/raw/r2/2026-09-21/run-b'])
        self.assertEqual(client.prefix, 'vln-recordings/raw/r2/')


class SupervisorOwnershipTests(unittest.TestCase):
    def test_procfs_ownership_requires_exact_root_and_supervise_action(self):
        script = Path(__file__).with_name('manage_dev_services.py').resolve()
        root = Path(__file__).parent.resolve()
        command = [b'python', os.fsencode(script), b'supervise', b'--root', os.fsencode(root)]
        with patch.object(Path, 'read_bytes', return_value=b'\0'.join(command) + b'\0'):
            self.assertTrue(owns(123, script, root))
            self.assertFalse(owns(123, script, root / 'different-root'))
            self.assertFalse(owns(-1, script, root))
        for arguments in ([b'status', b'--root', os.fsencode(root)], [b'supervise'],
                          [b'supervise', b'--root'],
                          [b'supervise', b'--root', os.fsencode(root), b'--root', os.fsencode(root)]):
            with self.subTest(arguments=arguments), patch.object(Path, 'read_bytes', return_value=b'\0'.join(command[:2] + arguments)):
                self.assertFalse(owns(123, script, root))
        with patch.object(Path, 'read_bytes', return_value=b'\0'.join(command[:3] + [b'--root=' + os.fsencode(root)])):
            self.assertTrue(owns(123, script, root))


if __name__ == '__main__':
    unittest.main(verbosity=2)
