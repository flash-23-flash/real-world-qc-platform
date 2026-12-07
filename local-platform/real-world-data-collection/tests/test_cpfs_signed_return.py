"""Offline CPFS signer tests; no robot/source deletion or real credentials."""
import hashlib
import json
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

from publish_cpfs_receipt import RemoteProgress, publish_receipt
from sync_cpfs_session import sync_session
from test_sync_cpfs_session import FakeClient, encode, SESSION_KEY, PREFIX, RUN_ID, ROBOT_ID


class WritableFake(FakeClient):
    def put_object(self, bucket, key, data, length, **kwargs):
        self.objects[key] = data.read(length)


class SignedReturnTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.dest = self.root / 'data'
        self.private = self.root / 'private.pem'
        self.public = self.root / 'public.pem'
        key = Ed25519PrivateKey.generate()
        self.private.write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self.public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo))
        self.private.chmod(0o600)
        payloads = {'episode.json': encode({'episode_id': RUN_ID, 'robot_id': ROBOT_ID,
                    'recording_status': 'completed'}), 'raw/bag/test.mcap': b'offline fixture only'}
        self.rows = [{'path': p, 'bytes': len(b), 'sha256': hashlib.sha256(b).hexdigest()} for p,b in payloads.items()]
        self.manifest = {'contract': 'vln-raw-first-1', 'schema_version': 'vln-realworld-multimodal-0.1',
                         'episode_id': RUN_ID, 'robot_id': ROBOT_ID, 'files': self.rows,
                         'upload': {'remote_root': SESSION_KEY}}
        manifest = encode(self.manifest)
        marker = encode({'episode_id': RUN_ID, 'manifest_sha256': hashlib.sha256(manifest).hexdigest(), 'files':len(self.rows)})
        objects = {SESSION_KEY+'/'+p:b for p,b in payloads.items()}
        objects.update({SESSION_KEY+'/manifest.json':manifest, SESSION_KEY+'/_SUCCESS':marker})
        self.client = WritableFake(objects)
        self.final = sync_session(self.client,'test',SESSION_KEY,PREFIX,self.dest)

    def publish(self):
        return publish_receipt(self.client, 'test', SESSION_KEY, PREFIX, self.dest, self.private)

    @unittest.skipUnless(sys.platform == 'linux', 'receipt destination must be an absolute Linux CPFS mount')
    def test_verified_copy_produces_bound_signature(self):
        from cpfs_receipt import verify_receipt
        receipt = self.publish()
        expected = {'episode_id': RUN_ID, 'robot_id': ROBOT_ID, 'remote_root': SESSION_KEY,
                    'manifest_sha256': hashlib.sha256(encode(self.manifest)).hexdigest(),
                    'file_count': len(self.rows), 'total_bytes':sum(r['bytes'] for r in self.rows),
                    'cpfs_destination':str(self.final)}
        payload = verify_receipt(receipt,self.public,expected)
        self.assertEqual(payload['episode_id'],RUN_ID)
        self.assertEqual(json.loads(self.client.objects[SESSION_KEY+'/_CPFS_VERIFIED.json']), receipt)

    def test_disk_corruption_never_publishes_receipt(self):
        (self.final/'raw/bag/test.mcap').write_bytes(b'bad')
        with self.assertRaises(ValueError):self.publish()
        self.assertNotIn(SESSION_KEY+'/_CPFS_VERIFIED.json',self.client.objects)

    def test_legacy_contract_cannot_authorize_cleanup(self):
        with patch('publish_cpfs_receipt.validate_manifest', return_value=({**self.manifest,'contract':'legacy'},self.rows)):
            with self.assertRaises(ValueError):self.publish()
        self.assertNotIn(SESSION_KEY+'/_CPFS_VERIFIED.json',self.client.objects)

    def test_progress_is_not_a_cleanup_receipt(self):
        progress=RemoteProgress(self.client,'test',SESSION_KEY,interval=0)
        progress('cpfs_verifying',10,100,force=True)
        value=json.loads(self.client.objects[SESSION_KEY+'/_CPFS_STATUS.json'])
        self.assertEqual(value['verified_bytes'],10)
        self.assertNotIn('signature',value)
        self.assertNotIn(SESSION_KEY+'/_CPFS_VERIFIED.json',self.client.objects)

    def test_mismatched_cpfs_proof_is_rejected(self):
        (self.final/'CPFS_READY').write_text('{}',encoding='utf-8')
        with self.assertRaises(ValueError):self.publish()

    def test_preview_uses_session_id_and_explicit_dataset_root(self):
        from cpfs_pipeline_worker import prepare_raw_timeline
        timeline=self.root/'timeline'
        (timeline/'.venv/bin').mkdir(parents=True)
        (timeline/'.venv/bin/python').touch()
        (timeline/'code').mkdir()
        (timeline/'code/timeline_index.py').touch()
        with patch('cpfs_pipeline_worker.subprocess.run') as run:
            prepare_raw_timeline(self.final,timeline)
        args=run.call_args.args[0]
        self.assertEqual(args[args.index('--root')+1],str(self.dest))
        self.assertEqual(args[args.index('--session')+1],RUN_ID)


if __name__=='__main__':unittest.main()
