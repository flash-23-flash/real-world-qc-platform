#!/usr/bin/env python3
"""Offline integrity and no-overwrite checks for the one-session CPFS sync."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sync_cpfs_session import publish_no_replace, session_lock, sync_session


PREFIX = "vln-recordings"
RUN_ID = "run_20260921T060604Z_8e061117"
ROBOT_ID = "ex001_robot7"
SESSION_KEY = f"{PREFIX}/raw/{ROBOT_ID}/2026-09-21/{RUN_ID}"


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


class FakeResponse(io.BytesIO):
    def stream(self, amount):
        while True:
            data = self.read(amount)
            if not data:
                break
            yield data

    def release_conn(self):
        pass


class FakeClient:
    """Only GET exists; any bucket, list, write or delete operation fails."""

    def __init__(self, objects):
        self.objects = objects
        self.gets = []
        self.second_marker = None

    def get_object(self, bucket, key):
        self.gets.append((bucket, key))
        data = self.objects[key]
        marker_key = SESSION_KEY + "/_SUCCESS"
        if key == marker_key and self.second_marker is not None:
            if sum(previous == key for _, previous in self.gets) > 1:
                data = self.second_marker
        return FakeResponse(data)


class SessionLockTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "requires the Linux flock implementation")
    def test_process_death_releases_lock_without_unlinking_its_inode(self):
        import select

        with tempfile.TemporaryDirectory(prefix="vln-sync-lock-test-") as temporary:
            lock = Path(temporary) / "session.lock"
            code = (
                "from pathlib import Path\n"
                "import sys\n"
                "from sync_cpfs_session import session_lock\n"
                "with session_lock(Path(sys.argv[1]), 'child-session'):\n"
                "    print('locked', flush=True)\n"
                "    sys.stdin.read()\n"
            )
            child = subprocess.Popen(
                [sys.executable, "-c", code, str(lock)], cwd=Path(__file__).resolve().parent,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                readable, _, _ = select.select([child.stdout], [], [], 10)
                self.assertTrue(readable, "child did not acquire the session lock")
                self.assertEqual(child.stdout.readline(), b"locked\n")
                inode = lock.stat().st_ino
                with self.assertRaises(BlockingIOError):
                    with session_lock(lock, "concurrent-parent"):
                        self.fail("two processes must not hold the session lock")
                # SIGKILL bypasses the Python context manager/finally entirely.
                child.kill()
                child.wait(timeout=10)
                self.assertTrue(lock.exists(), "Linux locks retain the inode for waiting processes")
                self.assertEqual(lock.stat().st_ino, inode)
                with session_lock(lock, "retry-parent"):
                    self.assertEqual(lock.stat().st_ino, inode)
                    self.assertIn("session=retry-parent", lock.read_text(encoding="utf-8"))
                self.assertTrue(lock.exists())
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=10)


class SyncSessionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="vln-sync-test-")
        self.addCleanup(self.temporary.cleanup)
        self.dest = Path(self.temporary.name) / "vln-recordings"
        self.final = self.dest / "raw" / ROBOT_ID / "2026-09-21" / RUN_ID
        self.episode = {
            "episode_id": RUN_ID,
            "robot_id": ROBOT_ID,
            "started_at": "2026-09-21T06:06:04Z",
            "instruction": "本地完整性测试",
        }
        self.payloads = {
            "episode.json": encode(self.episode),
            "derived/head_rgb.mp4": b"fake-video-payload-for-integrity-checks\x00\xff",
        }
        self.manifest = {
            "schema_version": "vln-realworld-screen-0.1",
            "episode_id": RUN_ID,
            "robot_id": ROBOT_ID,
            "created_at": "2026-09-21T06:06:04Z",
            "files": [],
            "upload": {"status": "uploaded", "remote_root": SESSION_KEY},
        }
        self.rebuild_rows()

    def rebuild_rows(self):
        self.manifest["files"] = [
            {"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in self.payloads.items()
        ]

    def client(self):
        manifest_bytes = encode(self.manifest)
        marker_bytes = encode({
            "schema_version": self.manifest["schema_version"],
            "episode_id": self.manifest["episode_id"],
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "files": len(self.manifest["files"]),
        })
        objects = {SESSION_KEY + "/" + name: data for name, data in self.payloads.items()}
        objects[SESSION_KEY + "/manifest.json"] = manifest_bytes
        objects[SESSION_KEY + "/_SUCCESS"] = marker_bytes
        return FakeClient(objects)

    def sync(self, client):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return sync_session(client, "offline-test", SESSION_KEY, PREFIX, self.dest)

    def assert_unpublished(self):
        self.assertFalse(self.final.exists())
        self.assertEqual(list(self.dest.rglob("_SUCCESS")), [])
        self.assertEqual(list(self.dest.rglob("CPFS_READY")), [])

    def test_success_preserves_raw_metadata_and_supports_replay(self):
        client = self.client()
        final = self.sync(client)
        self.assertEqual(final, self.final)
        for name, expected in self.payloads.items():
            self.assertEqual((final / name).read_bytes(), expected)
        for name in ("manifest.json", "_SUCCESS"):
            self.assertEqual((final / name).read_bytes(), client.objects[SESSION_KEY + "/" + name])
        ready = json.loads((final / "CPFS_READY").read_bytes())
        self.assertIs(ready["verified"], True)
        self.assertEqual(ready["files"], 2)
        self.assertEqual(ready["bytes"], sum(len(data) for data in self.payloads.values()))
        from replay_server import Catalog
        catalog = Catalog(self.dest)
        self.assertEqual(catalog.sessions(), {RUN_ID: final})
        self.assertEqual(catalog.detail(RUN_ID, final)["events"], [])

    def test_repeat_is_verified_without_redownloading_or_rewriting(self):
        client = self.client()
        self.sync(client)
        before = {p.relative_to(self.final): (p.read_bytes(), p.stat().st_mtime_ns)
                  for p in self.final.rglob("*") if p.is_file()}
        client.gets.clear()
        self.assertEqual(self.sync(client), self.final)
        after = {p.relative_to(self.final): (p.read_bytes(), p.stat().st_mtime_ns)
                 for p in self.final.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertTrue(all(key.endswith(("/_SUCCESS", "/manifest.json")) for _, key in client.gets))

    def test_existing_directory_is_never_overwritten(self):
        self.final.mkdir(parents=True)
        sentinel = self.final / "keep.txt"
        sentinel.write_bytes(b"existing user data")
        with self.assertRaises(FileExistsError):
            self.sync(self.client())
        self.assertEqual(sentinel.read_bytes(), b"existing user data")
        self.assertEqual(list(self.final.iterdir()), [sentinel])

    def test_existing_empty_directory_is_never_overwritten(self):
        self.final.mkdir(parents=True)
        with self.assertRaises(FileExistsError):
            self.sync(self.client())
        self.assertEqual(list(self.final.iterdir()), [])

    def test_unknown_incomplete_claims_are_preserved_without_payload_download(self):
        client = self.client()
        expected_hash = hashlib.sha256(client.objects[SESSION_KEY + "/manifest.json"]).hexdigest()
        claims = (
            ("missing", None, FileExistsError),
            ("foreign-owner", encode({"source": "another-tool", "manifest_sha256": expected_hash}), FileExistsError),
            ("different-manifest", encode({"source": "sync_cpfs_session", "manifest_sha256": "0" * 64}), FileExistsError),
            ("missing-manifest", encode({"source": "sync_cpfs_session"}), FileExistsError),
            ("invalid-json", b"interrupted or foreign claim", ValueError),
        )
        for label, claim_bytes, error_type in claims:
            with self.subTest(claim=label):
                dest = Path(self.temporary.name) / label / "vln-recordings"
                final = dest / "raw" / ROBOT_ID / "2026-09-21" / RUN_ID
                final.mkdir(parents=True)
                (final / "keep.bin").write_bytes(b"preexisting incomplete user payload\x00\xff")
                if claim_bytes is not None:
                    (final / ".SYNC_IN_PROGRESS").write_bytes(claim_bytes)
                before = {path.relative_to(final): (path.read_bytes(), path.stat().st_mtime_ns)
                          for path in final.rglob("*") if path.is_file()}
                client.gets.clear()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(error_type):
                        sync_session(client, "offline-test", SESSION_KEY, PREFIX, dest)
                after = {path.relative_to(final): (path.read_bytes(), path.stat().st_mtime_ns)
                         for path in final.rglob("*") if path.is_file()}
                self.assertEqual(before, after)
                self.assertFalse((final / "_SUCCESS").exists())
                self.assertFalse((final / "CPFS_READY").exists())
                work = dest.parent / ("." + dest.name + "-syncing")
                self.assertEqual(list(work.glob("*-interrupted-publication-*")), [])
                self.assertTrue(all(key.endswith(("/_SUCCESS", "/manifest.json")) for _, key in client.gets))

    def test_existing_ready_file_corruption_is_not_repaired_or_overwritten(self):
        client = self.client()
        self.sync(client)
        video = self.final / "derived" / "head_rgb.mp4"
        video.write_bytes(b"preexisting changed content")
        with self.assertRaises(ValueError):
            self.sync(client)
        self.assertEqual(video.read_bytes(), b"preexisting changed content")

    def test_manifest_hash_mismatch(self):
        client = self.client()
        client.objects[SESSION_KEY + "/manifest.json"] += b" "
        with self.assertRaises(ValueError):
            self.sync(client)
        self.assert_unpublished()

    def test_payload_hash_mismatch(self):
        self.manifest["files"][1]["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            self.sync(self.client())
        self.assert_unpublished()

    def test_payload_size_mismatch(self):
        self.manifest["files"][1]["bytes"] += 1
        with self.assertRaises(ValueError):
            self.sync(self.client())
        self.assert_unpublished()

    def test_unsafe_or_reserved_paths(self):
        for bad in ("../outside", "/absolute", "x/../../outside", "C:/outside", "a\\b",
                    "a//b", "a/./b", "a/../b", "manifest.json", "_SUCCESS", "CPFS_READY",
                    ".SYNC_IN_PROGRESS", ".SYNC_IN_PROGRESS/claim.json"):
            with self.subTest(path=bad):
                self.manifest["files"][1]["path"] = bad
                with self.assertRaises(ValueError):
                    self.sync(self.client())
                self.assert_unpublished()

    def test_duplicate_or_file_directory_conflicts(self):
        for path in ("episode.json", "episode.json/nested"):
            with self.subTest(path=path):
                self.manifest["files"][1]["path"] = path
                with self.assertRaises(ValueError):
                    self.sync(self.client())
                self.assert_unpublished()

    def test_source_marker_change_does_not_publish(self):
        client = self.client()
        client.second_marker = client.objects[SESSION_KEY + "/_SUCCESS"] + b" "
        with self.assertRaises(ValueError):
            self.sync(client)
        self.assert_unpublished()

    def test_missing_episode_does_not_publish(self):
        self.manifest["files"] = [self.manifest["files"][1]]
        with self.assertRaises(ValueError):
            self.sync(self.client())
        self.assert_unpublished()

    def test_screen_manifest_missing_video_does_not_publish(self):
        self.manifest["files"] = [self.manifest["files"][0]]
        with self.assertRaises(ValueError):
            self.sync(self.client())
        self.assert_unpublished()

    def test_episode_identity_mismatch_does_not_publish(self):
        self.episode["episode_id"] = "different-run"
        self.payloads["episode.json"] = encode(self.episode)
        self.rebuild_rows()
        with self.assertRaises(ValueError):
            self.sync(self.client())
        self.assert_unpublished()

    def test_manifest_robot_mismatch_does_not_publish(self):
        self.manifest["robot_id"] = "different-robot"
        with self.assertRaises(ValueError):
            self.sync(self.client())
        self.assert_unpublished()

    def test_manifest_remote_root_mismatch_does_not_publish(self):
        self.manifest["upload"]["remote_root"] = SESSION_KEY + "-different"
        with self.assertRaises(ValueError):
            self.sync(self.client())
        self.assert_unpublished()

    def test_fuse_fallback_publishes_success_marker_last(self):
        moved = []
        original = Path.rename

        def track(source, target):
            moved.append(source.name)
            return original(source, target)

        with patch("sync_cpfs_session._rename_no_replace", side_effect=OSError(errno.EINVAL, "FUSE")), patch.object(Path, "rename", track):
            self.sync(self.client())
        self.assertEqual(moved[-2:], ["CPFS_READY", "_SUCCESS"])
        self.assertTrue((self.final / "CPFS_READY").is_file())
        from replay_server import Catalog
        self.assertEqual(Catalog(self.dest).sessions(), {RUN_ID: self.final})

    def test_fuse_fallback_refuses_destination_created_concurrently(self):
        source = Path(self.temporary.name) / "staging"
        source.mkdir()
        (source / "keep.txt").write_bytes(b"do not replace")
        self.final.mkdir(parents=True)
        with patch("sync_cpfs_session._rename_no_replace", side_effect=OSError(errno.EINVAL, "FUSE")):
            with self.assertRaises(FileExistsError):
                publish_no_replace(source, self.final)
        self.assertTrue((source / "keep.txt").exists())
        self.assertEqual(list(self.final.iterdir()), [])

    def test_fuse_fallback_interrupted_publish_is_not_replayable(self):
        original = Path.rename

        def fail_video(source, target):
            if source.name == "derived":
                raise OSError(errno.EIO, "simulated publish failure")
            return original(source, target)

        with patch("sync_cpfs_session._rename_no_replace", side_effect=OSError(errno.EINVAL, "FUSE")), patch.object(Path, "rename", fail_video):
            with self.assertRaises(OSError):
                self.sync(self.client())
        self.assertFalse((self.final / "_SUCCESS").exists())
        self.assertFalse((self.final / "CPFS_READY").exists())
        from replay_server import Catalog
        self.assertEqual(Catalog(self.dest).sessions(), {})

    def test_fuse_interrupted_publication_is_retained_and_second_attempt_completes(self):
        original = Path.rename
        client = self.client()

        def fail_visibility_marker(source, target):
            if source.name == "_SUCCESS":
                raise OSError(errno.EIO, "interrupted before replay visibility marker")
            return original(source, target)

        with patch("sync_cpfs_session._rename_no_replace", side_effect=OSError(errno.EINVAL, "FUSE")), \
                patch.object(Path, "rename", fail_visibility_marker):
            with self.assertRaisesRegex(OSError, "interrupted before"):
                self.sync(client)
        self.assertTrue((self.final / "CPFS_READY").is_file())
        self.assertFalse((self.final / "_SUCCESS").exists())
        claim = json.loads((self.final / ".SYNC_IN_PROGRESS").read_bytes())
        self.assertEqual(claim["source"], "sync_cpfs_session")
        self.assertEqual(claim["manifest_sha256"], hashlib.sha256(client.objects[SESSION_KEY + "/manifest.json"]).hexdigest())
        interrupted = {path.relative_to(self.final): (path.read_bytes(), path.stat().st_mtime_ns)
                       for path in self.final.rglob("*") if path.is_file()}
        work = self.dest.parent / ("." + self.dest.name + "-syncing")
        old_staging = [path for path in work.iterdir() if path.is_dir()]
        self.assertEqual(len(old_staging), 1)
        self.assertEqual((old_staging[0] / "_SUCCESS").read_bytes(), client.objects[SESSION_KEY + "/_SUCCESS"])
        from replay_server import Catalog
        self.assertEqual(Catalog(self.dest).sessions(), {})

        client.gets.clear()
        with patch("sync_cpfs_session._rename_no_replace", side_effect=OSError(errno.EINVAL, "FUSE")):
            self.assertEqual(self.sync(client), self.final)
        retained = list(work.glob(RUN_ID + "-interrupted-publication-*"))
        self.assertEqual(len(retained), 1)
        preserved = {path.relative_to(retained[0]): (path.read_bytes(), path.stat().st_mtime_ns)
                     for path in retained[0].rglob("*") if path.is_file()}
        self.assertEqual(interrupted, preserved, "interrupted owned payloads must be moved intact, never deleted")
        self.assertTrue(old_staging[0].is_dir(), "the incomplete staging payload remains available for diagnosis")
        self.assertEqual((old_staging[0] / "_SUCCESS").read_bytes(), client.objects[SESSION_KEY + "/_SUCCESS"])
        for name, payload in self.payloads.items():
            self.assertEqual((self.final / name).read_bytes(), payload)
        self.assertEqual((self.final / "_SUCCESS").read_bytes(), client.objects[SESSION_KEY + "/_SUCCESS"])
        self.assertFalse((self.final / ".SYNC_IN_PROGRESS").exists())
        self.assertEqual(Catalog(self.dest).sessions(), {RUN_ID: self.final})

        before = {path.relative_to(self.final): (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in self.final.rglob("*") if path.is_file()}
        client.gets.clear()
        self.assertEqual(self.sync(client), self.final)
        after = {path.relative_to(self.final): (path.read_bytes(), path.stat().st_mtime_ns)
                 for path in self.final.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assertTrue(all(key.endswith(("/_SUCCESS", "/manifest.json")) for _, key in client.gets))


if __name__ == "__main__":
    unittest.main(verbosity=2)
