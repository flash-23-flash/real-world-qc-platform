#!/usr/bin/env python3
"""Retire QC reviewers without changing review history or conversion jobs.

Dry-run is the default. The workflow API snapshot defines visible assignments;
historical assignments absent from that snapshot are transferred separately.
Only --apply writes, with an online SQLite backup and a transaction audit.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
import uuid


DEFAULT_REMOVALS = ("luke_chang", "sergio", "kyle")
SCHEMA = "qc-member-reassignment/1"


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def connect(path, *, readonly):
    connection = sqlite3.connect(
        Path(path).resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rw"),
        uri=True, timeout=20,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=20000")
    if readonly:
        connection.execute("PRAGMA query_only=ON")
    return connection


def roster_state(connection):
    return {
        "members": [dict(row) for row in connection.execute(
            "SELECT id,name,ordinal FROM members ORDER BY ordinal,id")],
        "assignments": [dict(row) for row in connection.execute(
            "SELECT session_id,member_id,assigned_at,actor FROM assignments ORDER BY session_id")],
    }


def marker_key(removals):
    return SCHEMA + ":" + packed(sorted(removals))


def previous_migration(connection, removals):
    row = connection.execute("SELECT value FROM settings WHERE key=?", (marker_key(removals),)).fetchone()
    if row is None:
        return None
    audit = json.loads(row[0])
    if audit.get("schema") != SCHEMA or sorted(audit.get("removed_members", [])) != sorted(removals):
        raise ValueError("Existing migration marker is incompatible")
    retired = set(removals)
    state = roster_state(connection)
    if any(row["id"] in retired for row in state["members"]) or any(
        row["member_id"] in retired for row in state["assignments"]
    ):
        raise ValueError("Retired reviewers reappeared after the recorded migration")
    return audit


def seconds(row):
    value = row.get("duration_s")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0 else 0.0


def allocation_counts(assignments, visible_ids, member_ids):
    visible = Counter(row["member_id"] for row in assignments if row["session_id"] in visible_ids)
    hidden = Counter(row["member_id"] for row in assignments if row["session_id"] not in visible_ids)
    return {mid: {"visible": visible[mid], "hidden": hidden[mid], "total": visible[mid] + hidden[mid]}
            for mid in member_ids}


def build_plan(state, snapshot, removals, *, actor, timestamp):
    retired = set(removals)
    members = state["members"]
    by_id = {row["id"]: row for row in members}
    if not retired or not retired <= by_id.keys():
        raise ValueError("Every reviewer to retire must exist in the current roster")
    remaining = [row for row in members if row["id"] not in retired]
    if not remaining:
        raise ValueError("At least one reviewer must remain")
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("assignments"), list):
        raise ValueError("Snapshot must contain the workflow assignments list")
    snapshot_members = snapshot.get("members")
    if not isinstance(snapshot_members, list) or {row["id"] for row in snapshot_members} != set(by_id):
        raise ValueError("Snapshot roster differs from the current database roster")
    current = {row["session_id"]: row for row in state["assignments"]}
    if any(row["member_id"] not in by_id for row in current.values()):
        raise ValueError("Database already contains assignments with an unknown reviewer")
    visible = {}
    for row in snapshot["assignments"]:
        sid = row.get("session_id") or row.get("id")
        if not isinstance(sid, str) or not sid or sid in visible:
            raise ValueError("Snapshot has a missing or duplicate session ID")
        if row.get("id", sid) != sid:
            raise ValueError("Snapshot session ID fields disagree")
        if sid not in current or current[sid]["member_id"] != row.get("member_id"):
            raise ValueError("Snapshot assignment owner changed: " + sid)
        visible[sid] = row
    visible_ids = set(visible)
    if not visible_ids:
        raise ValueError("An empty workflow snapshot cannot define visible tasks")
    remaining_ids = [row["id"] for row in remaining]
    counts = allocation_counts(state["assignments"], visible_ids, remaining_ids)
    durations = {mid: sum(seconds(row) for row in visible.values() if row["member_id"] == mid)
                 for mid in remaining_ids}
    affected = [row for row in state["assignments"] if row["member_id"] in retired]
    visible_moves = sorted((row for row in affected if row["session_id"] in visible_ids),
                           key=lambda row: (-seconds(visible[row["session_id"]]),
                                            str(visible[row["session_id"]].get("started_at") or ""),
                                            row["session_id"]))
    hidden_moves = sorted((row for row in affected if row["session_id"] not in visible_ids),
                          key=lambda row: row["session_id"])
    changes = []
    for category, rows in (("visible", visible_moves), ("hidden", hidden_moves)):
        for before in rows:
            chosen = min(remaining, key=lambda member: (
                counts[member["id"]][category],
                durations[member["id"]], member["ordinal"], member["id"],
            ))["id"]
            after = dict(before, member_id=chosen, assigned_at=timestamp, actor=actor)
            changes.append({"visibility": category, "before": dict(before), "after": after})
            counts[chosen][category] += 1
            counts[chosen]["total"] += 1
            if category == "visible":
                durations[chosen] += seconds(visible[before["session_id"]])
    for category in ("visible", "total"):
        values = [counts[mid][category] for mid in remaining_ids]
        if max(values) - min(values) > 1:
            raise ValueError("Cannot balance " + category + " tasks without moving retained reviewers' assignments")
    return {
        "schema": SCHEMA, "removed_members": sorted(retired),
        "removed_roster_rows": [row for row in members if row["id"] in retired],
        "remaining_members": remaining_ids, "timestamp": timestamp, "actor": actor,
        "visible_task_count": len(visible_ids), "total_assignment_count": len(current),
        "moved_visible": len(visible_moves), "moved_hidden": len(hidden_moves),
        "unchanged_assignment_count": len(current) - len(affected),
        "counts_before": allocation_counts(state["assignments"], visible_ids, list(by_id)),
        "counts_after": counts, "changes": changes,
    }


def backup_database(database, destination):
    """Use SQLite's online backup API, never copy a possibly active DB file."""
    started = time.monotonic()

    def progress(status, remaining, total):
        if time.monotonic() - started > 30:
            raise TimeoutError("Online backup exceeded 30 seconds; database was not migrated")

    with closing(connect(database, readonly=True)) as source, closing(sqlite3.connect(destination)) as target:
        source.backup(target, pages=128, progress=progress, sleep=0.05)
        if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("SQLite backup failed its integrity check")


