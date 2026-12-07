"""Third-run upload audit, 2026-09-22 (local fixtures, zero remote actions).

Authorization scope: add only rec_20260922_114527_79abaee5 to sender,
receiver and launcher. Its recorder selection may remain present only when
phase is exactly done, episode is completed with ended_at, LOCAL_READY exists,
the API run_id matches, error is empty, no active recording flag is present,
and every MCAP has a closed footer. Missing/relative/descendant/mismatched
selection paths fail closed. Other selected phases stay blocked. Prior
two selected-session refusal semantics remain unchanged. Inventory/hash wire
format and receiver checksum/publication guards are not relaxed. No cleanup
capability is added to these upload tools.
"""
from contextlib import contextmanager
import hashlib
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import minio_robot_send as sender
import minio_cpfs_receive as receiver

THIRD = 'rec_20260922_114527_79abaee5'
FIRST = 'realworld_run_20260922_105214_8aa9e716'
SECOND = 'rec_20260922_110742_1575c94d'


@contextmanager
def recorder_status(session, phase='done', selected=True, override=None):
    value = {'phase': phase, 'session_dir': str(session) if selected else str(session.parent / 'other_recording'),
             'run_id': session.name if selected else 'other_recording', 'error': '', 'recording': False}
    if override is not None:
        value = override
    with patch.object(sender.urllib.request, 'urlopen', return_value=io.BytesIO(json.dumps(value).encode())):
        yield


