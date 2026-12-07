#!/usr/bin/env python3
"""Single-concurrency approved-QC export worker; no source writes or approvals."""
from __future__ import annotations

import argparse
import errno
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid
import signal

from qc_store import QCStore
from qc_runtime import OSS_PUBLICATION, PACKAGE, WORK
from qc_episode_layout import (EXPORT_LAYOUT, assert_output_path,
                               dataset_relative_path, validate_export_date)
from qc_output_permissions import make_shared_output_tree, prepare_shared_output_directory
from qc_workflow import QCWorkflow, atomic_json, digest, now
from internnav_contract import EXPORT_SCHEMA as INTERNNAV_SCHEMA, common_training_capabilities
from qc_conversion_status import ConversionHeartbeat
from qc_process_lock import lock_exclusive


@contextmanager
def worker_lock(root):
    """An OS lock complements queue leases; a second worker fails closed."""
    with (Path(root) / "conversion_worker.lock").open("a+b") as stream:
        lock_exclusive(stream, blocking=False)
        yield


def refresh_recording_sources(workflow):
    """A newly registered robot must not require a daemon restart to be seen."""
    selected = os.environ.get('VLN_RECORDING_SOURCES_CONFIG')
    if not selected:
        return False
    signature = (selected, hashlib.sha256(Path(selected).read_bytes()).hexdigest())
    if getattr(workflow, '_source_config_signature', None) == signature:
        return False
    from recording_sources import RecordingSources
    sources = RecordingSources(workflow.qc.dataset_root, config_path=selected)
    sources.require_separate(workflow.qc.root)
    sources.require_separate(workflow.output_root)
    workflow.qc.sources = sources
    workflow._source_config_signature = signature
    print(json.dumps({'event': 'recording_sources_reloaded', 'robots': sorted(sources.mounts)}), flush=True)
    return True


def restore_current_stale_job(workflow, state, reference):
    """Recover only the still-approved exact revision, never superseded work."""
    if state.get('status') != 'stale' or not state.get('job_id'):
        return state
    payload = workflow._payload(state['session_id'], reference)
    if digest(payload) != state['job_id']:
        return state
    with closing(workflow._connect()) as con, con:
        con.execute('BEGIN IMMEDIATE')
        changed = con.execute(
            "UPDATE jobs SET status='queued',owner=NULL,lease_until=NULL,available_at=0,error=NULL,updated_at=? "
            "WHERE id=? AND session_id=? AND status='stale' AND output_json IS NULL AND attempts<3 "
            "AND (lease_until IS NULL OR lease_until<=?) "
            "AND (owner IS NULL OR lease_until IS NOT NULL) "
            "AND EXISTS(SELECT 1 FROM current_jobs c WHERE c.job_id=jobs.id AND c.session_id=jobs.session_id AND c.status='stale')",
            (now(), state['job_id'], state['session_id'], time.time())).rowcount
        if changed:
            con.execute("UPDATE current_jobs SET status='queued',reason='',updated_at=? WHERE job_id=? AND status='stale'",
                        (now(), state['job_id']))
    if changed:
        print(json.dumps({'event': 'restored_current_approved_job', 'session_id': state['session_id'],
                          'job_id': state['job_id']}), flush=True)
        return {**state, 'status': 'queued', 'reason': ''}
    return state


def reconcile_documents(workflow, stopping=None):
    refresh_recording_sources(workflow)
    with closing(workflow.qc._connect()) as con:
        rows = con.execute("SELECT body_json FROM documents d WHERE version=(SELECT MAX(version) FROM documents WHERE session_id=d.session_id)").fetchall()
    results = []
    for row in rows:
        if stopping is not None and stopping.is_set():
            break
        document = json.loads(row[0])
        sid = document["session_id"]
        try:
            ref = workflow._reference(sid, document.get("source_ref"))
        except (OSError, ValueError, KeyError):
            ref = document
        # Keep the original reference fields stable across HTTP and daemon
        # reconciliation; only immutable source identity contributes to job ID.
        state = workflow.reconcile(sid, ref)
        try:
            state = restore_current_stale_job(workflow, state, ref)
        except (OSError, ValueError, KeyError):
            # A concurrent review/source change is reconciled on the next pass.
            pass
        results.append(state)
    return results


