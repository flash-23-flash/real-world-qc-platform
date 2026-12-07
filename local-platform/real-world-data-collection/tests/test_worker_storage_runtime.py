import errno
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from robot_archive_safety import CONTRACT
from robot_return_worker import _load_known_sessions, _queue_scan, ready_sessions
from return_runtime import ReturnRuntime, StorageTransientError


class WorkerStorageRuntimeTests(unittest.TestCase):
    def test_missing_empty_and_malformed_catalog_do_not_crash_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / 'known.json'
            self.assertEqual(_load_known_sessions(catalog), set())
            for content in ('{}', '', '{', 'null', '[]', '{"sessions": null}',
                            '{"sessions": {}}', '{"sessions": "bad"}'):
                with self.subTest(content=content):
                    catalog.write_text(content, encoding='utf-8')
                    self.assertEqual(_load_known_sessions(catalog), set())
            catalog.write_text(json.dumps({'sessions': [None, 1, '',
                                'robot-a/2026-09-24/run-1']}), encoding='utf-8')
            self.assertEqual(_load_known_sessions(catalog), {'robot-a/2026-09-24/run-1'})

    def test_eio_during_known_session_probe_preserves_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            output, session = self.make_session(Path(directory))
            catalog = Path(directory) / 'known.json'
            relative = session.relative_to(output).as_posix()
            saved = json.dumps({'sessions': [relative]})
            catalog.write_text(saved, encoding='utf-8')
            known = {relative}
            with patch('robot_return_worker.ready_sessions', return_value=iter(())), \
                 patch('robot_return_worker.read_json', side_effect=OSError(errno.EIO, 'Input/output error')):
                with self.assertRaises(OSError):
                    _queue_scan(output, catalog, known, logger=_NullLogger())
            self.assertEqual(known, {relative})
            self.assertEqual(catalog.read_text(encoding='utf-8'), saved)

    def make_session(self, root):
        output = root / 'recordings'
        session = output / 'robot-a' / '2026-09-24' / 'run-1'
        session.mkdir(parents=True)
        (session / 'LOCAL_READY').write_text(json.dumps({
            'return_contract': CONTRACT, 'episode_id': 'run-1'}), encoding='utf-8')
        return output, session

    def test_ready_scan_propagates_eio_instead_of_empty_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'recordings'
            output.mkdir()
            with patch('robot_return_worker.os.scandir', side_effect=OSError(errno.EIO, 'Input/output error')):
                with self.assertRaises(OSError):
                    list(ready_sessions(output))

    def test_known_session_survives_an_empty_directory_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            output, session = self.make_session(Path(directory))
            catalog = Path(directory) / 'pipeline-logs' / 'known.json'
            known = {session.relative_to(output).as_posix()}
            with patch('robot_return_worker.ready_sessions', return_value=iter(())):
                rows = _queue_scan(output, catalog, known, logger=_NullLogger())
            self.assertEqual(rows, [session])
            self.assertEqual(json.loads(catalog.read_text())['sessions'], [
                'robot-a/2026-09-24/run-1'])

    def test_once_storage_error_is_finite_and_durable(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            runtime = ReturnRuntime(
                pipeline_root=Path(directory),
                scan=lambda: (_ for _ in ()).throw(StorageTransientError('disk EIO')),
                process=lambda _: calls.append(1),
                stop_event=_NeverStop(),
                logger=_NullLogger(),
            )
            status = runtime.run_loop(once=True)
            self.assertEqual(calls, [])
            self.assertEqual(status['state'], 'stopped')
            self.assertEqual(status['storage_error_count'], 1)
            self.assertEqual(status['last_error'], 'disk EIO')


class _NeverStop:
    def __init__(self):
        self.waits = []

    def is_set(self):
        return False

    def wait(self, seconds):
        self.waits.append(seconds)


class _NullLogger:
    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


if __name__ == '__main__':
    unittest.main()
