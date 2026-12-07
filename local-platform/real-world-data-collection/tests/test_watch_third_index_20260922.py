import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from watch_third_index_20260922 import (RUN, SESSION, canonical, validate_publication,
                                      receiver_last_record)


class ThirdIndexWatcherTests(unittest.TestCase):
    def evidence(self):
        inv = {'run_id': RUN, 'robot_id': 'ex001_robot7', 'date': '2026-09-22',
               'source': '/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22/' + RUN,
               'files': [{'path': 'raw/bag/bag_0.mcap', 'size': 100}], 'total_bytes': 100}
        marker = {'schema_version': 1, 'kind': 'migration_disk_verification', 'scope': 'raw_copy_only',
                  'status': 'verified', 'run_id': RUN, 'destination': str(SESSION),
                  'producer_ready': False, 'source_deleted': False, 'source_inventory': inv,
                  'source_inventory_sha256': hashlib.sha256(canonical(inv)).hexdigest(),
                  'file_count': 1, 'total_bytes': 100}
        last = {'status': 'published_verified_raw_copy', 'run_id': RUN, 'destination': str(SESSION),
                'file_count': 1, 'total_bytes': 100, 'verified_bytes': 100,
                'publication': {'method': 'exclusive_directory_hardlinks', 'staging_cleanup_remaining': []}}
        return marker, last

    def test_exact_third_complete_publication(self):
        marker, last = self.evidence()
        self.assertEqual(validate_publication(marker, last), hashlib.sha256(canonical(marker)).hexdigest())

    def test_wrong_run_incomplete_hash_or_pending_links_refused(self):
        for field, value in [('run_id', 'other'), ('destination', '/other'), ('source_deleted', True),
                             ('status', 'copying'), ('file_count', 2), ('source_inventory_sha256', 'wrong')]:
            marker, last = self.evidence()
            marker[field] = value
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                validate_publication(marker, last)
        for field, value in [('run_id', 'other'), ('verified_bytes', 99), ('status', 'receiving'),
                             ('publication', {'staging_cleanup_remaining': ['raw/bag/bag_0.mcap']})]:
            marker, last = self.evidence()
            last[field] = value
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                validate_publication(marker, last)

    def test_last_complete_log_record_is_used(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'receiver.log'
            self.assertEqual(receiver_last_record(log), {})
            log.write_text(json.dumps({'phase': 'receiving'}) + '\n' + json.dumps({'status': 'published_verified_raw_copy'}) + '\npartial', encoding='utf-8')
            self.assertEqual(receiver_last_record(log)['status'], 'published_verified_raw_copy')


if __name__ == '__main__':
    unittest.main()