def fixture(root, run=THIRD):
    session = root / run
    bag = session / 'raw/bag'
    bag.mkdir(parents=True)
    (session / 'episode.json').write_text(json.dumps({'episode_id': run, 'robot_id': 'ex001_robot7',
                                                   'recording_status': 'completed', 'ended_at': '2026-09-22T03:57:48Z'}))
    (session / 'LOCAL_READY').write_text('ready\n')
    (bag / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  storage_identifier: mcap\n')
    # Closure-only synthetic MCAP: a valid Header record and Footer envelope.
    # Content hash tests below treat all bytes as opaque, as the migration does.
    header = struct.pack('<I', 4) + b'ros2' + struct.pack('<I', 4) + b'test'
    data = (sender.MCAP_MAGIC + struct.pack('<BQ', 1, len(header)) + header
            + struct.pack('<BQQQI', 2, 20, 0, 0, 0) + sender.MCAP_MAGIC)
    (bag / 'bag_0.mcap').write_bytes(data)
    return session


class ThirdRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.session = fixture(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_exact_three_run_whitelist(self):
        expected = {FIRST, SECOND, THIRD}
        self.assertEqual(sender.RUNS, expected)
        self.assertEqual(set(receiver.ALLOWED_RUN_IDS), expected)

    def test_selected_done_third_passes(self):
        with recorder_status(self.session):
            sender.active_guard(self.session)

    def test_selected_active_unknown_or_error_third_refused(self):
        for phase in ['recording', 'finalizing', 'stopping', 'error', 'upload_failed', 'idle', None, '', 'unknown', 'Done']:
            with self.subTest(phase=phase), recorder_status(self.session, phase):
                with self.assertRaisesRegex(RuntimeError, 'active or uncertain'):
                    sender.active_guard(self.session)

    def test_selected_prior_two_behavior_unchanged(self):
        for run in [FIRST, SECOND]:
            session = fixture(self.root, run)
            with self.subTest(run=run), recorder_status(session, 'done'):
                with self.assertRaisesRegex(RuntimeError, 'active or uncertain'):
                    sender.active_guard(session)
            with recorder_status(session, 'recording', selected=False):
                sender.active_guard(session)

    def test_non_object_api_refused(self):
        with recorder_status(self.session, override=['done']):
            with self.assertRaisesRegex(RuntimeError, 'not an object'):
                sender.active_guard(self.session)

    def test_missing_or_relative_selected_path_refused(self):
        for value in [None, '', '  ', 'relative/recording', 42]:
            status = {'phase': 'done', 'run_id': THIRD, 'error': '', 'recording': False, 'session_dir': value}
            with self.subTest(path=value), recorder_status(self.session, override=status):
                with self.assertRaisesRegex(RuntimeError, 'missing or not absolute'):
                    sender.active_guard(self.session)
        with recorder_status(self.session, override={'phase': 'done', 'run_id': THIRD, 'error': ''}):
            with self.assertRaisesRegex(RuntimeError, 'missing or not absolute'):
                sender.active_guard(self.session)

    def test_done_selected_run_identity_error_recording_contradictions(self):
        valid = {'phase': 'done', 'run_id': THIRD, 'session_dir': str(self.session), 'error': '', 'recording': False}
        for key, value in [('run_id', None), ('run_id', FIRST), ('error', None), ('error', 'disk full'),
                           ('recording', True), ('recording', 'true'), ('recording', 1)]:
            with self.subTest(key=key, value=value), recorder_status(self.session, override={**valid, key: value}):
                with self.assertRaisesRegex(RuntimeError, 'inconsistent'):
                    sender.active_guard(self.session)
        missing_error = {k: v for k, v in valid.items() if k != 'error'}
        with recorder_status(self.session, override=missing_error):
            with self.assertRaisesRegex(RuntimeError, 'inconsistent'):
                sender.active_guard(self.session)

    def test_descendant_or_run_id_path_mismatch_refused(self):
        for path, run in [(self.session / 'raw/bag', THIRD), (self.session / 'raw/bag', 'different'),
                          (self.root / 'different', THIRD)]:
            status = {'phase': 'done', 'run_id': run, 'session_dir': str(path), 'error': '', 'recording': False}
            with self.subTest(path=path, run=run), recorder_status(self.session, override=status):
                with self.assertRaisesRegex(RuntimeError, 'path/run identity mismatch'):
                    sender.active_guard(self.session)

    def test_missing_end_timestamp_or_ready_refused(self):
        episode = self.session / 'episode.json'
        value = json.loads(episode.read_text())
        value.pop('ended_at')
        episode.write_text(json.dumps(value))
        with recorder_status(self.session):
            with self.assertRaisesRegex(RuntimeError, 'end timestamp'):
                sender.active_guard(self.session)
        value['ended_at'] = '2026-09-22T03:57:48Z'
        episode.write_text(json.dumps(value))
        (self.session / 'LOCAL_READY').unlink()
        with recorder_status(self.session):
            with self.assertRaisesRegex(RuntimeError, 'readiness'):
                sender.active_guard(self.session)

    def test_completed_and_identity_required(self):
        episode = self.session / 'episode.json'
        original = json.loads(episode.read_text())
        for key, value in [('recording_status', 'recording'), ('episode_id', FIRST), ('robot_id', 'other')]:
            episode.write_text(json.dumps({**original, key: value}))
            with self.subTest(key=key), recorder_status(self.session):
                with self.assertRaisesRegex(RuntimeError, 'readiness'):
                    sender.active_guard(self.session)

    def test_footer_header_and_truncation_refused(self):
        path = self.session / 'raw/bag/bag_0.mcap'
        original = path.read_bytes()
        for invalid in [b'x'*len(original), original[:-8], original[:-37] + b'\x05' + original[-36:],
                        original[:-37] + struct.pack('<BQQQI', 2, 20, 1 << 62, 0, 0) + sender.MCAP_MAGIC]:
            path.write_bytes(invalid)
            with self.subTest(length=len(invalid)):
                with self.assertRaises(RuntimeError):
                    sender.closed_mcap_guard(self.session)

    def test_missing_metadata_or_bag_refused(self):
        (self.session / 'raw/bag/metadata.yaml').unlink()
        with self.assertRaisesRegex(RuntimeError, 'metadata'):
            sender.closed_mcap_guard(self.session)

    def test_source_signature_change_refused(self):
        original = sender.signature
        calls = [0]
        def altered(path):
            value = original(path)
            calls[0] += 1
            if calls[0] == 2:
                value['mtime_ns'] += 1
            return value
        with patch.object(sender, 'signature', side_effect=altered):
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                sender.closed_mcap_guard(self.session)

    def test_inventory_wire_format_and_receiver_hash_checks_unchanged(self):
        # Fresh response object for every independently performed active guard.
        def response(*args, **kwargs):
            return io.BytesIO(json.dumps({'phase': 'done', 'session_dir': str(self.session), 'run_id': THIRD, 'error': '', 'recording': False}).encode())
        with patch.object(sender.urllib.request, 'urlopen', side_effect=response):
            inv = sender.inventory(self.session)
        self.assertEqual(set(inv), {'schema_version', 'robot_id', 'date', 'run_id', 'source', 'chunk_size', 'files', 'total_bytes'})
        for row in inv['files']:
            self.assertEqual(set(row), {'path', 'sha256', 'size', 'mtime_ns', 'inode'})
            self.assertEqual(row['sha256'], hashlib.sha256((self.session / row['path']).read_bytes()).hexdigest())
        rows, size = receiver.validate_inventory(inv, THIRD)
        self.assertEqual(size, inv['total_bytes'])
        self.assertEqual(len(rows), 4)
        invalid = {**inv, 'total_bytes': size + 1}
        with self.assertRaises(receiver.MigrationError):
            receiver.validate_inventory(invalid, THIRD)

    def test_launcher_help_and_unknown_run_do_not_connect(self):
        launcher = Path(__file__).with_name('start_robot_minio_rescue.py')
        help_result = subprocess.run([sys.executable, str(launcher), '--help'], capture_output=True, text=True, timeout=10)
        self.assertEqual(help_result.returncode, 0)
        self.assertIn(THIRD, help_result.stdout)
        unknown = subprocess.run([sys.executable, str(launcher), '--run-id', 'not_authorized', '--prefix', 'unused', '--token', 'test'], capture_output=True, text=True, timeout=10)
        self.assertEqual(unknown.returncode, 2)
        self.assertIn('invalid choice', unknown.stderr)


if __name__ == '__main__':
    unittest.main()
