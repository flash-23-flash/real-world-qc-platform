"""Recoverable stable-slot publication. Never delete source or previous exports.

Only validated staged datasets enter this module. Readers use ready.json; an
entire recording's replacement is committed together in the queue database.
Old directories are moved into _internal/replaced, not recursively deleted.
"""
from contextlib import closing, contextmanager, ExitStack
import json
from pathlib import Path
import sqlite3
import uuid

from qc_episode_layout import EXPORT_LAYOUT, TASK_SLUGS, assert_output_path, dataset_relative_path, validate_export_date
from qc_output_permissions import make_shared_output_tree, prepare_shared_output_directory
from qc_workflow import atomic_json, digest, now, packed
from internnav_contract import common_training_capabilities


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def marker(root, path):
    path = assert_output_path(root, path)
    return read_json(assert_output_path(root, path / "qc_export.json"))


def prepare_directory(workflow, path):
    assert_output_path(workflow.output_root, path)
    if workflow.shared_output:
        prepare_shared_output_directory(workflow.output_root, path)
    else:
        path.mkdir(parents=True, exist_ok=True)


@contextmanager
def publication_lock(workflow):
    """Block human/scan/queue writes only during the short rename transaction.

    Existing QC APIs release their SQLite transactions before taking another
    database lock. Other readers may continue; no nested finish/reconcile write
    connection is opened while this context holds the workflow transaction.
    """
    with ExitStack() as stack:
        qc = stack.enter_context(closing(workflow.qc._connect()))
        stack.enter_context(qc)
        qc.execute("BEGIN IMMEDIATE")
        scan_path = workflow.qc.root / "scan_jobs.sqlite3"
        if scan_path.exists():
            scan = stack.enter_context(closing(sqlite3.connect(scan_path, timeout=20)))
            stack.enter_context(scan)
            scan.execute("BEGIN IMMEDIATE")
        con = stack.enter_context(closing(workflow._connect()))
        stack.enter_context(con)
        con.execute("BEGIN IMMEDIATE")
        yield con


def assert_current(workflow, con, payload, job_id, owner):
    current = con.execute("SELECT j.id FROM jobs j JOIN current_jobs c ON c.job_id=j.id "
                          "WHERE j.id=? AND j.owner=? AND j.status='running' AND c.status='running'",
                          (job_id, owner)).fetchone()
    if not current or digest(workflow._payload(payload["session_id"], payload["reference"])) != job_id:
        raise ValueError("QC revision or conversion ownership changed; stable publication refused")


