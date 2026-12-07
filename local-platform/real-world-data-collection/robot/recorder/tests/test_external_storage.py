"""External disk admission tests; no ROS process or real disk is touched."""
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import recorder_storage as storage


class ExternalStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.mount = Path(self.temp.name).resolve()
        self.output = self.mount / "vln-recordings"
        self.env = patch.dict(os.environ, {"VLN_RECORDING_MOUNT": str(self.mount),
                                         "VLN_RECORDING_FS_UUID": "5439-4DD5"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def info(self, options="rw", super_options="rw", device="8:1"):
        path = str(self.mount).replace("\\", "\\134").replace(" ", "\\040")
        return f"123 1 {device} / {path} {options} - exfat /dev/sda1 {super_options}\n"

    def probe(self, text=None, uuid_error=None):
        with patch.object(Path, "read_text", return_value=self.info() if text is None else text), \
                patch.object(storage, "_device_number", return_value="8:1"), \
                patch.object(storage, "_check_filesystem_uuid", side_effect=uuid_error):
            return storage.storage_mount_status(self.output)

    def test_disabled_preserves_existing_installations(self):
        with patch.dict(os.environ, {"VLN_RECORDING_MOUNT": "", "VLN_RECORDING_FS_UUID": ""}):
            self.assertEqual(storage.storage_mount_status(self.output)["configured"], False)
            storage.require_storage_mount(self.output)

    def test_missing_uuid_fails_closed(self):
        with patch.dict(os.environ, {"VLN_RECORDING_FS_UUID": ""}):
            self.assertFalse(storage.storage_mount_status(self.output)["ok"])

    def test_matching_device_and_uuid_admitted_without_creating_output(self):
        result = self.probe()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["filesystem"], "exfat")
        self.assertFalse(self.output.exists())

    def test_unmounted_existing_directory_is_rejected(self):
        self.assertFalse(self.probe(text="")["ok"])

    def test_wrong_uuid_is_rejected(self):
        self.assertFalse(self.probe(uuid_error=RuntimeError("UUID differs"))["ok"])

    def test_read_only_mount_is_rejected(self):
        self.assertFalse(self.probe(self.info(options="ro"))["ok"])
        self.assertFalse(self.probe(self.info(super_options="ro"))["ok"])

    def test_changed_device_is_rejected(self):
        self.assertFalse(self.probe(self.info(device="8:2"))["ok"])

    def test_overlaid_mount_is_rejected(self):
        self.assertFalse(self.probe(self.info() + self.info())["ok"])

    def test_output_outside_mount_is_rejected(self):
        self.output = self.mount.parent / "outside-storage-guard-test"
        self.assertFalse(self.probe()["ok"])

    def test_no_history_scan_or_latch_write_on_mount_failure(self):
        guard = storage.StorageGuard(self.output, "robot")
        unavailable = {"configured": True, "ok": False, "reason": "disk unplugged"}
        with patch.object(storage, "storage_mount_status", return_value=unavailable), \
                patch.object(guard, "history", side_effect=AssertionError("must not scan")), \
                patch.object(guard, "trip", side_effect=AssertionError("must not write")):
            status = guard.inspect(recording=True)
            self.assertTrue(status["blocked"])
            self.assertEqual(status["auto_stop_reason"], "storage_mount_unavailable")
            self.assertEqual(guard.inspect(recording=False)["auto_stop_reason"], "")
        self.assertFalse(self.output.exists())

    def test_require_raises_for_failed_mount(self):
        with patch.object(storage, "storage_mount_status", return_value={"ok": False, "reason": "gone"}):
            with self.assertRaisesRegex(RuntimeError, "gone"):
                storage.require_storage_mount(self.output)

    def test_uuid_fallback_checks_blk_id_without_shell(self):
        block = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=1)
        with patch.object(Path, "exists", return_value=False), patch.object(Path, "stat", return_value=block), \
                patch.object(storage, "_device_number", return_value="8:1"), \
                patch.object(storage.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="5439-4DD5\n")) as run:
            storage._check_filesystem_uuid("/dev/sda1", "5439-4DD5", "8:1")
            self.assertEqual(run.call_args.args[0], ["blkid", "-s", "UUID", "-o", "value", "/dev/sda1"])
            self.assertEqual(run.call_args.kwargs["timeout"], 2)
            run.return_value.stdout = "wrong-uuid\n"
            with self.assertRaisesRegex(RuntimeError, "UUID"):
                storage._check_filesystem_uuid("/dev/sda1", "5439-4DD5", "8:1")


if __name__ == "__main__":
    unittest.main()
