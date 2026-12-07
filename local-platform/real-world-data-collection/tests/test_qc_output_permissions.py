from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest

from qc_output_permissions import (make_shared_output_tree, prepare_shared_output_directory,
                                   prepare_shared_output_root)
from qc_workflow import atomic_json
from qc_workflow import QCWorkflow
import test_qc_workflow as workflow_fixtures


@contextmanager
def restrictive_umask():
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


@unittest.skipUnless(os.name == 'posix', 'POSIX permission semantics')
class SharedOutputPermissionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.parent = Path(self.temp.name)
        self.root = self.parent / 'episodes'

    def tearDown(self):
        self.temp.cleanup()

    def mode(self, path):
        return path.stat().st_mode & 0o777

    def test_publish_tree_with_restrictive_umask_does_not_touch_raw(self):
        parent_mode = self.mode(self.parent)
        with restrictive_umask():
            raw = self.parent / 'raw.mcap'
            raw.write_bytes(b'original')
            prepare_shared_output_root(self.root)
            prepare_shared_output_directory(self.root, self.root / '.staging')
            package = self.root / '.staging' / 'job'
            (package / 'meta').mkdir(parents=True)
            (package / 'meta/info.json').write_text('{}')
            (package / 'data.parquet').write_bytes(b'PAR1')
            make_shared_output_tree(self.root, package)
            prepare_shared_output_directory(self.root, self.root / 'versions')
            final = self.root / 'versions/job'
            package.rename(final)
        for path in [self.root, *self.root.rglob('*')]:
            self.assertEqual(self.mode(path), 0o777 if path.is_dir() else 0o666)
        self.assertEqual(self.mode(raw), 0o600)
        self.assertEqual(self.mode(self.parent), parent_mode)
        self.assertEqual(raw.read_bytes(), b'original')

    def test_atomic_index_replacement_stays_shared(self):
        with restrictive_umask():
            prepare_shared_output_root(self.root)
            for revision in range(2):
                atomic_json(self.root / 'ready.json', {'revision': revision}, shared_root=self.root)
                self.assertEqual(self.mode(self.root / 'ready.json'), 0o666)
        self.assertEqual(json.loads((self.root / 'ready.json').read_text()), {'revision': 1})

    def test_refuses_outside_root_and_does_not_chmod_parent(self):
        outside = self.parent / 'raw.mcap'
        outside.write_bytes(b'original')
        outside.chmod(0o600)
        with self.assertRaises(ValueError):
            make_shared_output_tree(self.root, outside)
        self.assertEqual(self.mode(outside), 0o600)

    def test_refuses_linked_root_or_internal_directory(self):
        outside = self.parent / 'raw'
        outside.mkdir(mode=0o700)
        self.root.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            prepare_shared_output_root(self.root)
        self.root.unlink()
        prepare_shared_output_root(self.root)
        (self.root / '.staging').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            prepare_shared_output_directory(self.root, self.root / '.staging/job')
        self.assertFalse((outside / 'job').exists())
        self.assertEqual(self.mode(outside), 0o700)

    def test_refuses_symbolic_and_hard_links_to_raw_files(self):
        outside = self.parent / 'raw.mcap'
        outside.write_bytes(b'original')
        outside.chmod(0o600)
        prepare_shared_output_root(self.root)
        for name, create, error in [('symlink', lambda p: p.symlink_to(outside), OSError),
                                    ('hardlink', lambda p: os.link(outside, p), ValueError)]:
            linked = self.root / name
            create(linked)
            with self.assertRaises(error):
                make_shared_output_tree(self.root, linked)
            self.assertEqual(self.mode(outside), 0o600)
            linked.unlink()


@unittest.skipUnless(os.name == 'posix', 'POSIX permission semantics')
class SharedConversionIntegrationTests(unittest.TestCase):
    setUp = workflow_fixtures.WorkflowTest.setUp
    tearDown = workflow_fixtures.WorkflowTest.tearDown

    def test_real_mcap_export_and_ready_index_are_shared(self):
        raw_mode = self.bag.stat().st_mode & 0o777
        qc_mode = self.qc.path.stat().st_mode & 0o777
        with restrictive_umask():
            self.workflow = QCWorkflow(self.qc, self.workflow.output_root,
                                       self.workflow.converter, shared_output=True)
            workflow_fixtures.WorkflowTest.test_true_converter_worker_end_to_end_on_closed_mcap_fixture(self)
        root = self.workflow.output_root
        for path in [root, *root.rglob('*')]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o777 if path.is_dir() else 0o666, str(path))
        self.assertEqual(self.bag.stat().st_mode & 0o777, raw_mode)
        self.assertEqual(self.qc.path.stat().st_mode & 0o777, qc_mode)


if __name__ == '__main__':
    unittest.main()