def write_audit(audit):
    target = Path(audit["audit_path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp-" + uuid.uuid4().hex)
    temporary.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(target)


def migrate(database, snapshot_path, *, backup_dir=None, apply=False,
            removals=DEFAULT_REMOVALS, actor="qc-roster-reassignment"):
    database = Path(database).resolve()
    removals = tuple(removals)
    if not removals or len(set(removals)) != len(removals):
        raise ValueError("Reviewer IDs must be nonempty and unique")
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
        raise ValueError("Actor must be a nonempty string of at most 128 characters")
    with closing(connect(database, readonly=True)) as connection:
        connection.execute("BEGIN")
        prior = previous_migration(connection, removals)
        state = roster_state(connection)
    if prior is not None:
        if apply and not Path(prior["audit_path"]).is_file():
            write_audit(prior)
        return {**prior, "status": "already_applied"}
    raw_snapshot = Path(snapshot_path).read_bytes()
    snapshot = json.loads(raw_snapshot.decode("utf-8-sig"))
    timestamp = datetime.now(timezone.utc).isoformat()
    audit = build_plan(state, snapshot, removals, actor=actor, timestamp=timestamp)
    audit.update(database=str(database), snapshot_sha256=hashlib.sha256(raw_snapshot).hexdigest(),
                 status="dry_run")
    if not apply:
        return audit
    if backup_dir is None:
        raise ValueError("--backup-dir is required with --apply")
    directory = Path(backup_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    migration_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12]
    backup = directory / (migration_id + ".before.sqlite3")
    audit.update(status="applied", migration_id=migration_id, backup_path=str(backup),
                 audit_path=str(directory / (migration_id + ".audit.json")))
    # Backup before obtaining a write lock: backing up the same connection
    # while it owns BEGIN IMMEDIATE can deadlock. Recheck every owner below.
    backup_database(database, backup)
    with closing(connect(database, readonly=False)) as connection, connection:
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("BEGIN IMMEDIATE")
        prior = previous_migration(connection, removals)
        if prior is not None:
            return {**prior, "status": "already_applied"}
        if roster_state(connection) != state:
            raise ValueError("Roster or assignments changed during backup; retry with a fresh snapshot")
        for change in audit["changes"]:
            before, after = change["before"], change["after"]
            updated = connection.execute(
                "UPDATE assignments SET member_id=?,assigned_at=?,actor=? "
                "WHERE session_id=? AND member_id=? AND assigned_at=? AND actor=?",
                (after["member_id"], after["assigned_at"], after["actor"], before["session_id"],
                 before["member_id"], before["assigned_at"], before["actor"]),
            )
            if updated.rowcount != 1:
                raise ValueError("Assignment changed during migration: " + before["session_id"])
        for mid in removals:
            connection.execute("DELETE FROM members WHERE id=?", (mid,))
        if connection.execute(
            "SELECT COUNT(*) FROM assignments a LEFT JOIN members m ON m.id=a.member_id WHERE m.id IS NULL"
        ).fetchone()[0]:
            raise ValueError("Migration would leave assignments without a reviewer")
        connection.execute("INSERT INTO settings(key,value) VALUES (?,?)", (marker_key(removals), packed(audit)))
    # The complete audit is already durable in the same transaction. If this
    # optional file write fails, rerunning --apply recreates it from settings.
    write_audit(audit)
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, required=True, help="Saved /api/qc/workflow JSON")
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--remove", action="append", help="Reviewer ID; default: luke_chang, sergio, kyle")
    parser.add_argument("--actor", default="qc-roster-reassignment")
    parser.add_argument("--apply", action="store_true", help="Apply the transaction; otherwise only print the plan")
    args = parser.parse_args()
    result = migrate(args.db, args.snapshot, backup_dir=args.backup_dir, apply=args.apply,
                     removals=args.remove or DEFAULT_REMOVALS, actor=args.actor)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
