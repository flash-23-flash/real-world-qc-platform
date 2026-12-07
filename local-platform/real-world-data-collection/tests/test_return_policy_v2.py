"""Offline raw-first return and signed-reclamation tests (never contact a robot)."""
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cpfs_receipt import sign_receipt, verify_receipt
from pipeline_common import atomic_json, read_json, sha256
from robot_archive_safety import CONTRACT, MCAP_MAGIC, file_identity, unlink_exact_file
from robot_return_worker import freeze_manifest, process, ready_sessions, upload
from robot_verified_cleanup import receipt_expected, reclaim_locked


class Response(io.BytesIO):
    def release_conn(self):
        pass


class FakeMinio:
    def __init__(self):
        self.objects, self.metadata, self.puts = {}, {}, []
        self.fail_suffix = None

    @staticmethod
    def missing():
        error = IOError('fixture object missing')
        error.code = 'NoSuchKey'
        return error

    def stat_object(self, bucket, key):
        if key not in self.objects:
            raise self.missing()
        return SimpleNamespace(size=len(self.objects[key]), metadata=self.metadata.get(key, {}))

    def fput_object(self, bucket, key, path, **options):
        if self.fail_suffix and key.endswith(self.fail_suffix):
            raise IOError('fixture interrupted upload')
        self.objects[key] = Path(path).read_bytes()
        self.metadata[key] = {'x-amz-meta-' + k: v for k, v in options.get('metadata', {}).items()}
        self.puts.append(key)
        if options.get('progress'):
            options['progress'].update(len(self.objects[key]))

    def put_object(self, bucket, key, data, length, **options):
        self.objects[key] = data.read(length)
        self.puts.append(key)

    def get_object(self, bucket, key):
        if key not in self.objects:
            raise self.missing()
        return Response(self.objects[key])


class ReturnPolicyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.output = self.root / 'recordings'
        self.session = self.output / 'robot/date/run_1'
        (self.session / 'raw/bag').mkdir(parents=True)
        (self.session / 'raw/bag/metadata.yaml').write_text('closed: true', encoding='utf-8')
        (self.session / 'raw/bag/bag_0.mcap').write_bytes(MCAP_MAGIC + b'x' * 8192 + MCAP_MAGIC)
        atomic_json(self.session / 'episode.json', {'robot_id': 'robot', 'episode_id': 'run_1',
                    'recording_status': 'completed', 'ended_at': '2026-09-22T01:00:00+00:00', 'task_success': True})
        (self.session / 'events.jsonl').write_text('{}\n', encoding='utf-8')
        atomic_json(self.session / 'LOCAL_READY', {'return_contract': CONTRACT, 'episode_id': 'run_1'})
        self.private, self.public = self.root / 'private.pem', self.root / 'public.pem'
        key = Ed25519PrivateKey.generate()
        self.private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
        self.private.chmod(0o600)
        self.public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                              serialization.PublicFormat.SubjectPublicKeyInfo))
        self.args = SimpleNamespace(output=self.output, prefix='vln-recordings', bucket='test', cpfs_public_key=self.public)
        self.client = FakeMinio()

    def tearDown(self):
        self.temp.cleanup()

    def frozen(self):
        key, manifest, marker = freeze_manifest(self.session, self.output, self.args.prefix)
        return key, manifest, marker

    def receipt(self, manifest):
        payload = receipt_expected(manifest, sha256(self.session / 'manifest.json'))
        payload.update(cpfs_destination='/opt/vln-data/recordings/raw/robot/date/run_1',
                       verified_at='2026-09-22T01:02:00+00:00')
        return sign_receipt(payload, self.private)

    @staticmethod
    def simulated_unlink(session, relative, expected):
        # Pure cleanup-state tests on Windows use an explicit simulated unlink.
        # The real POSIX no-follow syscall is separately tested on Linux.
        path = session / relative
        if file_identity(path) != expected:
            raise ValueError('changed fixture')
        path.unlink()

    def test_signature_roundtrip(self):
        _, manifest, _ = self.frozen()
        value = verify_receipt(self.receipt(manifest), self.public, receipt_expected(manifest, sha256(self.session / 'manifest.json')))
        self.assertEqual(value['episode_id'], 'run_1')

    def test_tampered_signature_rejected(self):
        _, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        envelope['payload']['total_bytes'] += 1
        with self.assertRaises(ValueError):
            verify_receipt(envelope, self.public, {})

    def test_unknown_key_rejected(self):
        _, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        other = Ed25519PrivateKey.generate().public_key()
        self.public.write_bytes(other.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        with self.assertRaises(ValueError):
            verify_receipt(envelope, self.public, {})

    def test_receipt_wrong_manifest_or_identity_rejected(self):
        _, manifest, _ = self.frozen()
        for field, value in [('manifest_sha256', 'f' * 64), ('episode_id', 'different'), ('remote_root', 'elsewhere')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_receipt(self.receipt(manifest), self.public, {field: value})

    def test_forged_unsigned_cpfs_status_cannot_clean(self):
        key, _, _ = self.frozen()
        self.client.objects[key + '/_CPFS_STATUS.json'] = json.dumps({
            'schema_version': 'vln-cpfs-progress-1', 'remote_root': key, 'state': 'cpfs_verified'}).encode()
        process(self.session, self.args, self.client)
        self.assertEqual(read_json(self.session / 'return_status.json')['state'], 'awaiting_cpfs')
        self.assertTrue((self.session / 'raw/bag/bag_0.mcap').is_file())

    def test_bad_receipt_manual_review_without_delete(self):
        key, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        envelope['signature'] = 'bad'
        self.client.objects[key + '/_CPFS_VERIFIED.json'] = json.dumps(envelope).encode()
        process(self.session, self.args, self.client)
        state = read_json(self.session / 'return_status.json')
        self.assertTrue(state['manual_review_required'])
        self.assertTrue((self.session / 'raw/bag/bag_0.mcap').exists())

    def test_legacy_ready_not_enrolled(self):
        atomic_json(self.session / 'LOCAL_READY', {})
        self.assertEqual(list(ready_sessions(self.output)), [])
        with self.assertRaises(ValueError):
            self.frozen()

    def test_legacy_manifest_not_adopted(self):
        atomic_json(self.session / 'manifest.json', {'schema_version': 'old'})
        with self.assertRaises(ValueError):
            self.frozen()

    def test_incomplete_mcap_never_uploads(self):
        (self.session / 'raw/bag/bag_0.mcap').write_bytes(MCAP_MAGIC + b'unclosed')
        with self.assertRaises(ValueError):
            upload(self.session, self.output, self.client, 'test', self.args.prefix)
        self.assertFalse(self.client.puts)

    def test_closed_sqlite_bag_is_supported_without_derivation(self):
        (self.session / 'raw/bag/bag_0.mcap').unlink()
        with sqlite3.connect(self.session / 'raw/bag/bag_0.db3') as db:
            db.execute('CREATE TABLE topics(id INTEGER)')
            db.execute('CREATE TABLE messages(id INTEGER)')
            db.execute('INSERT INTO messages VALUES (1)')
        db.close()
        atomic_json(self.session / 'LOCAL_READY', {'return_contract': CONTRACT, 'storage_id': 'sqlite3'})
        key = upload(self.session, self.output, self.client, 'test', self.args.prefix)
        self.assertIn(key + '/raw/bag/bag_0.db3', self.client.objects)
        self.assertFalse((self.session / 'derived').exists())

    def test_sqlite_sidecar_journal_refused(self):
        (self.session / 'raw/bag/bag_0.mcap').unlink()
        with sqlite3.connect(self.session / 'raw/bag/bag_0.db3') as db:
            db.execute('CREATE TABLE topics(id INTEGER)')
            db.execute('CREATE TABLE messages(id INTEGER)')
        db.close()
        (self.session / 'raw/bag/bag_0.db3-wal').write_bytes(b'unfinished writer journal')
        atomic_json(self.session / 'LOCAL_READY', {'return_contract': CONTRACT, 'storage_id': 'sqlite3'})
        with self.assertRaises(ValueError):
            self.frozen()

    def test_closed_recorder_command_and_log_are_backed_up_but_retained(self):
        (self.session / 'recording_command.json').write_text('{}', encoding='utf-8')
        (self.session / 'recorder.log').write_text('closed cleanly', encoding='utf-8')
        _, manifest, _ = self.frozen()
        names = {row['path'] for row in manifest['files']}
        self.assertTrue({'recording_command.json', 'recorder.log'}.issubset(names))
        with patch('robot_verified_cleanup.unlink_exact_file', self.simulated_unlink):
            reclaim_locked(self.session, self.output, manifest, self.receipt(manifest), self.public)
        self.assertTrue((self.session / 'recorder.log').exists())
        self.assertTrue((self.session / 'recording_command.json').exists())

    def test_upload_retry_skips_complete_objects(self):
        self.client.fail_suffix = 'bag_0.mcap'
        with self.assertRaises(IOError):
            upload(self.session, self.output, self.client, 'test', self.args.prefix)
        self.assertFalse(any(name.endswith('/_SUCCESS') for name in self.client.puts))
        first_count = sum(name.endswith('/episode.json') for name in self.client.puts)
        self.client.fail_suffix = None
        upload(self.session, self.output, self.client, 'test', self.args.prefix)
        self.assertEqual(sum(name.endswith('/episode.json') for name in self.client.puts), first_count)
        self.assertTrue(self.client.puts[-1].endswith('/_SUCCESS'))

    def test_uploaded_wrong_object_size_not_reused(self):
        key, manifest, _ = self.frozen()
        row = next(row for row in manifest['files'] if row['path'].endswith('.mcap'))
        object_key = key + '/' + row['path']
        self.client.objects[object_key] = b'wrong'
        self.client.metadata[object_key] = {'x-amz-meta-vln-sha256': row['sha256']}
        upload(self.session, self.output, self.client, 'test', self.args.prefix)
        self.assertEqual(len(self.client.objects[object_key]), row['bytes'])

    def test_changed_source_refuses_cleanup(self):
        _, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        (self.session / 'raw/bag/bag_0.mcap').write_bytes(b'changed')
        with self.assertRaises(ValueError), patch('robot_verified_cleanup.unlink_exact_file') as unlink:
            reclaim_locked(self.session, self.output, manifest, envelope, self.public)
        unlink.assert_not_called()

    def test_same_size_content_change_even_restored_mtime_refuses(self):
        _, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        path = self.session / 'raw/bag/bag_0.mcap'
        before = path.stat()
        with path.open('r+b') as stream:
            stream.seek(10)
            stream.write(b'q')
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaises(ValueError):
            reclaim_locked(self.session, self.output, manifest, envelope, self.public)
        self.assertTrue(path.exists())

    def test_unexpected_payload_refuses_cleanup(self):
        _, manifest, _ = self.frozen()
        (self.session / 'raw/another-current-recording.mcap').write_bytes(b'do not touch')
        with self.assertRaises(ValueError):
            reclaim_locked(self.session, self.output, manifest, self.receipt(manifest), self.public)

    def test_missing_payload_without_journal_refuses(self):
        _, manifest, _ = self.frozen()
        (self.session / 'raw/bag/bag_0.mcap').unlink()
        with self.assertRaises(ValueError):
            reclaim_locked(self.session, self.output, manifest, self.receipt(manifest), self.public)

    def test_verified_cleanup_preserves_metadata_and_is_idempotent(self):
        _, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        with patch('robot_verified_cleanup.unlink_exact_file', self.simulated_unlink):
            result = reclaim_locked(self.session, self.output, manifest, envelope, self.public)
            repeated = reclaim_locked(self.session, self.output, manifest, envelope, self.public)
        self.assertEqual(result['state'], 'cleaned')
        self.assertEqual(result['deleted_bytes'], repeated['deleted_bytes'])
        self.assertTrue((self.session / 'episode.json').is_file())
        self.assertTrue((self.session / 'events.jsonl').is_file())
        self.assertTrue((self.session / 'LOCAL_READY').is_file())
        self.assertFalse((self.session / 'raw/bag/bag_0.mcap').exists())

    def test_crash_after_unlink_before_journal_resumes(self):
        _, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        def crash(session, relative, expected):
            self.simulated_unlink(session, relative, expected)
            raise IOError('simulated crash before journal completion')
        with patch('robot_verified_cleanup.unlink_exact_file', crash), self.assertRaises(IOError):
            reclaim_locked(self.session, self.output, manifest, envelope, self.public)
        self.assertTrue(any(item['state'] == 'pending_unlink' for item in read_json(self.session / 'cleanup_journal.json')['files'].values()))
        with patch('robot_verified_cleanup.unlink_exact_file', self.simulated_unlink):
            result = reclaim_locked(self.session, self.output, manifest, envelope, self.public)
        self.assertEqual(result['state'], 'cleaned')

    def test_journal_with_unsigned_path_refuses(self):
        _, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        with patch('robot_verified_cleanup.unlink_exact_file', side_effect=IOError('interrupted')):
            with self.assertRaises(IOError):
                reclaim_locked(self.session, self.output, manifest, envelope, self.public)
        journal = read_json(self.session / 'cleanup_journal.json')
        journal['files']['../../other'] = {'state': 'pending_unlink'}
        atomic_json(self.session / 'cleanup_journal.json', journal)
        with self.assertRaises(ValueError):
            reclaim_locked(self.session, self.output, manifest, envelope, self.public)

    def test_active_lease_blocks_worker(self):
        from recorder_runtime import SessionLease
        lease = SessionLease(self.session)
        lease.acquire()
        try:
            process(self.session, self.args, self.client)
        finally:
            lease.release()
        self.assertFalse(self.client.puts)
        self.assertFalse((self.session / 'return_status.json').exists())

    def test_other_session_progresses_while_first_awaits_cpfs(self):
        process(self.session, self.args, self.client)
        other = self.output / 'robot/date/run_2'
        (other / 'raw/bag').mkdir(parents=True)
        for filename in ('bag_0.mcap', 'metadata.yaml'):
            (other / 'raw/bag' / filename).write_bytes((self.session / 'raw/bag' / filename).read_bytes())
        episode = read_json(self.session / 'episode.json')
        episode['episode_id'] = 'run_2'
        atomic_json(other / 'episode.json', episode)
        atomic_json(other / 'LOCAL_READY', {'return_contract': CONTRACT, 'episode_id': 'run_2'})
        process(other, self.args, self.client)
        self.assertEqual(read_json(other / 'return_status.json')['state'], 'awaiting_cpfs')

    def test_worker_signed_receipt_cleanup_and_restart(self):
        key, manifest, _ = self.frozen()
        self.client.objects[key + '/_CPFS_VERIFIED.json'] = json.dumps(self.receipt(manifest)).encode()
        with patch('robot_verified_cleanup.unlink_exact_file', self.simulated_unlink):
            process(self.session, self.args, self.client)
            process(self.session, self.args, self.client)
        self.assertEqual(read_json(self.session / 'return_status.json')['state'], 'cleaned')
        self.assertTrue((self.session / '_CPFS_VERIFIED.json').is_file())
        self.assertFalse((self.session / 'raw/bag/bag_0.mcap').exists())

    def test_disappeared_remote_marker_is_republished(self):
        process(self.session, self.args, self.client)
        key, _, _ = self.frozen()
        del self.client.objects[key + '/_SUCCESS']
        process(self.session, self.args, self.client)
        self.assertIn(key + '/_SUCCESS', self.client.objects)
        self.assertEqual(read_json(self.session / 'return_status.json')['state'], 'awaiting_cpfs')

    def test_disappeared_remote_payload_is_repaired(self):
        process(self.session, self.args, self.client)
        key, _, _ = self.frozen()
        del self.client.objects[key + '/raw/bag/bag_0.mcap']
        status = read_json(self.session / 'return_status.json')
        status['remote_inventory_checked_at'] = 0
        atomic_json(self.session / 'return_status.json', status)
        process(self.session, self.args, self.client)
        self.assertIn(key + '/raw/bag/bag_0.mcap', self.client.objects)

    def test_conflicting_remote_commit_is_not_overwritten(self):
        key, _, _ = self.frozen()
        hostile = json.dumps({'manifest_sha256': '0' * 64}).encode()
        self.client.objects[key + '/_SUCCESS'] = hostile
        process(self.session, self.args, self.client)
        self.assertEqual(self.client.objects[key + '/_SUCCESS'], hostile)
        self.assertTrue(read_json(self.session / 'return_status.json')['manual_review_required'])
        self.assertFalse(self.client.puts)

    @unittest.skipUnless(os.name == 'posix', 'real no-follow dirfd unlink requires Linux')
    def test_real_posix_unlink_only_exact_file(self):
        path = self.session / 'raw/bag/metadata.yaml'
        unlink_exact_file(self.session, 'raw/bag/metadata.yaml', file_identity(path))
        self.assertFalse(path.exists())
        self.assertTrue((self.session / 'raw/bag/bag_0.mcap').exists())

    @unittest.skipUnless(os.name == 'posix', 'real no-follow cleanup requires Linux')
    def test_real_posix_complete_reclaim(self):
        from recorder_runtime import SessionLease
        _, manifest, _ = self.frozen()
        lease = SessionLease(self.session)
        lease.acquire()
        try:
            result = reclaim_locked(self.session, self.output, manifest, self.receipt(manifest), self.public)
        finally:
            lease.release()
        self.assertEqual(result['files_deleted'], 2)
        self.assertFalse((self.session / 'raw/bag/bag_0.mcap').exists())

    @unittest.skipUnless(os.name == 'posix', 'POSIX symlink negative test')
    def test_symlinked_payload_and_private_key_rejected(self):
        outside = self.root / 'outside.mcap'
        outside.write_bytes(MCAP_MAGIC + MCAP_MAGIC)
        (self.session / 'raw/bag/bag_0.mcap').unlink()
        (self.session / 'raw/bag/bag_0.mcap').symlink_to(outside)
        with self.assertRaises(ValueError):
            self.frozen()
        alias = self.root / 'private_alias.pem'
        alias.symlink_to(self.private)
        payload = {'schema_version': 'vln-cpfs-verification-1', 'robot_id': 'r', 'episode_id': 'e',
                   'remote_root': 'a/raw/r/d/e', 'manifest_sha256': 'a' * 64, 'file_count': 1,
                   'total_bytes': 1, 'cpfs_destination': '/opt/vln-data/e', 'verified_at': '2026-09-22T00:00:00Z'}
        with self.assertRaises(ValueError):
            sign_receipt(payload, alias)

    @unittest.skipUnless(os.name == 'posix', 'private PEM mode enforcement is POSIX')
    def test_world_readable_private_key_refused(self):
        _, manifest, _ = self.frozen()
        self.private.chmod(0o644)
        with self.assertRaises(ValueError):
            self.receipt(manifest)


if __name__ == '__main__':
    unittest.main()
