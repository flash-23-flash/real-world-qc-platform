import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import copy_cpfs_local as c


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.run = c.RUNS[0]
        self.payloads = {'episode.json': b'{"recording_status":"completed"}',
                         'raw/bag/bag_0.mcap': b'0123456789abcdef' * 10}
        files = [{'path': k, 'size': len(v), 'sha256': hashlib.sha256(v).hexdigest()}
                 for k, v in self.payloads.items()]
        inventory = {'run_id': self.run, 'files': files}
        self.marker = {'run_id': self.run, 'status': 'verified',
                       'destination': c.REMOTE + '/' + self.run, 'source_inventory': inventory,
                       'source_inventory_sha256': hashlib.sha256(json.dumps(inventory, sort_keys=True,
                           separators=(',', ':')).encode()).hexdigest(),
                       'total_bytes': sum(len(x) for x in self.payloads.values())}

    def tearDown(self):
        self.tmp.cleanup()

    def transfer(self):
        def chunk(remote, part, offset, length, url=None):
            rel = remote.split('/' + self.run + '/')[1]
            data = self.payloads[rel][offset:offset+length]
            with part.open('r+b') as f:
                f.seek(offset); f.write(data)
            return offset, length, hashlib.sha256(data).hexdigest()
        free = type('Disk', (), {'free': 200 * 1024**3})()
        with patch.object(c, 'remote_json', return_value=self.marker), \
             patch.object(c, 'copy_chunk', side_effect=chunk), \
             patch.object(c.shutil, 'disk_usage', return_value=free):
            c.copy_session(self.root, self.run, 2, lambda *a, **k: None, 'ssh')

    def test_verified_complete_and_reusable(self):
        self.transfer(); self.transfer()
        dest = self.root / 'raw/ex001_robot7/2026-09-22' / self.run
        result = json.loads((dest / 'LOCAL_COPY_VERIFIED.json').read_text())
        self.assertTrue(result['all_file_sha256_verified'])
        self.assertEqual(result['file_count'], 2)
        for name, data in self.payloads.items():
            self.assertEqual((dest/name).read_bytes(), data)

    def test_existing_conflict_never_overwritten(self):
        self.transfer()
        p = self.root / 'raw/ex001_robot7/2026-09-22' / self.run / 'episode.json'
        p.write_bytes(b'user data')
        with self.assertRaisesRegex(ValueError, 'refusing overwrite'):
            self.transfer()
        self.assertEqual(p.read_bytes(), b'user data')

    def test_marker_tamper_refused(self):
        self.marker['source_inventory']['files'][0]['sha256'] = 'bad'
        with self.assertRaisesRegex(ValueError, 'verification marker'):
            self.transfer()

    def test_unsafe_paths(self):
        for name in ('/tmp/a', '../a', 'raw/../a', 'C:/a', 'raw\\a', 'a//b', 'a./b'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                c.safe_relative(name)

    def test_interrupted_partial_recopied(self):
        cache = self.root / '.download-cache' / self.run
        cache.mkdir(parents=True)
        (cache/'raw__bag__bag_0.mcap.partial').write_bytes(b'x' * 160)
        self.transfer()
        p = self.root/'raw/ex001_robot7/2026-09-22'/self.run/'raw/bag/bag_0.mcap'
        self.assertEqual(p.read_bytes(), self.payloads['raw/bag/bag_0.mcap'])


if __name__ == '__main__':
    unittest.main()