def owned_datasets(workflow, payload):
    """Inspect legacy flat slots and dated slots, without following symlinks."""
    result = []
    for task in TASK_SLUGS:
        parent = assert_output_path(workflow.output_root, workflow.output_root / task)
        if not parent.exists():
            continue
        paths = []
        for entry in sorted(parent.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            assert_output_path(workflow.output_root, entry)
            # Flat datasets remain discoverable for safe migration/replacement.
            if (entry / "qc_export.json").is_file():
                paths.append(entry)
                continue
            try:
                validate_export_date(entry.name)
            except ValueError:
                continue
            # The storage layout has exactly one date level. Never recursively
            # crawl user-owned directories or descend into symlinked buckets.
            paths.extend(sorted(entry.iterdir()))
        for path in paths:
            # Unrelated files are untouched. No symlink is followed for reading.
            if path.is_symlink() or not path.is_dir() or not (path / "qc_export.json").is_file():
                continue
            value = marker(workflow.output_root, path)
            if value.get("session_id") != payload["session_id"]:
                continue
            if (value.get("source_ref") != payload["source"]["source_ref"] or value.get("task_type") != task
                    or value.get("layout") not in {"task-grouped-v1", EXPORT_LAYOUT}
                    or type(value.get("segment_index")) is not int or value["segment_index"] < 0):
                raise ValueError("existing Episode ownership or layout does not match source")
            result.append((path, value))
    return result


def journal_write(workflow, path, value):
    atomic_json(path, value, shared_root=workflow.output_root if workflow.shared_output else None)


def rollback(workflow, journal):
    root = workflow.output_root
    backup = assert_output_path(root, Path(journal["backup"]))
    old = {item["target"]: item for item in journal["old"]}
    # Remove only this attempt's published directories, keeping their bytes for
    # diagnosis. Then restore *all* old slots, including removed/task-switched ones.
    for item in reversed(journal["new"]):
        target = assert_output_path(root, Path(item["target"]))
        if not target.exists():
            continue
        value = marker(root, target)
        if value == item["identity"]:
            failed = assert_output_path(root, backup / "failed_new" / target.relative_to(root))
            prepare_directory(workflow, failed.parent)
            if failed.exists():
                raise ValueError("recovery destination occupied; refusing overwrite")
            target.rename(failed)
        elif str(target) not in old or value != old[str(target)]["identity"]:
            raise ValueError("stable target changed during recovery; manual inspection required")
    for item in reversed(journal["old"]):
        target = assert_output_path(root, Path(item["target"]))
        saved = assert_output_path(root, Path(item["backup"]))
        if not saved.is_relative_to(backup):
            raise ValueError("invalid publication backup path")
        if saved.exists():
            if target.exists() or marker(root, saved) != item["identity"]:
                raise ValueError("cannot safely restore previous Episode")
            saved.rename(target)
        elif not target.exists() or marker(root, target) != item["identity"]:
            raise ValueError("previous Episode missing during recovery")
    final = assert_output_path(root, Path(journal["final"]))
    if not journal["final_existed"] and final.exists():
        if read_json(assert_output_path(root, final / "manifest.json")).get("job_id") != journal["job_id"]:
            raise ValueError("job audit directory changed during recovery")
        failed = assert_output_path(root, backup / "failed_job")
        if failed.exists():
            raise ValueError("recovery audit destination occupied")
        final.rename(failed)


def recover_publications(workflow):
    directory = assert_output_path(workflow.output_root, workflow.output_root / "_internal/publications")
    if not directory.exists():
        return
    for path in sorted(directory.glob("*.json")):
        assert_output_path(workflow.output_root, path)
        journal = read_json(path)
        if journal.get("state") != "prepared":
            continue
        with publication_lock(workflow) as con:
            row = con.execute("SELECT output_json FROM jobs WHERE id=?", (journal["job_id"],)).fetchone()
            output = json.loads(row[0] or "{}") if row else {}
            if output.get("publication_id") == journal["publication_id"]:
                journal["state"] = "committed"
            else:
                rollback(workflow, journal)
                journal["state"] = "rolled_back"
            journal["recovered_at"] = now()
            journal_write(workflow, path, journal)
            workflow._write_ready_index(con)


def publish(workflow, staging, payload, job_id, owner, robot_id, exported, source_hashes, validate_export):
    """Replace old slots and commit the ready index, or roll back all slots."""
    root, date = workflow.output_root, payload["config"]["export_date"]
    recording_date = payload["config"].get("recording_date") or date
    final = assert_output_path(root, root / "_internal/jobs" / job_id)
    attempt = uuid.uuid4().hex
    journal_path = assert_output_path(root, root / "_internal/publications" / (attempt + ".json"))
    backup = assert_output_path(root, root / "_internal/replaced" / job_id[:16] / attempt[:12])
    datasets, incoming = [], []
    export_schema = payload["config"].get("export_schema")
    training_ready = bool(exported) and all(segment.get("training_ready") is True for segment in exported)
    owned = owned_datasets(workflow, payload)
    for index, segment in enumerate(exported):
        default_target = assert_output_path(root, root / dataset_relative_path(segment["task_type"], date,
                                                   robot_id, payload["session_id"], index, job_id,
                                                   recording_date=recording_date))
        # Reuse stable slots only inside this task/date bucket. Legacy flat and
        # other-date slots are backed up, never selected as the new destination.
        candidates = [(path, value) for path, value in owned
                      if value["task_type"] == segment["task_type"] and value["segment_index"] == index
                      and path.parent == default_target.parent
                      and value.get("recording_date", value.get("batch_date")) == recording_date]
        target = min(candidates, key=lambda entry: (entry[1].get("qc_document_version", 0), str(entry[0])))[0] if candidates else default_target
        temporary = assert_output_path(root, staging / segment["path"])
        identity = {"layout": EXPORT_LAYOUT, "batch_date": date, "batch_date_is_capture_date": False,
                    "recording_date": recording_date,
                    "job_id": job_id, "session_id": payload["session_id"], "robot_id": robot_id,
                    "segment_id": segment["segment_id"], "segment_index": index,
                    "task_type": segment["task_type"], "source_ref": payload["source"]["source_ref"],
                    "qc_document_version": payload["document"]["version"], "raw_read_only": True,
                    "training_capabilities": segment.get("training_capabilities", []),
                    "training_readiness_scope": "declared_capabilities_only",
                    "export_schema": export_schema, "training_ready": segment.get("training_ready") is True}
        atomic_json(temporary / "qc_export.json", identity)
        if target.exists() and str(target) not in {str(path) for path, _ in owned}:
            raise ValueError("stable Episode destination is not owned by this recording")
        datasets.append({**segment, "path": str(target), "batch_date": date,
                         "recording_date": recording_date, "robot_id": robot_id})
        incoming.append({"temporary": str(temporary), "target": str(target), "identity": identity})
    manifest = {"schema": "qc-approved-episodes/3", "export_layout": EXPORT_LAYOUT,
                "export_date": date, "recording_date": recording_date,
                "job_id": job_id, "session_id": payload["session_id"],
                "qc_document_version": payload["document"]["version"], "created_at": now(),
                "raw_read_only": True, "training_ready": training_ready, "export_schema": export_schema,
                "source_files": source_hashes,
                "training_capabilities": common_training_capabilities(datasets),
                "training_readiness_scope": "declared_capabilities_only",
                "readiness": ("validated_internnav_v2.1_for_declared_capabilities; missing supervision remains explicit"
                              if training_ready else "qc_approved_episode_interchange; derived goal/pixel/expert labels not generated"),
                "segments": datasets, "datasets": datasets}
    atomic_json(staging / "manifest.json", manifest)
    atomic_json(staging / "SUCCESS.json", {"job_id": job_id, "completed_at": now()})
    prepare_directory(workflow, final.parent)
    prepare_directory(workflow, journal_path.parent)
    for item in incoming:
        prepare_directory(workflow, Path(item["target"]).parent)
    if workflow.shared_output:
        make_shared_output_tree(root, staging)
    journal = {"schema": 1, "publication_id": attempt, "job_id": job_id, "session_id": payload["session_id"],
               "state": "prepared", "created_at": now(), "backup": str(backup), "final": str(final),
               "final_existed": final.exists(), "new": incoming,
               "old": [{"target": str(path), "backup": str(backup / "old" / path.relative_to(root)),
                        "identity": value} for path, value in owned]}
    result = {"path": str(final), "manifest": str(final / "manifest.json"), "publication_id": attempt,
              "export_layout": EXPORT_LAYOUT, "export_date": date, "recording_date": recording_date,
              "segment_count": len(datasets),
              "frame_count": sum(item["frame_count"] for item in datasets), "training_ready": training_ready,
              "export_schema": export_schema,
              "training_capabilities": common_training_capabilities(datasets),
              "training_readiness_scope": "declared_capabilities_only",
              "segments": datasets, "datasets": datasets, "previous_output_backup": str(backup / "old") if owned else None}
    prepared = False
    try:
        with publication_lock(workflow) as con:
            assert_current(workflow, con, payload, job_id, owner)
            # Idempotent recovery after a committed publication, before the
            # caller observed success. Never replace identical published output.
            if final.exists():
                prior = read_json(assert_output_path(root, final / "manifest.json"))
                if (prior.get("job_id") != job_id or not (final / "SUCCESS.json").is_file()
                        or prior.get("source_files") != source_hashes or prior.get("datasets") != datasets):
                    raise ValueError("existing audit manifest differs from current conversion")
                for item, dataset in zip(incoming, datasets):
                    target = Path(item["target"])
                    if not target.exists() or marker(root, target) != item["identity"] or validate_export(target)["frame_count"] != dataset["frame_count"]:
                        raise ValueError("completed stable Episode is missing or has changed")
                result.pop("publication_id")
                result.pop("previous_output_backup")
                previous_row = con.execute("SELECT output_json FROM jobs WHERE id=?", (job_id,)).fetchone()
                previous_output = json.loads(previous_row[0] or "{}") if previous_row else {}
                if previous_output.get("datasets") == datasets:
                    result = previous_output
            else:
                # Verify the inventory again under the lock. External file
                # mutations fail closed; only owned old directories are moved.
                if owned_datasets(workflow, payload) != owned:
                    raise ValueError("Episode output changed during publication preparation")
                prepare_directory(workflow, backup)
                for item in journal["old"]:
                    prepare_directory(workflow, Path(item["backup"]).parent)
                journal_write(workflow, journal_path, journal)
                prepared = True
                for item in journal["old"]:
                    target, saved = Path(item["target"]), Path(item["backup"])
                    assert_output_path(root, target); assert_output_path(root, saved)
                    if saved.exists() or marker(root, target) != item["identity"]:
                        raise ValueError("Episode backup destination or source changed")
                    target.rename(saved)
                for item in incoming:
                    temporary, target = Path(item["temporary"]), Path(item["target"])
                    assert_output_path(root, temporary); assert_output_path(root, target)
                    if target.exists():
                        raise ValueError("Episode slot became occupied")
                    temporary.rename(target)
                staging.rename(final)
                assert_current(workflow, con, payload, job_id, owner)
            con.execute("UPDATE jobs SET status='succeeded',output_json=?,error=NULL,owner=NULL,lease_until=NULL,available_at=0,updated_at=? WHERE id=?",
                        (packed(result), now(), job_id))
            con.execute("UPDATE current_jobs SET status='succeeded',reason='',updated_at=? WHERE job_id=?", (now(), job_id))
            workflow._write_ready_index(con)
        if prepared:
            journal["state"] = "committed"
            journal_write(workflow, journal_path, journal)
        return result
    except Exception:
        if prepared:
            # Check the durable DB before rollback, including errors in the
            # post-commit journal write. Committed outputs must not be reverted.
            recover_publications(workflow)
            with closing(workflow._connect()) as con:
                row = con.execute("SELECT status,output_json FROM jobs WHERE id=?", (job_id,)).fetchone()
            output = json.loads(row["output_json"] or "{}") if row else {}
            if row and row["status"] == "succeeded" and output.get("publication_id") == attempt:
                return output
        raise
