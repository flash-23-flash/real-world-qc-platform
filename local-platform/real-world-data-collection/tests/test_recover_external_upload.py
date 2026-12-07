"""Offline tests for the external recovery uploader (no MinIO/network)."""
from __future__ import annotations

import io
import copy
import json
from pathlib import Path
import tempfile
import unittest

import recover_external_upload as recovery


class Missing(Exception):
    code = "NoSuchKey"


class Head:
    def __init__(self, data, metadata=None):
        self.size = len(data)
        self.metadata = metadata or {}


class FakeMinio:
    def __init__(self):
        self.objects = {}
        self.uploads = []

    def bucket_exists(self, *_):
        raise AssertionError("recovery must not probe bucket permissions")

    def stat_object(self, bucket, key):
        if (bucket, key) not in self.objects:
            raise Missing()
        data, metadata = self.objects[(bucket, key)]
        return Head(data, metadata)

    def get_object(self, bucket, key):
        if (bucket, key) not in self.objects:
            raise Missing()
        return io.BytesIO(self.objects[(bucket, key)][0])

    def fput_object(self, bucket, key, filename, metadata=None, progress=None, **kwargs):
        data = Path(filename).read_bytes()
        if progress:
            progress.update(len(data))
        self.objects[(bucket, key)] = (data, {"x-amz-meta-vln-sha256": metadata["vln-sha256"]})
        self.uploads.append(key)

    def put_object(self, bucket, key, stream, length, **kwargs):
        self.objects[(bucket, key)] = (stream.read(length), {})
        self.uploads.append(key)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="vln-recovery-test-")
        root = Path(self.temp.name)
        self.source = root / "robot-a" / "2026-09-27" / "sid-1"
        self.source.mkdir(parents=True)
        (self.source / "episode.json").write_text(json.dumps({
            "episode_id": "sid-1", "run_id": "sid-1", "robot_id": "robot-a",
            "recording_status": "failed", "ended_at": "2026-09-27T01:00:00+00:00"}), encoding="utf-8")
        (self.source / "LOCAL_READY").write_text(json.dumps({"return_contract": "legacy"}), encoding="utf-8")
        (self.source / "return_status.json").write_text('{"state":"failed"}', encoding="utf-8")
        bag = self.source / "raw" / "bag"
        bag.mkdir(parents=True)
        # Valid header and deliberately absent footer: bytes must still be archived.
        (bag / "recording.mcap").write_bytes(recovery.MCAP_MAGIC + b"payload")
        (bag / "metadata.yaml").write_text("storage_identifier: mcap\n", encoding="utf-8")
        self.state = root / "system-state"
        self.client = FakeMinio()

    def tearDown(self):
        # SessionLease intentionally retains lock files; remove the test-only
        # state lock so Windows can remove the temporary directory.
        lock = self.state / ".session.lock"
        if lock.exists():
            lock.unlink()
        self.temp.cleanup()

    def run_upload(self):
        return recovery.upload_session(self.source, self.state, self.client,
                                        bucket="bucket", prefix="vln-recordings")

    def test_failed_missing_footer_is_truthful_and_source_unchanged(self):
        before = {p.relative_to(self.source): p.read_bytes() for p in self.source.rglob("*") if p.is_file()}
        key = self.run_upload()
        manifest = json.loads(self.client.objects[("bucket", key + "/manifest.json")][0])
        report = json.loads(self.client.objects[("bucket", key + "/archive_report.json")][0])
        self.assertEqual(manifest["recording_status"], "failed")
        self.assertFalse(manifest["recording_success"])
        self.assertFalse(report["bag"]["bags"][0]["footer_ok"])
        self.assertFalse((self.source / "_SUCCESS").exists())
        self.assertEqual(before, {p.relative_to(self.source): p.read_bytes() for p in self.source.rglob("*") if p.is_file()})

    def test_completed_missing_footer_is_archived_but_not_success(self):
        episode = json.loads((self.source / "episode.json").read_text(encoding="utf-8"))
        episode["recording_status"] = "completed"
        (self.source / "episode.json").write_text(json.dumps(episode), encoding="utf-8")
        key = self.run_upload()
        manifest = json.loads(self.client.objects[("bucket", key + "/manifest.json")][0])
        self.assertEqual(manifest["recording_status"], "completed")
        self.assertFalse(manifest["recording_success"])

    def test_retry_skips_matching_objects_and_final_marker_protects(self):
        key = self.run_upload()
        count = len(self.client.uploads)
        self.assertEqual(self.run_upload(), key)
        self.assertEqual(len(self.client.uploads), count)
        (self.source / "raw" / "bag" / "recording.mcap").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "remote _SUCCESS"):
            self.run_upload()

    def test_mutation_during_upload_refuses_publish(self):
        class Mutating(FakeMinio):
            changed = False
            def fput_object(inner, bucket, key, filename, **kwargs):
                super().fput_object(bucket, key, filename, **kwargs)
                if not inner.changed:
                    inner.changed = True
                    Path(filename).write_bytes(b"mutated")
        client = Mutating()
        with self.assertRaisesRegex(ValueError, "source changed during upload"):
            recovery.upload_session(self.source, self.state, client, bucket="bucket", prefix="vln-recordings")
        self.assertFalse(any(k[1].endswith("/_SUCCESS") for k in client.objects))

    def test_final_inventory_ignores_exfat_dev_ino_remount(self):
        manifest = {"schema_version": recovery.SCHEMA, "contract": recovery.CONTRACT,
                    "episode_id": "sid-1", "robot_id": "robot-a", "recording_status": "failed",
                    "recording_success": False, "upload": {"remote_root": "vln/raw/robot-a/2026-09-27/sid-1"},
                    "files": [{"path": "raw/a", "bytes": 1, "sha256": "a" * 64,
                               "source_stat": {"dev": 1, "ino": 2, "mtime_ns": 3, "size": 1},
                               "source_guard": {"size": 1, "mtime_ns": 3, "sha256": "a" * 64}}]}
        remounted = copy.deepcopy(manifest)
        remounted["files"][0]["source_stat"].update(dev=99, ino=100)
        self.assertTrue(recovery._same_inventory(manifest, remounted))


if __name__ == "__main__":
    unittest.main()
