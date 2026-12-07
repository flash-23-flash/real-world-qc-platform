"""Multi-root regressions: stable legacy references, strict mounts, shared QC."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from recording_sources import RecordingSources
from timeline_index import build_index, cache_path, session_paths
from timeline_server import Catalog
from qc_store import QCStore
from qc_workflow import QCWorkflow
from qc_conversion_worker import run_job, reconcile_documents
from qc_scan import scan_session
from qc_team_server import TeamCatalog, ScanQueue
from test_timeline_index import make_fixture
import test_qc_workflow as workflow_helpers


class RecordingSourcesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.legacy = self.base / "legacy"
        self.old = make_fixture(self.legacy)
        self.cache = self.base / "legacy-cache"
        self.new_cache = self.base / "mounted-cache"
        self.mount = self.base / "share/raw/613"
        self.new = self.mount / "2026-10-13/robot613_run"
        shutil.copytree(self.old, self.new)
        metadata = json.loads((self.new / "episode.json").read_text())
        metadata.update(robot_id="613", started_at="2026-10-13T01:00:00Z")
        (self.new / "episode.json").write_text(json.dumps(metadata), encoding="utf-8")
        self.config = self.base / "sources.json"
        self.data = {"schema": "vln-recording-sources/1", "legacy_root": str(self.legacy),
                     "mounts": [{"robot": "613", "path": str(self.mount), "cache_root": str(self.new_cache)}]}
        self.write_config()
        self.environment = patch.dict(os.environ, {"VLN_RECORDING_SOURCES_CONFIG": str(self.config)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.static = Path(__file__).parent / "replay_static"
        self.sources = RecordingSources(self.legacy)

    def write_config(self):
        self.config.write_text(json.dumps(self.data), encoding="utf-8")

    def workflow(self):
        return QCWorkflow(QCStore(self.base / "qc", self.legacy, self.cache), self.base / "episodes")

    def approve(self, workflow, sid):
        ref = workflow._reference(sid)
        source = workflow._source(sid, ref)
        workflow.qc.save_report(sid, {"mode": "full", "overall_status": "pass", "duration_s": 10,
                    "source_fingerprint": source["fingerprint"], "reviewed_by": "reviewer", "reviewed_at": "2026-10-13",
                    "checks": [{"name": "boundary", "status": "pass"}], "manual_checks": [{"name": "visual", "status": "pass"}]})
        segment = {"id": "nav1", "task_type": "PointNav", "instruction": "go to the doorway",
                   "markers": {"Nav_Start": 1, "Nav_Stop": 3}, "quality": "normal", "status": "approved",
                   "review": {"collision": False, "pause": False, "path_optimal": True}}
        workflow.qc.save_document(sid, {"expected_version": 0, "operator": "reviewer", "status": "approved",
                                       "segments": [segment]}, ref)
        return ref

    def test_optional_config_preserves_legacy_exactly(self):
        with patch.dict(os.environ, {"VLN_RECORDING_SOURCES_CONFIG": ""}):
            before = session_paths(self.legacy)
            workflow = self.workflow()
            ref = self.approve(workflow, "test_run")
            source = workflow._source("test_run", ref)
            queued = workflow.reconcile("test_run", ref)
        after = self.workflow()
        self.assertEqual(session_paths(self.legacy)["test_run"], before["test_run"])
        self.assertEqual(after._reference("test_run"), ref)
        self.assertEqual(after._source("test_run", ref), source)
        self.assertEqual(after.reconcile("test_run", ref)["job_id"], queued["job_id"])
        self.assertEqual(after.qc.document("test_run", ref)["version"], 1)
        with closing(after.qc._connect()) as con:
            self.assertEqual(con.execute("SELECT value FROM meta WHERE key='dataset_root'").fetchone()[0], str(self.legacy))

    def test_only_explicit_robot_trees_visible_and_roundtrip(self):
        hidden = self.base / "share/raw/999/2026-10-13/not_allowed"
        shutil.copytree(self.new, hidden)
        found = self.sources.sessions()
        self.assertEqual(set(found), {"test_run", "robot613_run"})
        for sid, path in found.items():
            self.assertEqual(self.sources.resolve(self.sources.reference(path), sid), path)
        self.assertEqual(self.sources.reference(self.new), "raw/613/2026-10-13/robot613_run")
        with self.assertRaises(ValueError):
            self.sources.resolve("raw/999/2026-10-13/not_allowed", "not_allowed")

    def test_two_robot_mounts_share_cache_without_exposing_other_robots(self):
        second = self.base / "share/raw/431/2026-10-13/robot431_run"
        shutil.copytree(self.new, second)
        self.data["mounts"].append({"robot": "431", "path": str(second.parent.parent),
                                    "cache_root": str(self.new_cache)})
        self.write_config()
        sources = RecordingSources(self.legacy)
        self.assertEqual(set(sources.sessions()), {"test_run", "robot613_run", "robot431_run"})
        self.assertEqual(sources.resolve("raw/431/2026-10-13/robot431_run", "robot431_run"), second)
        self.assertEqual(sources.cache_for(second, self.cache), self.new_cache)
        self.assertNotEqual(cache_path(self.new_cache, second), cache_path(self.new_cache, self.new))

    def test_index_cli_honors_mounted_cache(self):
        from timeline_index import main
        with patch("sys.argv", ["timeline_index.py", "--root", str(self.legacy), "--cache", str(self.cache),
                                "--session", "robot613_run"]), patch("timeline_index.build_index") as build:
            main()
            self.assertEqual(build.call_args.args[:2], (self.new, self.new_cache))

    def test_path_traversal_absolute_wrong_id_and_noncanonical_rejected(self):
        for ref in ("../share/raw/613/2026-10-13/robot613_run", str(self.new),
                    "raw/613/../../share/robot613_run", "raw/613//2026-10-13/robot613_run",
                    "raw\\613\\2026-10-13\\robot613_run", "raw/613/./2026-10-13/robot613_run"):
            with self.subTest(reference=ref), self.assertRaises(ValueError):
                self.sources.resolve(ref, "robot613_run")
        with self.assertRaises(ValueError):
            self.sources.resolve("raw/613/2026-10-13/robot613_run", "test_run")

    def test_duplicate_id_anywhere_rejected(self):
        shutil.copytree(self.old, self.mount / "2026-10-14/test_run")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.sources.sessions()

    def test_same_robot_legacy_and_mount_can_coexist_but_duplicate_ref_rejected(self):
        old_robot = self.legacy / "raw/613/2026-10-12/old613"
        shutil.copytree(self.old, old_robot)
        self.assertEqual(self.sources.resolve("raw/613/2026-10-12/old613", "old613"), old_robot)
        shutil.copytree(self.new, self.legacy / "raw/613/2026-10-13/robot613_run")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.sources.resolve("raw/613/2026-10-13/robot613_run", "robot613_run")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.sources.sessions()

    def test_cache_selection_and_catalog_replay_both_roots(self):
        build_index(self.old, self.cache, lambda _: None)
        build_index(self.new, self.new_cache, lambda _: None)
        catalog = Catalog(self.legacy, self.cache, self.static)
        self.assertEqual(catalog.cache_for("test_run"), self.cache)
        self.assertEqual(catalog.cache_for("robot613_run"), self.new_cache)
        self.assertFalse(cache_path(self.cache, self.new).exists())
        rows = catalog.list_sessions()["sessions"]
        self.assertEqual({r["id"] for r in rows if r["status"] == "ready"}, {"test_run", "robot613_run"})
        self.assertEqual(catalog.annotation_reference("robot613_run")["source_ref"], "raw/613/2026-10-13/robot613_run")
        self.assertEqual(catalog.engine("robot613_run").info()["message_count"], catalog.engine("test_run").info()["message_count"])

    def test_scan_and_workflow_fingerprint_match_for_external_source(self):
        build_index(self.new, self.new_cache, lambda _: None)
        report = scan_session(self.new, self.new_cache, "full")
        workflow = self.workflow()
        ref = workflow._reference("robot613_run")
        source = workflow._source("robot613_run", ref)
        self.assertEqual(report["source_fingerprint"], source["fingerprint"])
        payload = {"session_id": "robot613_run", "reference": ref, "source": source}
        verified = workflow.verify_source(payload)
        self.assertEqual(verified[0]["sha256"], hashlib.sha256((self.new / verified[0]["path"]).read_bytes()).hexdigest())

    def test_full_conversion_worker_uses_external_source_without_changing_it(self):
        workflow = self.workflow()
        self.approve(workflow, "robot613_run")
        statuses = reconcile_documents(workflow)
        self.assertEqual(statuses[0]["status"], "queued")
        job = workflow.claim("test-worker")
        before = {p.relative_to(self.new).as_posix(): p.read_bytes() for p in self.new.rglob("*") if p.is_file()}
        seen = []

        def runner(command, **kwargs):
            seen.append(Path(command[command.index("--session") + 1]))
            return workflow_helpers.WorkflowTest.fake_runner(self, command, **kwargs)

        self.assertTrue(run_job(workflow, job, runner=runner))
        self.assertEqual(seen, [self.new])
        after = {p.relative_to(self.new).as_posix(): p.read_bytes() for p in self.new.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertTrue((self.base / "episodes/ready.json").is_file())

    def test_team_scan_routes_cache_to_mount(self):
        catalog = TeamCatalog(self.legacy, self.cache, self.static, self.base / "annotations", self.base / "qc",
                              output_root=self.base / "episodes", converter=Path(__file__).with_name("mcap_to_episode.py"))
        queue = ScanQueue(catalog)
        self.addCleanup(queue.executor.shutdown, wait=True)
        with patch("qc_team_server.scan_session", return_value={"mode": "full", "overall_status": "needs_review"}) as scan:
            queue.run({"id": "test", "session_id": "robot613_run", "mode": "full", "status": "queued"})
            self.assertEqual(scan.call_args.args[:2], (self.new, self.new_cache))
        self.assertEqual(queue.get("robot613_run")["status"], "succeeded")

    def test_source_and_cache_cannot_overlap_qc_annotation_or_output(self):
        for writable in (self.mount / "qc", self.new_cache / "qc", self.base / "share"):
            with self.subTest(path=writable), self.assertRaises(ValueError):
                QCStore(writable, self.legacy, self.cache)
        for writable in (self.mount / "annotations", self.new_cache / "annotations"):
            with self.subTest(path=writable), self.assertRaises(ValueError):
                Catalog(self.legacy, self.cache, self.static, writable)
        qc = QCStore(self.base / "qc", self.legacy, self.cache)
        with self.assertRaises(ValueError):
            QCWorkflow(qc, self.mount / "episodes")

    def test_bad_config_fails_closed(self):
        for changes in ({"legacy_root": str(self.base / "different")}, {"schema": "unknown"},
                        {"mounts": [{"robot": "..", "path": str(self.mount), "cache_root": str(self.new_cache)}]},
                        {"mounts": [{"robot": "613", "path": str(self.base / "share"), "cache_root": str(self.new_cache)}]},
                        {"mounts": [{"robot": "613", "path": str(self.mount), "cache_root": str(self.mount / "cache")}]},
                        {"mounts": self.data["mounts"] * 2}):
            with self.subTest(changes=changes):
                self.config.write_text(json.dumps({**self.data, **changes}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    RecordingSources(self.legacy)

    def test_symlink_escape_is_rejected(self):
        escape = self.mount / "2026-10-14/escape"
        escape.parent.mkdir()
        try:
            escape.symlink_to(self.old, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaises(ValueError):
            self.sources.sessions()
        with self.assertRaises(ValueError):
            self.sources.resolve("raw/613/2026-10-14/escape", "escape")

    def test_episode_symlink_escape_is_rejected(self):
        escape = self.mount / "2026-10-14/meta_escape"
        escape.mkdir(parents=True)
        try:
            (escape / "episode.json").symlink_to(self.old / "episode.json")
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaises(ValueError):
            self.sources.sessions()
        with self.assertRaises(ValueError):
            self.sources.resolve("raw/613/2026-10-14/meta_escape", "meta_escape")


if __name__ == "__main__":
    unittest.main()
