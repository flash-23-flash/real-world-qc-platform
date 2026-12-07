"""Transactional reviewer retirement, including hidden historical assignments."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import reassign_qc_members as migration


class ReassignMembersTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database = self.root / "workflow.sqlite3"
        self.snapshot_path = self.root / "workflow_before.json"
        self.backups = self.root / "backups"
        self.members = ["morris", "sean_zhuang", "flash", "kyle", "evan_li",
                        "leon_li", "jack", "sergio", "luke_chang"]
        visible_counts = [15, 14, 15, 15, 17, 16, 16, 15, 15]
        snapshot = {"members": [], "assignments": []}
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE members(id TEXT PRIMARY KEY,name TEXT NOT NULL,ordinal INTEGER NOT NULL);
                CREATE TABLE assignments(session_id TEXT PRIMARY KEY,member_id TEXT NOT NULL,
                    assigned_at TEXT NOT NULL,actor TEXT NOT NULL);
                CREATE TABLE jobs(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,
                    status TEXT NOT NULL,payload_json TEXT NOT NULL,output_json TEXT);
                CREATE TABLE current_jobs(session_id TEXT PRIMARY KEY,job_id TEXT,status TEXT NOT NULL,
                    reason TEXT NOT NULL,updated_at TEXT NOT NULL);
                INSERT INTO settings VALUES('dataset_root','original-root');
            """)
            for ordinal, (mid, visible_count) in enumerate(zip(self.members, visible_counts)):
                connection.execute("INSERT INTO members VALUES(?,?,?)", (mid, mid.title(), ordinal))
                snapshot["members"].append({"id": mid, "name": mid.title(), "ordinal": ordinal})
                for index in range(17):
                    sid = f"{mid}-run-{index:02d}"
                    connection.execute("INSERT INTO assignments VALUES(?,?,?,?)", (sid, mid, "original-time", "original-actor"))
                    if index < visible_count:
                        snapshot["assignments"].append({"id": sid, "session_id": sid, "member_id": mid,
                                                       "duration_s": 50 + (index + 1) * (ordinal + 1),
                                                       "qc_completed": mid == "sergio" and index == 0})
            connection.execute("INSERT INTO jobs VALUES(?,?,?,?,?)", (
                "completed-job", "sergio-run-00", "succeeded",
                '{"reviewed_by":"sergio","document_version":4}', '{"path":"original-output"}'))
            connection.execute("INSERT INTO current_jobs VALUES(?,?,?,?,?)", (
                "sergio-run-00", "completed-job", "succeeded", "", "original-job-time"))
        self.snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
        self.snapshot = snapshot
        self.qc_database = self.root / "qc.sqlite3"
        with closing(sqlite3.connect(self.qc_database)) as connection, connection:
            connection.execute("CREATE TABLE reports(session_id TEXT PRIMARY KEY,report_json TEXT)")
            connection.execute("INSERT INTO reports VALUES(?,?)", (
                "sergio-run-00", '{"reviewed_by":"sergio","overall_status":"pass"}'))

    def rows(self, table, database=None):
        with closing(sqlite3.connect(database or self.database)) as connection:
            return connection.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()

    def run_migration(self, **kwargs):
        return migration.migrate(self.database, self.snapshot_path, backup_dir=self.backups, **kwargs)

    def test_dry_run_balances_visible_and_hidden_without_any_writes(self):
        before = self.database.read_bytes()
        result = self.run_migration()
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual((result["moved_visible"], result["moved_hidden"]), (45, 6))
        self.assertEqual({row["visible"] for row in result["counts_after"].values()}, {23})
        self.assertEqual(sorted(row["total"] for row in result["counts_after"].values()), [25, 25, 25, 26, 26, 26])
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.backups.exists())

    def test_apply_preserves_history_jobs_and_unaffected_rows_and_is_idempotent(self):
        old_assignments = self.rows("assignments")
        old_members = self.rows("members")
        old_jobs, old_current = self.rows("jobs"), self.rows("current_jobs")
        old_qc = self.qc_database.read_bytes()
        result = self.run_migration(apply=True)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(len(self.rows("assignments")), 153)
        self.assertEqual(len(self.rows("members")), 6)
        retired = set(migration.DEFAULT_REMOVALS)
        new_assignments = dict((row[0], row) for row in self.rows("assignments"))
        for row in old_assignments:
            if row[1] not in retired:
                self.assertEqual(new_assignments[row[0]], row)
        self.assertFalse({row[1] for row in new_assignments.values()} & retired)
        self.assertEqual(self.rows("jobs"), old_jobs)
        self.assertEqual(self.rows("current_jobs"), old_current)
        self.assertEqual(self.qc_database.read_bytes(), old_qc)
        self.assertEqual(self.rows("assignments", Path(result["backup_path"])), old_assignments)
        self.assertEqual(self.rows("members", Path(result["backup_path"])), old_members)
        audit = json.loads(Path(result["audit_path"]).read_text(encoding="utf-8"))
        self.assertEqual(audit, result)
        self.assertEqual(len(audit["changes"]), 51)
        for change in audit["changes"]:
            self.assertEqual(change["before"]["actor"], "original-actor")
            self.assertEqual(change["before"]["assigned_at"], "original-time")
            self.assertEqual(change["after"]["actor"], "qc-roster-reassignment")
        before_repeat = self.database.read_bytes()
        backup_files = sorted(path.name for path in self.backups.iterdir())
        repeated = self.run_migration(apply=True)
        self.assertEqual(repeated["status"], "already_applied")
        self.assertEqual(repeated["migration_id"], result["migration_id"])
        self.assertEqual(self.database.read_bytes(), before_repeat)
        self.assertEqual(sorted(path.name for path in self.backups.iterdir()), backup_files)

    def test_stale_snapshot_owner_is_rejected_without_backup_or_writes(self):
        self.snapshot["assignments"][0]["member_id"] = "sergio"
        self.snapshot_path.write_text(json.dumps(self.snapshot), encoding="utf-8")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(ValueError, "owner changed"):
            self.run_migration(apply=True)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.backups.exists())

    def test_concurrent_assignment_change_during_backup_aborts_transaction(self):
        original_backup = migration.backup_database

        def conflicting_backup(database, destination):
            original_backup(database, destination)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("UPDATE assignments SET actor='other-change' WHERE session_id='kyle-run-00'")

        with patch.object(migration, "backup_database", conflicting_backup):
            with self.assertRaisesRegex(ValueError, "changed during backup"):
                self.run_migration(apply=True)
        self.assertEqual(len(self.rows("members")), 9)
        self.assertEqual(sum(row[1] in migration.DEFAULT_REMOVALS for row in self.rows("assignments")), 51)
        self.assertEqual(self.rows("settings"), [("dataset_root", "original-root")])

    def test_missing_audit_file_is_recreated_without_changing_assignments(self):
        result = self.run_migration(apply=True)
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        Path(result["audit_path"]).unlink()
        repeated = self.run_migration(apply=True)
        self.assertEqual(repeated["status"], "already_applied")
        self.assertEqual(json.loads(Path(result["audit_path"]).read_text(encoding="utf-8")), result)
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), before)


if __name__ == "__main__":
    unittest.main()