def claim_next_job(workflow, owner, stopping, health):
    """Drain the committed queue before an expensive full-source discovery pass.

    A claim is not an approval: run_job rechecks current QC/source eligibility
    before hashing or exporting, then rechecks again before publication.
    """
    refresh_recording_sources(workflow)
    from qc_episode_publication import recover_publications
    recover_publications(workflow)
    if stopping.is_set():
        return None
    job = workflow.claim(owner)
    if job:
        return job
    health.update(phase='reconciling', current_session=None, current_job_id=None)
    reconcile_documents(workflow, stopping=stopping)
    if stopping.is_set():
        return None
    health.update(last_scan_at=now(), phase='idle')
    return workflow.claim(owner)


def validate_export(output, export_schema=None):
    if export_schema is not None:
        if export_schema != INTERNNAV_SCHEMA:
            raise ValueError("unsupported training export schema: " + str(export_schema))
        from internnav_validation import validate_export as validate_training_export
        report = validate_training_export(output)
        quality = report.get("quality", {})
        training_ready = report.get("training_ready", quality.get("training_ready"))
        if (report.get("export_schema") != INTERNNAV_SCHEMA or training_ready is not True
                or quality.get("training_ready", True) is not True
                or not report.get("frame_count") or quality.get("has_image") is not True):
            raise ValueError("InternNav export did not pass training validation")
        common_training_capabilities([report])
        return report
    required = ["data/chunk-000/episode_000000.parquet", "meta/episode.json",
                "meta/episodes.jsonl", "meta/camera_config.json", "qc/report.json"]
    for name in required:
        path = output / name
        if not path.is_file() or not path.stat().st_size:
            raise ValueError("converter did not produce required file: " + name)
    parquet = output / required[0]
    with parquet.open("rb") as stream:
        if stream.read(4) != b"PAR1":
            raise ValueError("invalid Parquet header")
        stream.seek(-4, 2)
        if stream.read(4) != b"PAR1":
            raise ValueError("incomplete Parquet output")
    report = json.loads((output / "qc/report.json").read_text(encoding="utf-8"))
    import pyarrow.parquet as pq
    metadata = pq.read_metadata(parquet)
    if metadata.num_rows != report.get("frame_count"):
        raise ValueError("Parquet row count differs from converter report")
    schema = pq.read_schema(parquet)
    if not {"frame_index", "timestamp", "observation.images"}.issubset(set(schema.names)):
        raise ValueError("Parquet is missing required navigation frame fields")
    if report.get("parquet_error") or report.get("decode_error_count", 0) or report.get("image_warning_count", 0):
        raise ValueError("converted output has Parquet, decoder or image validation errors")
    if not report.get("frame_count") or not report.get("quality", {}).get("has_image"):
        raise ValueError("converted navigation segment has no usable image frames")
    images = [path for path in (output / "videos").rglob("*") if path.is_file()]
    if not images:
        raise ValueError("converted navigation segment has no image files")
    return report


def _publish_task_datasets(workflow, staging, payload, job_id, owner, robot_id, exported, source_hashes):
    if getattr(workflow,'oss_episodes',False):
        from episode_publish import publish as publish_oss
        return publish_oss(workflow,staging,payload,job_id,owner,robot_id,exported,source_hashes)
    from qc_episode_publication import publish
    return publish(workflow, staging, payload, job_id, owner, robot_id, exported, source_hashes,
                   lambda output: validate_export(output, payload.get("config", {}).get("export_schema")))


def storage_exhausted(exc):
    return isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.EDQUOT}


