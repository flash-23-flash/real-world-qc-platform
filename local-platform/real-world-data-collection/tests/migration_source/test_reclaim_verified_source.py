"""Local temporary-fixture checks only; never contact a robot or CPFS."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location("reclaim", Path(__file__).with_name("reclaim_verified_source.py"))
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)
REAL_OPEN_HOLDERS = M.open_holders


class OSProxy:
    name = "posix"

    def __getattr__(self, name):
        return getattr(os, name)

    def makedev(self, major, minor):
        return os.makedev(major, minor) if hasattr(os, "makedev") else (major << 8) | minor


class ReclaimTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="reclaim-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source, self.cpfs = self.root / "source", self.root / "cpfs"
        self.run = sorted(M.RUNS)[0]
        self.session = self.source / self.run
        self.session.mkdir(parents=True)
        self.third = self.source / "third_recording_must_survive"
        self.third.mkdir()
        (self.third / "raw.bin").write_bytes(b"third data")
        content = {
            "episode.json": json.dumps({"episode_id": self.run, "robot_id": "ex001_robot7",
                                       "recording_status": "completed"}).encode(),
            "LOCAL_READY": b"{}", "events.jsonl": b"{}\n", "return_status.json": b"{}",
            "derive.log": b"log\n", "raw/bag/metadata.yaml": b"closed: true\n",
            "raw/bag/data.mcap": b"copied immutable payload", "derived/.stage/video.mp4": b"partial video",
        }
        for name, data in content.items():
            path = self.session / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.patches = contextlib.ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(mock.patch.object(M, "SOURCE", self.source))
        self.patches.enter_context(mock.patch.object(M, "CPFS", self.cpfs))
        self.patches.enter_context(mock.patch.object(M, "os", OSProxy()))
        self.patches.enter_context(mock.patch.object(M, "worker_guard"))
        self.patches.enter_context(mock.patch.object(M, "active_guard", return_value={"phase": "done", "session_dir": str(self.third)}))
        self.patches.enter_context(mock.patch.object(M, "open_holders", return_value=[]))
        self.patches.enter_context(mock.patch.object(M, "disk_space", return_value={"available_bytes": 1, "filesystem_free_bytes": 2}))
        self.output = io.StringIO()
        self.patches.enter_context(contextlib.redirect_stdout(self.output))
        self.evidence = self.make_evidence()

    def make_evidence(self):
        rows = []
        for path in sorted(self.session.rglob("*")):
            if path.is_file():
                rows.append(dict(path=path.relative_to(self.session).as_posix(),
                                 sha256=hashlib.sha256(path.read_bytes()).hexdigest(), **M.signature(path)))
        inv = dict(run_id=self.run, source=str(self.session), files=rows, total_bytes=sum(r["size"] for r in rows))
        marker = dict(kind="migration_disk_verification", status="verified", run_id=self.run,
                      source_inventory_sha256=hashlib.sha256(M.canonical(inv)).hexdigest(),
                      scope="raw_copy_only", producer_ready=False, file_count=len(rows), total_bytes=inv["total_bytes"])
        return dict(destination=str(self.cpfs / self.run), verification=marker, source_inventory=inv)

    def fixture_apply(self, side_effect=None):
        # Only replace Linux-specific syscalls with operations on our own fixture.
        def unlink(session, name, expected):
            if side_effect:
                side_effect(session, name)
            (session / name).unlink()
        with mock.patch.object(M, "unlink_known", side_effect=unlink) as calls, mock.patch.object(
                M, "remove_empty_known_directory", side_effect=lambda session, name: (session / name).rmdir()):
            M.reclaim(self.evidence, self.run, 70374, apply=True)
            return calls

    def test_default_dry_run_has_no_mutation(self):
        M.reclaim(self.evidence, self.run, 70374)
        self.assertTrue((self.session / "LOCAL_READY").is_file())
        self.assertTrue((self.session / "raw/bag/data.mcap").is_file())

    def test_enriched_marker_is_accepted(self):
        marker = dict(self.evidence["verification"], destination=self.evidence["destination"],
                      source_inventory=self.evidence["source_inventory"])
        M.reclaim(marker, self.run, 70374)
        self.assertTrue((self.session / "LOCAL_READY").exists())

    def test_path_escape_in_verified_inventory_is_refused(self):
        evidence = json.loads(json.dumps(self.evidence))
        evidence["source_inventory"]["files"][0]["path"] = "../third_recording_must_survive/raw.bin"
        evidence["verification"]["source_inventory_sha256"] = hashlib.sha256(M.canonical(evidence["source_inventory"])).hexdigest()
        with self.assertRaisesRegex(M.ReclaimError, "unsafe inventory path"):
            M.reclaim(evidence, self.run, 70374, apply=True)
        self.assertEqual((self.third / "raw.bin").read_bytes(), b"third data")

    def test_apply_boundary_preserves_small_metadata_and_third(self):
        calls = self.fixture_apply()
        self.assertEqual(calls.call_args_list[0].args[1], "LOCAL_READY")
        self.assertEqual({p.name for p in self.session.iterdir()}, M.PRESERVE)
        self.assertEqual((self.third / "raw.bin").read_bytes(), b"third data")

    def test_original_evidence_cannot_retry_partial_cleanup(self):
        (self.session / "LOCAL_READY").unlink()
        with self.assertRaisesRegex(M.ReclaimError, "file set changed"):
            M.reclaim(self.evidence, self.run, 70374, apply=True)

    def test_fresh_file_blocks_before_any_delete(self):
        (self.session / "unknown-new-file").write_bytes(b"new")
        with mock.patch.object(M, "unlink_known") as unlink, self.assertRaisesRegex(M.ReclaimError, "file set changed"):
            M.reclaim(self.evidence, self.run, 70374, apply=True)
        unlink.assert_not_called()

    def test_changed_source_signature_blocks(self):
        (self.session / "raw/bag/data.mcap").write_bytes(b"changed")
        with self.assertRaisesRegex(M.ReclaimError, "signature changed"):
            M.reclaim(self.evidence, self.run, 70374, apply=True)

    def test_open_payload_blocks_but_preserved_log_is_not_planned(self):
        with mock.patch.object(M, "open_holders", return_value=[{"pid": 186276, "kind": "fd"}]) as holders:
            with self.assertRaisesRegex(M.ReclaimError, "still open"):
                M.reclaim(self.evidence, self.run, 70374, apply=True)
            self.assertNotIn("derive.log", holders.call_args.args[1])
        self.assertTrue((self.session / "LOCAL_READY").exists())

    def test_bad_destination_marker_digest_and_third_id_refused(self):
        for mutation in ("destination", "digest", "status", "third", "source_deleted"):
            evidence = json.loads(json.dumps(self.evidence))
            run = self.run
            if mutation == "destination": evidence["destination"] += "-wrong"
            if mutation == "digest": evidence["verification"]["source_inventory_sha256"] = "0" * 64
            if mutation == "status": evidence["verification"]["status"] = "running"
            if mutation == "third": run = self.third.name
            if mutation == "source_deleted": evidence["verification"]["source_deleted"] = True
            with self.subTest(mutation=mutation), self.assertRaises(M.ReclaimError):
                M.reclaim(evidence, run, 70374, apply=True)

    def test_mid_cleanup_new_file_aborts_and_audits_partial(self):
        def fresh_after_marker(session, name):
            if name == "LOCAL_READY": (session / "new-during-cleanup").write_bytes(b"keep me")
        with self.assertRaisesRegex(M.ReclaimError, "file set changed"):
            self.fixture_apply(fresh_after_marker)
        self.assertFalse((self.session / "LOCAL_READY").exists())
        self.assertTrue((self.session / "raw/bag/data.mcap").exists())
        self.assertIn('"partial_cleanup": true', self.output.getvalue())

    def test_fd_scan_finds_inode_alias_and_skips_own_process(self):
        proc = self.root / "proc"
        (proc / "424242" / "fd").mkdir(parents=True)
        (proc / "424242" / "maps").write_text("")
        (proc / str(os.getpid())).mkdir()
        payload = self.session / "raw/bag/data.mcap"
        os.link(payload, proc / "424242" / "fd" / "9")
        with mock.patch.object(M, "PROC", proc):
            holders = REAL_OPEN_HOLDERS(payload.stat().st_dev, {"payload": M.signature(payload)})
        self.assertEqual(holders, [{"pid": 424242, "kind": "fd", "fd": "9"}])

    def test_fd_scan_permission_denial_is_fail_closed(self):
        proc = self.root / "proc"
        (proc / "424243" / "fd").mkdir(parents=True)
        maps = proc / "424243" / "maps"
        maps.write_text("")
        original = Path.read_text
        def deny(path, *args, **kwargs):
            if path == maps: raise PermissionError("fixture denied")
            return original(path, *args, **kwargs)
        with mock.patch.object(M, "PROC", proc), mock.patch.object(Path, "read_text", deny):
            with self.assertRaisesRegex(M.ReclaimError, "cannot inspect process"):
                REAL_OPEN_HOLDERS(7, {"payload": {"inode": 123}})

    def test_mmap_only_holder_is_detected(self):
        proc = self.root / "proc"
        (proc / "424244" / "fd").mkdir(parents=True)
        (proc / "424244" / "maps").write_text("1000-2000 r--p 00000000 00:07 333 /aliased/source\n")
        with mock.patch.object(M, "PROC", proc):
            holders = REAL_OPEN_HOLDERS(M.os.makedev(0, 7), {"payload": {"inode": 333}})
        self.assertEqual(holders, [{"pid": 424244, "kind": "mmap"}])


if __name__ == "__main__":
    unittest.main()
