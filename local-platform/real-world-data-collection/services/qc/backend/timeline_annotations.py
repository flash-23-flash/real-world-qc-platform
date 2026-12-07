"""Human instructions in a separate, transactional store. Never edits raw data.

One SQLite database belongs to one replay dataset. All revisions are retained;
concurrent updates must name the version they read. No submitted value is used
as a filesystem path. JSONL exports are annotation contracts, not loader inputs.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3


SCHEMA_VERSION = "vln-human-instruction/1"
MAX_BODY_BYTES = 64 * 1024
TASK_TYPES = {"PointNav", "ObjectNav", "VLN", "Other"}
FIELDS = {"expected_version", "instruction_text", "author", "task_type", "language", "status"}


class AnnotationConflict(Exception):
    def __init__(self, current):
        super().__init__("Annotation changed elsewhere; reload before saving")
        self.current = current


def validate_body(body):
    if not isinstance(body, dict) or set(body) != FIELDS:
        raise ValueError("Expected fields: " + ", ".join(sorted(FIELDS)))
    version = body["expected_version"]
    if type(version) is not int or not 0 <= version <= 2**31 - 1:
        raise ValueError("expected_version must be a nonnegative integer")
    out = {"expected_version": version}
    limits = {"instruction_text": 16000, "author": 128, "task_type": 32, "language": 32, "status": 16}
    for key, limit in limits.items():
        value = body[key]
        if not isinstance(value, str) or len(value) > limit or "\x00" in value:
            raise ValueError(f"Invalid {key}; maximum {limit} characters")
        # Reject isolated surrogates and other non-UTF-8 text before storage.
        value.encode("utf-8", errors="strict")
        out[key] = value.strip()
    if out["task_type"] not in TASK_TYPES:
        raise ValueError("Unsupported task_type")
    if not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", out["language"]):
        raise ValueError("language must be a language tag, e.g. zh-CN or en")
    if out["status"] not in {"draft", "approved"}:
        raise ValueError("status must be draft or approved")
    if not out["instruction_text"]:
        raise ValueError("instruction_text is required")
    if re.fullmatch(r"[?\ufffd\s]+", out["instruction_text"]):
        raise ValueError("Instruction contains only replacement/question marks")
    return out


class AnnotationStore:
    def __init__(self, root: Path, dataset_root: Path, cache_root: Path):
        self.root, self.dataset_root = root.resolve(), dataset_root.resolve()
        for protected in (self.dataset_root, cache_root.resolve()):
            if self.root == protected or self.root.is_relative_to(protected) or protected.is_relative_to(self.root):
                raise ValueError("annotations-root must be separate from recording root and cache")
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "annotations.sqlite3"
        if self.path.is_symlink() or self.path.resolve().parent != self.root:
            raise ValueError("Annotation database cannot be a symlink")
        with closing(self._connect()) as con, con:
            # DELETE journaling uses normal file locks (also supported on CPFS);
            # don't assume WAL's shared-memory locking is safe on network FS.
            con.execute("PRAGMA journal_mode=DELETE")
            con.execute("CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            dataset = str(self.dataset_root)
            previous = con.execute("SELECT value FROM store_meta WHERE key='dataset_root'").fetchone()
            if previous and previous[0] != dataset:
                raise ValueError("Annotation store already belongs to another dataset root")
            con.execute("INSERT OR IGNORE INTO store_meta VALUES ('dataset_root', ?)", (dataset,))
            con.execute("""CREATE TABLE IF NOT EXISTS revisions (
                session_id TEXT NOT NULL, version INTEGER NOT NULL,
                updated_at TEXT NOT NULL, body_json TEXT NOT NULL,
                PRIMARY KEY (session_id, version))""")

    def _connect(self):
        con = sqlite3.connect(str(self.path), timeout=10)
        con.execute("PRAGMA busy_timeout=10000")
        con.execute("PRAGMA synchronous=FULL")
        return con

    @staticmethod
    def _latest(con, sid):
        row = con.execute("SELECT body_json FROM revisions WHERE session_id=? ORDER BY version DESC LIMIT 1", (sid,)).fetchone()
        return json.loads(row[0]) if row else None

    def latest(self, sid):
        with closing(self._connect()) as con:
            return self._latest(con, sid)

    def history(self, sid):
        with closing(self._connect()) as con:
            return [json.loads(row[0]) for row in con.execute(
                "SELECT body_json FROM revisions WHERE session_id=? ORDER BY version DESC LIMIT 100", (sid,))]

    def save(self, sid, body, reference):
        data = validate_body(body)
        if not isinstance(sid, str) or len(sid) > 256 or not sid or any(c in sid for c in ("/", "\\", "\x00")) or sid in {".", ".."}:
            raise ValueError("Invalid session ID")
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            previous = self._latest(con, sid)
            current_version = previous["version"] if previous else 0
            if data.pop("expected_version") != current_version:
                raise AnnotationConflict(previous)
            if previous and previous["source_ref"] != reference["source_ref"]:
                raise ValueError("Session source changed; refusing to attach to another recording")
            record = dict(reference, **data, schema_version=SCHEMA_VERSION,
                          session_id=sid, version=current_version + 1,
                          updated_at=datetime.now(timezone.utc).isoformat(),
                          annotation_scope="whole_recording", annotation_source="human")
            packed = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True)
            record["annotation_sha256"] = hashlib.sha256(packed.encode("utf-8")).hexdigest()
            con.execute("INSERT INTO revisions VALUES (?, ?, ?, ?)",
                        (sid, record["version"], record["updated_at"], json.dumps(record, ensure_ascii=False, allow_nan=False)))
            return record

    def export_rows(self, *, approved_only=True):
        with closing(self._connect()) as con:
            rows = con.execute("""SELECT r.body_json FROM revisions r
                JOIN (SELECT session_id, MAX(version) version FROM revisions GROUP BY session_id) latest
                ON r.session_id=latest.session_id AND r.version=latest.version ORDER BY r.session_id""")
            return [record for (packed,) in rows
                    if (record := json.loads(packed)) and (not approved_only or record["status"] == "approved")]