def defer_storage_job(workflow, job_id, owner, error):
    """Infrastructure outages must not exhaust a recording's retry budget."""
    with closing(workflow._connect()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        changed = con.execute(
            "UPDATE jobs SET status='queued',attempts=MAX(0,attempts-1),"
            "error=?,owner=NULL,lease_until=NULL,available_at=?,updated_at=? "
            "WHERE id=? AND owner=? AND status='running'",
            (error[:2000], time.time()+60, now(), job_id, owner)).rowcount
        if changed:
            con.execute("UPDATE current_jobs SET status='queued',reason=?,updated_at=? "
                        "WHERE job_id=?", (error[:2000], now(), job_id))
        return bool(changed)


def record_job_failure(workflow, staging, job_id, owner, exc):
    error = f"{type(exc).__name__}: {exc}"
    outage = storage_exhausted(exc)
    try:
        if staging.exists():
            atomic_json(staging / "FAILED.json", {"error": error[:2000], "updated_at": now()})
    except OSError as marker_error:
        # The disk that caused the failure may also reject FAILED.json.
        # Always release the local queue lease instead of waiting five minutes.
        outage = outage or storage_exhausted(marker_error)
        print(json.dumps({"event": "failure_marker_error", "job_id": job_id,
                          "error": str(marker_error)}), flush=True)
    if outage:
        deferred = defer_storage_job(workflow, job_id, owner, error)
        print(json.dumps({"event": "conversion_deferred_for_storage", "job_id": job_id,
                          "queue_preserved": deferred, "error": error}), flush=True)
    else:
        workflow.finish(job_id, owner, error=error)


def converter_storage_error(log_path):
    """Recognize explicit OS capacity errors, not arbitrary converter failures."""
    with log_path.open("rb") as stream:
        stream.seek(max(0, log_path.stat().st_size - 65536))
        tail = stream.read().decode("utf-8", errors="replace")
    for code in (errno.ENOSPC, errno.EDQUOT):
        if f"[Errno {code}]" in tail:
            return OSError(code, "converter output storage unavailable; see " + str(log_path))
    return None


def converter_failure_message(log_path, returncode):
    """Keep the actionable cause in the queue instead of only a log filename."""
    with log_path.open('rb') as stream:
        stream.seek(max(0, log_path.stat().st_size - 2 * 1024 * 1024))
        tail = stream.read().decode('utf-8', errors='replace')
    lines = [line for line in tail.splitlines() if 'conversion failed:' in line]
    if not lines:
        return f'converter exited {returncode}; see {log_path}'
    message = lines[-1].split('conversion failed:', 1)[1].strip()
    marker = 'recording fails duration/path/synchronization gates: '
    if marker in message:
        try:
            quality = json.loads(message.split(marker, 1)[1])
            summary = {key: quality.get(key) for key in ('anchor_frames', 'synchronized_frames',
                       'usable_frames', 'sync_ratio', 'usable_ratio', 'dropped_by_reason',
                       'sync_tolerance_ms')}
            message = marker + json.dumps(summary, ensure_ascii=False)
        except (ValueError, TypeError):
            pass
    return message[:1500] + '; log=' + str(log_path)


def reconcile_before_publication(workflow, payload):
    """Retry only transient SQLite contention after expensive conversion work."""
    import sqlite3
    for attempt in range(3):
        try:
            return workflow.reconcile(payload["session_id"], payload["reference"])
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", None)
            locked = ((isinstance(code, int) and (code & 0xff) in (5, 6))
                      or (code is None and str(exc) in {"database is locked", "database table is locked"}))
            if not locked or attempt == 2:
                raise
            time.sleep(1)


def run_job(workflow, job, runner=subprocess.run):
    payload, job_id, owner = job["payload"], job["id"], job["owner"]
    stop_heartbeat = threading.Event()
    def keep_alive():
        while not stop_heartbeat.wait(30):
            if not workflow.heartbeat(job_id, owner):
                return
    heartbeat = threading.Thread(target=keep_alive, daemon=True)
    heartbeat.start()
    # Keep temporary paths short enough for Windows-based acceptance tests;
    # the full immutable key remains in the snapshot and final version path.
    staging = workflow.output_root / ".staging" / (job_id[:16] + "-" + uuid.uuid4().hex[:12])
    try:
        from qc_episode_publication import recover_publications
        recover_publications(workflow)
        # Check current human decisions again immediately before expensive I/O.
        state = workflow.reconcile(payload["session_id"], payload["reference"])
        if state.get("job_id") != job_id or state.get("status") != "running":
            return False
        if hashlib.sha256(workflow.converter.read_bytes()).hexdigest() != payload["converter_sha256"]:
            raise ValueError("converter version changed while queued; reconcile required")
        if (payload.get("converter_dependencies", {}) != workflow.converter_dependencies()):
            raise ValueError("converter dependencies changed while queued; reconcile required")
        export_date = validate_export_date(getattr(workflow, "export_date", ""))
        config = payload.get("config", {})
        if config.get("export_date", "") != export_date or (export_date and config.get("export_layout") != EXPORT_LAYOUT):
            raise ValueError("Episode export layout changed while queued; reconcile required")
        source_hashes = workflow.verify_source(payload)
        if workflow.shared_output:
            prepare_shared_output_directory(workflow.output_root, staging.parent)
        staging.mkdir(parents=True, exist_ok=False)
        atomic_json(staging / "qc_snapshot.json", payload)
        source = workflow.qc.sources.resolve(payload["source"]["source_ref"], payload["session_id"])
        source_episode = json.loads((source / "episode.json").read_text(encoding="utf-8-sig"))
        robot_id = str(source_episode.get("robot_id") or source.parent.parent.name)
        exported = []
        for index, segment in enumerate(payload["segments"]):
            # Directory names are generated, not interpolated annotation IDs.
            segment_name = f"segment_{index:04d}"
            target = staging / segment_name
            sidecar = staging / (segment_name + "_annotation.json")
            atomic_json(sidecar, {"instruction": segment["instruction"], "task_type": segment["task_type"],
                        "manipulation_instruction": segment.get("manipulation_instruction", ""),
                        "qc_annotation": segment, "source_provenance": {
                            "session_id": payload["session_id"], "source_ref": payload["source"]["source_ref"],
                            "source_files": source_hashes, "qc_document_version": payload["document"]["version"],
                            "qc_document_sha256": payload["document"].get("document_sha256"),
                            "qc_report_sha256": digest(payload["report"]), "conversion_job_id": job_id}})
            command = [sys.executable, str(workflow.converter), "--session", str(source), "--output", str(target),
                       "--sample-hz", str(config["sample_hz"]), "--max-frames", str(config["max_frames"]), "--all-images", "--parquet",
                       "--start-seconds", str(segment["markers"]["Nav_Start"]),
                       "--end-seconds", str(segment["markers"]["Nav_Stop"]), "--annotation-file", str(sidecar)]
            if config.get("export_schema") == INTERNNAV_SCHEMA:
                min_path = config["min_path_length_m"]
                if segment["task_type"] == "ObjectNav":
                    min_path = config.get("objectnav_min_path_length_m", min_path)
                command.extend(["--min-duration-s", str(config["min_duration_s"]),
                                "--min-path-length-m", str(min_path),
                                "--sync-tolerance-ms", str(config["sync_tolerance_ms"])])
            with (staging / (segment_name + ".log")).open("wb") as log:
                completed = runner(command, stdout=log, stderr=subprocess.STDOUT, timeout=24*3600, check=False)
            if completed.returncode != 0:
                storage_error = converter_storage_error(staging / (segment_name + ".log"))
                if storage_error is not None:
                    raise storage_error
                raise ValueError(converter_failure_message(staging / (segment_name + '.log'), completed.returncode))
            report = validate_export(target, config.get("export_schema"))
            trained = config.get("export_schema") == INTERNNAV_SCHEMA
            exported.append({"segment_id": segment["id"], "path": segment_name,
                             "task_type": segment["task_type"], "instruction": segment["instruction"],
                             "manipulation_instruction": segment.get("manipulation_instruction", ""),
                             "markers": segment["markers"], "frame_count": report["frame_count"],
                             "missing_fields": report.get("missing_fields", []), "training_ready": trained,
                             "training_capabilities": report.get("training_capabilities", []) if trained else [],
                             "export_schema": config.get("export_schema")})
        if workflow._source(payload["session_id"], payload["reference"]) != payload["source"]:
            raise ValueError("source changed while converting")
        state = reconcile_before_publication(workflow, payload)
        if state.get("job_id") != job_id or state.get("status") != "running":
            atomic_json(staging / "STALE.json", {"reason": "QC revision changed during conversion", "updated_at": now()})
            return False
        if export_date:
            _publish_task_datasets(workflow, staging, payload, job_id, owner, robot_id, exported, source_hashes)
            workflow.reconcile(payload["session_id"], payload["reference"])
            return True
        final = workflow.output_root / "versions" / job_id
        training_ready = bool(exported) and all(item["training_ready"] for item in exported)
        manifest = {"schema": "qc-approved-episodes/1", "job_id": job_id, "session_id": payload["session_id"],
                    "qc_document_version": payload["document"]["version"], "created_at": now(),
                    "raw_read_only": True, "training_ready": training_ready, "export_schema": config.get("export_schema"),
                    "training_capabilities": common_training_capabilities(exported),
                    "training_readiness_scope": "declared_capabilities_only",
                    "readiness": ("validated_internnav_v2.1_for_declared_capabilities; missing supervision remains explicit"
                                  if training_ready else "qc_approved_episode_interchange; derived goal/pixel/expert labels not generated"),
                    "source_files": source_hashes, "segments": exported}
        atomic_json(staging / "manifest.json", manifest)
        atomic_json(staging / "SUCCESS.json", {"job_id": job_id, "completed_at": now()})
        if workflow.shared_output:
            prepare_shared_output_directory(workflow.output_root, final.parent)
            # Apply sharing after every package file is written, while the
            # package is still unpublished. Renaming preserves these modes.
            make_shared_output_tree(workflow.output_root, staging)
        else:
            final.parent.mkdir(parents=True, exist_ok=True)
        if final.exists():
            # Crash after atomic publication can leave an already complete
            # immutable package. Reuse it, never overwrite/delete it.
            prior = json.loads((final / "manifest.json").read_text(encoding="utf-8"))
            if prior.get("job_id") != job_id or not (final / "SUCCESS.json").is_file():
                raise ValueError("immutable output directory already exists but is incomplete")
            manifest = prior
            if workflow.shared_output:
                make_shared_output_tree(workflow.output_root, final)
        else:
            staging.rename(final)
        result = {"path": str(final), "manifest": str(final / "manifest.json"),
                  "segment_count": len(exported), "frame_count": sum(x["frame_count"] for x in exported),
                  "training_ready": training_ready, "export_schema": config.get("export_schema"),
                  "training_capabilities": common_training_capabilities(exported),
                  "training_readiness_scope": "declared_capabilities_only",
                  "segments": [{**item, "path": str(final / item["path"])} for item in manifest["segments"]]}
        published = workflow.finish(job_id, owner, output=result)
        # Close the human-update-before-finish race. The central ready index
        # removes this revision if decisions changed while it was published.
        workflow.reconcile(payload["session_id"], payload["reference"])
        return published
    except Exception as exc:
        record_job_failure(workflow, staging, job_id, owner, exc)
        return False
    finally:
        if getattr(workflow,'oss_episodes',False) and staging.is_dir():
            import shutil
            # Only remove the scratch directory created for this exact attempt.
            if staging.resolve().parent == workflow.output_root / '.staging' and staging.name.startswith(job_id[:16]+'-'):
                if (staging / 'FAILED.json').is_file():
                    # Retain every original diagnostic/log path referenced by the QC queue.
                    for segment_dir in staging.glob('segment_*'):
                        if segment_dir.is_dir() and not segment_dir.is_symlink():
                            shutil.rmtree(segment_dir)
                else:
                    shutil.rmtree(staging)
        stop_heartbeat.set()
        heartbeat.join(timeout=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--qc-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--shared-output", action="store_true",
                        help="publish Episode output with all-user read/write permissions")
    parser.add_argument("--export-date", default="", type=validate_export_date,
                        help="YYYYMMDD batch label; publish under task-type folders without changing capture timestamps")
    parser.add_argument("--converter", type=Path, default=PACKAGE / "converter" / "mcap_to_internnav.py")
    parser.add_argument("--poll-seconds", type=float, default=10)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.poll_seconds < 1:
        parser.error("poll-seconds must be at least 1")
    qc = QCStore(args.qc_root, args.root, args.cache)
    oss_episodes = OSS_PUBLICATION
    if oss_episodes and not args.export_date:
        raise ValueError('Dated Episode layout is required for OSS publication')
    workflow = QCWorkflow(qc, args.output_root, args.converter,
                          shared_output=args.shared_output and not oss_episodes, export_date=args.export_date)
    if oss_episodes:
        import tempfile
        sys.path.insert(0, str(PACKAGE / 'publication'))
        workflow.output_root = WORK / 'scratch'
        workflow.output_root.mkdir(parents=True, exist_ok=True)
        os.environ['TMPDIR'] = str(workflow.output_root)
        tempfile.tempdir = str(workflow.output_root)
        workflow.oss_episodes = True
    owner = str(os.getpid()) + "-" + uuid.uuid4().hex
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    with worker_lock(qc.root), ConversionHeartbeat(qc.root, args.poll_seconds) as health:
        while not stopping.is_set():
            try:
                health.update(phase='checking_storage', error=None)
                from qc_storage_health import ensure_output_writable
                ensure_output_writable(workflow.output_root)
            except OSError as exc:
                health.update(phase='waiting_for_storage', error=str(exc)[:1000])
                print(json.dumps({"event": "conversion_waiting_for_storage", "error": str(exc),
                                  "queue_preserved": True}), flush=True)
                if args.once:
                    return 1
                stopping.wait(max(30, args.poll_seconds))
                continue
            try:
                health.update(phase='claiming', current_session=None, current_job_id=None)
                job = claim_next_job(workflow, owner, stopping, health)
                if job:
                    health.update(phase='converting', current_session=job['session_id'], current_job_id=job['id'])
                    print(json.dumps({"event": "conversion_started", "job_id": job["id"], "session_id": job["session_id"]}), flush=True)
                    started = time.monotonic()
                    ok = run_job(workflow, job)
                    health.update(phase='idle', current_session=None, current_job_id=None)
                    print(json.dumps({"event": "conversion_finished", "job_id": job["id"], "published": ok,
                                      "elapsed_seconds": round(time.monotonic()-started, 3)}), flush=True)
            except Exception as exc:
                health.update(phase='error', error=f'{type(exc).__name__}: {exc}'[:1000])
                print(json.dumps({"event": "worker_error", "error": f"{type(exc).__name__}: {exc}"[:1000]}), flush=True)
            if args.once:
                return 0
            stopping.wait(args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
