import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    'daily_stats_deployment', Path(__file__).with_name('deploy_daily_collection_stats.py'))
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)


class StaticDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / 'workspace'
        self.data = self.root / 'cpfs' / 'replay_static'
        self.qc = self.workspace / 'qc_static'
        self.qc_entry = self.root / 'release' / 'replay_static'
        self.stage = self.workspace / 'daily_collection_stats.fixture'
        for directory in (self.workspace, self.data, self.qc, self.qc_entry.parent,
                          self.stage / 'replay_static'):
            directory.mkdir(parents=True, exist_ok=True)
        try:
            self.qc_entry.symlink_to(self.qc, target_is_directory=True)
        except OSError as exc:
            self.skipTest('directory symlinks unavailable: ' + str(exc))
        for name in deploy.FILES:
            (self.data / name).write_text('data old ' + name)
            (self.qc / name).write_text('qc old ' + name)
            (self.stage / 'replay_static' / name).write_text('new ' + name)
        (self.data / 'data.html').write_text('<html>untouched</html>')
        (self.qc / 'qc_workbench.js').write_text('untouched QC')
        self.expected = {'data': deploy.files_hashes(self.data), 'qc': deploy.files_hashes(self.qc)}
        self.new = deploy.files_hashes(self.stage / 'replay_static')
        for name, value in {'WORKSPACE': self.workspace, 'DATA_STATIC': self.data,
                            'QC_STATIC': self.qc, 'QC_ENTRY': self.qc_entry,
                            'EXPECTED': self.expected}.items():
            patcher = patch.object(deploy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(deploy, 'http_hashes', self.http_hashes)
        patcher.start()
        self.addCleanup(patcher.stop)

    def http_hashes(self, port):
        root = self.data if port == deploy.PORTS['data'] else self.qc
        return {name: deploy.digest(root / name) for name in deploy.FILES}

    def plan(self):
        self.assertEqual(deploy.stage_path(str(self.stage)), self.stage)
        return deploy.preflight(self.stage)

    def test_preflight_is_read_only(self):
        before = sorted(str(p) for p in self.root.rglob('*'))
        self.plan()
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob('*')))

    def test_success_preserves_every_other_asset(self):
        result = deploy.apply(self.stage, self.plan())
        self.assertEqual(result['state'], 'committed')
        self.assertTrue(self.data.is_symlink())
        self.assertEqual(self.http_hashes(8095), self.new)
        self.assertEqual(self.http_hashes(8096), self.new)
        self.assertEqual((self.data / 'data.html').read_text(), '<html>untouched</html>')
        self.assertEqual((self.qc / 'qc_workbench.js').read_text(), 'untouched QC')
        self.assertEqual(deploy.files_hashes(Path(result['data_backup'])), self.expected['data'])
        self.assertEqual(deploy.files_hashes(Path(result['qc_backup'])), self.expected['qc'])
        self.assertTrue(Path(result['manifest']).is_file())

    def test_http_failure_rolls_back_both_sites(self):
        plan = self.plan()
        original = deploy.require_live
        def fail_only_new(expected):
            if expected['data'] == self.new:
                raise RuntimeError('fixture live failure')
            return original(expected)
        with patch.object(deploy, 'require_live', fail_only_new):
            with self.assertRaisesRegex(RuntimeError, 'rolled_back'):
                deploy.apply(self.stage, plan)
        self.assertFalse(self.data.is_symlink())
        self.assertEqual(self.http_hashes(8095), self.expected['data'])
        self.assertEqual(self.http_hashes(8096), self.expected['qc'])

    def test_partial_qc_write_failure_rolls_back(self):
        plan = self.plan()
        original = deploy.replace_file
        def fail_second(source, target):
            if target == self.qc / 'timeline.css' and source.parent.name == 'replay_static':
                raise RuntimeError('fixture file failure')
            original(source, target)
        with patch.object(deploy, 'replace_file', fail_second):
            with self.assertRaisesRegex(RuntimeError, 'rolled_back'):
                deploy.apply(self.stage, plan)
        self.assertFalse(self.data.is_symlink())
        self.assertEqual(self.http_hashes(8095), self.expected['data'])
        self.assertEqual(self.http_hashes(8096), self.expected['qc'])

    def test_unexpected_asset_hash_refuses_preflight(self):
        (self.qc / 'timeline.js').write_text('concurrent update')
        with self.assertRaisesRegex(RuntimeError, 'production files changed'):
            self.plan()

    def test_changed_unrelated_data_asset_refuses_swap(self):
        plan = self.plan()
        (self.data / 'data.html').write_text('concurrent update')
        with self.assertRaisesRegex(RuntimeError, 'copied static tree differs'):
            deploy.apply(self.stage, plan)
        self.assertFalse(self.data.is_symlink())
        self.assertEqual(self.http_hashes(8096), self.expected['qc'])

    def test_stage_escape_and_symlink_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'direct child'):
            deploy.stage_path(str(self.workspace))
        alias = self.workspace / 'daily_collection_stats.alias'
        alias.symlink_to(self.stage, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, 'exact real directory'):
            deploy.stage_path(str(alias))


if __name__ == '__main__':
    unittest.main()
