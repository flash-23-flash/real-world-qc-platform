#!/usr/bin/env python3
"""Shared QC orchestration on loopback; expose only via qc_share_proxy.py.

Raw recordings are read-only. Existing QC documents remain in the same central
store. Full scans run serially in the background and survive service restarts.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
from qc_read_cache import SnapshotCache, accepts_gzip
from qc_catalog_snapshot import load as load_catalog_snapshot, save as save_catalog_snapshot
import json
from pathlib import Path
import os
import secrets
import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit
import uuid

from qc_dagger_display import dagger_display_metadata
from qc_pointnav_status import decorate as decorate_pointnav
from qc_scan import _fingerprint, scan_session
from verified_relocations import catalog_read_json, catalog_source_files, reject_reserved_source
from qc_store import QCConflict
from collection_idle import IdleStore, handle_request as handle_idle_request
from timeline_index import VERSION as INDEX_VERSION, cache_path, identity as file_identity, read_json, source_files
from timeline_server import Catalog, TimelineHTTPServer, TimelineHandler, chronological_key


def now():
    return datetime.now(timezone.utc).isoformat()


class TeamCatalog(Catalog):
    def __init__(self, *args, output_root, converter, shared_output=False, export_date="", **kwargs):
        super().__init__(*args, **kwargs)
        if self.qc is None:
            raise ValueError("A separate central QC store is required")
        self.idle_store = IdleStore(self.qc.root / "collection_idle.sqlite3")
        from qc_workflow import QCWorkflow
        self.workflow = QCWorkflow(self.qc, output_root, converter=converter,
                                   shared_output=shared_output, export_date=export_date)
        self.display_cache = SnapshotCache()
        self.catalog_cache = load_catalog_snapshot(self.qc.root, self.root)
        self.catalog_time = 0.0
        self.refresh_lock = threading.Lock()
        self.board_lock = threading.Lock()
        self.board_cache = None
        self.board_cache_time = 0.0
        self.board_generation = 0
        self.source_map_lock = threading.Lock()
        self.source_map_cache = None
        self.source_map_time = 0.0
        self.source_map_error = None

    def source_map(self):
        # Directory membership changes slowly; annotation bytes and source
        # confinement are still checked on every request below.
        with self.source_map_lock:
            if self.source_map_cache is None or time.monotonic()-self.source_map_time>30:
                try:
                    self.source_map_cache = self.sources.sessions()
                    self.source_map_error = None
                except Exception as exc:
                    # Discovery conflicts must invalidate cached routing too.
                    self.source_map_error = str(exc)
                    raise
                self.source_map_time = time.monotonic()
            return dict(self.source_map_cache)

    def verified_session(self, sid):
        """Resolve a uniquely proven source binding without scanning the fleet.

        Display metadata is deliberately insufficient: only the validated,
        administrator-owned full-content relocation ledger supplies a binding.
        Live resolver confinement and file identities remain authoritative.
        """
        from verified_relocations import entries, validate_session, file_identity as verified_file_identity
        matches = [entry for entry in entries().values() if entry["target"].name == sid]
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("ambiguous session ID in verified source bindings")
        entry = matches[0]
        # entries() already validated this exact reference against both roots.
        reference = "raw/" + "/".join(entry["target"].parts[-3:])
        selected = self.sources.resolve(reference, sid)
        if selected not in (entry["source"], entry["target"]):
            return None  # A different live source requires ordinary discovery.
        if self.sources.reference(selected) != reference:
            raise ValueError("verified source reference changed during resolution")
        if selected == entry["target"]:
            if validate_session(selected) != entry:
                raise ValueError("verified relocation changed during resolution")
        else:
            if hashlib.sha256((selected / "episode.json").read_bytes()).hexdigest() != entry["episode_sha256"]:
                raise ValueError("original episode metadata changed after verification")
            files = source_files(selected)  # Preserve closed-MCAP checks.
            identities = {item["path"]: item for item in
                          (verified_file_identity(path, selected) for path in files)}
            if set(identities) != set(entry["files"]):
                raise ValueError("original MCAP set changed after verification")
            for name, identity in identities.items():
                expected = entry["files"][name]
                if (identity["size"], identity["mtime_ns"]) != (expected["bytes"], expected["source_mtime_ns"]):
                    raise ValueError("original MCAP identity changed after verification")
        return selected

    def session(self, sid):
        reject_reserved_source(sid)
        # A durable QC reference is resolved and confined against live sources.
        # Opening a reviewed recording must not wait for the full fleet scan.
        source_ref = self.qc.document(sid, {}).get("document", {}).get("source_ref")
        if source_ref:
            return self.sources.resolve(source_ref, sid)
        from qc_region_stats import regional_reference
        imported_ref = regional_reference(sid)
        if imported_ref:
            return self.sources.resolve(imported_ref, sid)
        verified = self.verified_session(sid)
        if verified is not None:
            return verified
        # A catalog refresh must never hold up image/trajectory slots. Read
        # the last completely validated mapping without taking its scan lock;
        # only a cold/missing SID needs targeted discovery across all roots.
        if self.source_map_error is not None:
            raise ValueError("recording source discovery failed: " + self.source_map_error)
        known = self.source_map_cache
        path = known.get(sid) if known is not None else None
        if path is None:
            path = self.sources.locate(sid)
        if path is None:
            raise KeyError("unknown session ID in configured recording sources")
        reference = self.sources.reference(path)
        resolved = self.sources.resolve(reference, sid)
        if resolved != path:
            # A verified relocation can publish between catalog refreshes.
            # Resolve already applied the administrator source/verification policy.
            if self.source_map_lock.acquire(False):
                try:
                    if self.source_map_cache is not None:
                        self.source_map_cache[sid] = resolved
                finally:
                    self.source_map_lock.release()
            self.catalog_time = 0.0
        return resolved

    def invalidate_board(self):
        self.board_generation += 1
        self.board_cache_time = 0.0
        self.display_cache.invalidate()

    def board_snapshot(self):
        # Only display data is cached; eligibility writes still call _qualification.
        result = dict(self.display_cache.get('board',
            lambda: self.workflow.board(self.list_sessions()['sessions'])))
        metadata = self.catalog_cache or {}
        from qc_registered_robot_source import registered_robots
        result["registered_robots"] = registered_robots()
        result["catalog_metadata_updated_at"] = metadata.get("catalog_metadata_updated_at")
        result["catalog_refreshing"] = self.refresh_lock.locked() or metadata.get("catalog_refreshing", False)
        return result

    def analytics_snapshot(self, start, end, *, efficiency_start=None, efficiency_end=None):
        from qc_daily_stats import daily_efficiency_snapshot, date_range
        # Resolve default Beijing dates before caching so midnight advances the
        # independent daily-efficiency window without a manual refresh.
        efficiency_first, efficiency_last = date_range(efficiency_start, efficiency_end)
        def load():
            board = self.board_snapshot()
            result = self.workflow.analytics(board['assignments'], start_date=start, end_date=end)
            from qc_dashboard_stats import reviewer_daily
            result['reviewer_daily'] = reviewer_daily(self.qc)
            result['daily_efficiency'] = daily_efficiency_snapshot(
                self.qc, board['assignments'], self.idle_store,
                start_date=efficiency_first.isoformat(), end_date=efficiency_last.isoformat())
            result['links'] = {'workflow': '/api/qc/workflow', 'dashboard': '/qc_analytics.html'}
            return result
        result = self.display_cache.get(('analytics', str(start)[:10], str(end)[:10],
            efficiency_first.isoformat(), efficiency_last.isoformat()), load)
        result = decorate_pointnav(self.board_snapshot(), result)
        from qc_conversion_status import snapshot as conversion_snapshot
        result['navigation_conversion'] = conversion_snapshot()
        from qc_region_stats import summarize as summarize_region
        result = {**result, 'collection_regions': [summarize_region(result, self.board_snapshot())]}
        from qc_registered_robot_source import registered_robots
        result["registered_robots"] = registered_robots()
        return result

    def _refresh(self):
        try:
            result = self._lightweight_sessions()
            result["catalog_metadata_updated_at"] = now()
            result["catalog_refreshing"] = False
            try:
                save_catalog_snapshot(self.qc.root, self.root, result,
                    metadata_updated_at=result["catalog_metadata_updated_at"])
            except (OSError, ValueError):
                pass  # A display cache write must not discard a fresh catalog.
            self.catalog_cache = result
            self.catalog_time = time.monotonic()
        finally:
            self.refresh_lock.release()

    def _lightweight_sessions(self):
        """Catalog metadata must not cold-load every replay engine/message table.

        Completed timeline indexes are published by atomic rename and never
        edited in place. Reading their tiny metadata tables as immutable avoids
        CPFS SQLite lock traffic; only an opened recording needs engine.info().
        Source identities are still checked, so stale indexes are not 'ready'.
        """
        sessions = []
        download = read_json(self.root / "download_status.json")
        for sid, path in self.source_map().items():
            row = {"id": sid, "title": sid, "robot_id": path.parent.parent.name,
                   "started_at": None, "duration_s": None, "topics_count": None,
                   "message_count": None, "size_bytes": 0, "status": "not_indexed",
                   "local_verified": False, "cpfs_verified": False, "videos": []}
            try:
                episode = catalog_read_json(path / "episode.json", path)
                row.update(dagger_display_metadata(episode, sid))
                marker = catalog_read_json(path / "LOCAL_COPY_VERIFIED.json", path)
                remote = catalog_read_json(path / "MIGRATION_VERIFIED.json", path)
                # Catalog.videos only needs its resolved session; avoid another
                # full multi-root traversal for each of N rows in this snapshot.
                videos = Catalog.videos(SimpleNamespace(session=lambda _: path), sid)
                row.update(title=episode.get("instruction") or episode.get("instruction_text") or episode.get("task_description") or sid,
                           robot_id=episode.get("robot_id") or path.parent.parent.name,
                           started_at=episode.get("started_at") or episode.get("start_time"),
                           size_bytes=sum(p.stat().st_size for p in (path / "raw/bag").glob("*.mcap")),
                           local_verified=marker.get("all_file_sha256_verified") is True,
                           cpfs_verified=remote.get("status") == "verified", videos=videos)
                if sid.startswith("shijiazhuang_"):
                    row["title"] = "石家庄 · " + row["title"]
                if download.get("run_id") == sid:
                    row.update(completed_bytes=download.get("completed_bytes"), total_bytes=download.get("total_bytes"))
                if not row["size_bytes"]:
                    row["status"] = "video_only" if any(path.rglob("*.mp4")) else "raw_unavailable"
                    if (download.get("run_id") == sid and not row["local_verified"]
                            and download.get("event") in {"downloading", "verifying_local_file"}):
                        row["status"] = "copying"
                index = cache_path(self.sources.cache_for(path, self.cache), path)
                if index.is_file():
                    with closing(sqlite3.connect(index.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)) as db:
                        meta = {key: json.loads(raw) for key, raw in db.execute("SELECT key,value FROM meta")}
                        topics = db.execute("SELECT count(*) FROM topics").fetchone()[0]
                    if meta.get("version") != INDEX_VERSION or not meta.get("complete"):
                        raise ValueError("index incomplete or incompatible")
                    if meta.get("identity") != file_identity(catalog_source_files(path), path):
                        raise ValueError("source identity changed; rebuild index")
                    row.update(status="ready", topics_count=topics, message_count=meta["message_count"],
                               duration_s=max(0.0, (meta["end_ns"] - meta["time_zero_ns"]) / 1e9))
                if self.annotations:
                    annotation = self.annotations.latest(sid)
                    row["human_annotation"] = {key: annotation[key] for key in ("version", "status", "instruction_text", "updated_at")} if annotation else None
                report = self.qc.report(sid)
                row["qc_status"] = report.get("overall_status") if report else None
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                row.update(status="error", error=f"{type(exc).__name__}: {exc}"[:300])
            sessions.append(row)
        for sid,item in self.sources.unavailable.items():
            prior=dict(item.get('catalog_row') or {})
            prior.update(id=sid,status='error',error=str(item.get('reason','Recording metadata unavailable')))
            sessions.append(prior)
        return {"sessions": sorted(sessions, key=chronological_key, reverse=True),
                "read_only": True, "annotations_enabled": self.annotations is not None,
                "qc_enabled": True, "root": str(self.root),
                "storage_mode": "cpfs" if str(self.root).startswith("/mnt/cpfs/") else "local",
                "download": download}

    def list_sessions(self):
        return self.display_cache.get("sessions", self._display_sessions)

    def _display_sessions(self):
        # One CPFS scan per minute, not one full scan for each colleague/poll.
        # QC document/report/conversion states are read fresh by workflow.board.
        if self.catalog_cache is None:
            with self.refresh_lock:
                if self.catalog_cache is None:
                    self.catalog_cache = self._lightweight_sessions()
                    self.catalog_cache["catalog_metadata_updated_at"] = now()
                    self.catalog_cache["catalog_refreshing"] = False
                    try:
                        save_catalog_snapshot(self.qc.root, self.root, self.catalog_cache,
                            metadata_updated_at=self.catalog_cache["catalog_metadata_updated_at"])
                    except (OSError, ValueError):
                        pass
                    self.catalog_time = time.monotonic()
        elif time.monotonic() - self.catalog_time > 60 and self.refresh_lock.acquire(False):
            threading.Thread(target=self._refresh, daemon=True).start()
        from qc_dashboard_stats import latest_snapshot, empty_document
        docs, _ = latest_snapshot(self.qc)
        from qc_region_stats import merge_imported
        display_rows = merge_imported(self.catalog_cache["sessions"])
        return {**self.catalog_cache, "sessions": [self.workflow.display_record(row, docs.get(row["id"], empty_document(row["id"])))
                for row in display_rows]}

    def workflow_reference(self, sid):
        reference = self.annotation_reference(sid)
        rows = (self.catalog_cache or self.list_sessions())["sessions"]
        row = next((r for r in rows if r["id"] == sid), {})
        reference["duration_s"] = row.get("duration_s")
        return reference

    def reconcile(self, sid):
        return self.workflow.reconcile(sid, self.workflow_reference(sid))


class ScanQueue:
    """Durable, bounded one-at-a-time scans; no long-running HTTP request."""
    def __init__(self, catalog):
        self.catalog = catalog
        self.path = catalog.qc.root / "scan_jobs.sqlite3"
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qc-scan")
        with closing(self.connect()) as c, c:
            c.execute("CREATE TABLE IF NOT EXISTS scans (session_id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, body TEXT NOT NULL)")
            rows = c.execute("SELECT session_id,body FROM scans").fetchall()
            pending = []
            for sid, raw in rows:
                job = json.loads(raw)
                if job["status"] in {"queued", "running"}:
                    job.update(status="queued", recovered_at=now())
                    c.execute("UPDATE scans SET body=? WHERE session_id=?", (json.dumps(job), sid))
                    pending.append(job)
        for job in pending:
            self.executor.submit(self.run, job)

    def connect(self):
        con = sqlite3.connect(self.path, timeout=15)
        con.execute("PRAGMA synchronous=FULL")
        return con

    def get(self, sid):
        with closing(self.connect()) as c:
            row = c.execute("SELECT body FROM scans WHERE session_id=?", (sid,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, job):
        with closing(self.connect()) as c, c:
            c.execute("INSERT OR REPLACE INTO scans VALUES (?,?)", (job["session_id"], json.dumps(job)))

    @staticmethod
    def completed_full_report(report, identity):
        """A failed check is a completed scan too, not a reason to loop forever."""
        return bool(report and report.get("mode") == "full"
                    and report.get("overall_status") in {"pass", "fail", "needs_review", "warning"}
                    and all(report.get(key) == value for key, value in identity.items()))

    def source_identity(self, sid, *, session=None):
        """Inspect closed sources only; never enqueue still-transferring bags."""
        session = session if session is not None else self.catalog.session(sid)
        raw = (session / "episode.json").read_bytes()
        episode = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(episode, dict):
            raise ValueError("episode metadata is not an object")
        if episode.get("recording_status") not in {None, "completed", "done", "stopped", "failed", "error"}:
            raise ValueError("recording is not closed")
        # source_files checks confinement AND MCAP header/footer magic.  Merely
        # finding an old timeline index does not mean a new copy is complete.
        files = source_files(session)
        return {"source_fingerprint": _fingerprint(files, session),
                "source_episode_sha256": hashlib.sha256(raw).hexdigest()}

    def submit(self, sid, mode, *, automatic=False, _session=None):
        if automatic and _session is not None:
            # Private batch shortcut: revalidate the selected source reference,
            # never accept a path from HTTP or weaken symlink confinement.
            ref = self.catalog.sources.reference(_session)
            session = self.catalog.sources.resolve(ref, sid)
            if session != _session:
                raise ValueError("recording source changed during discovery")
        else:
            session = self.catalog.session(sid)  # IDs are looked up, not joined.
        with self.lock:
            current = self.get(sid)
            if current and current["status"] in {"queued", "running"}:
                return current
            previous = self.catalog.qc.report(sid)
            identity = self.source_identity(sid, session=session) if automatic else None
            if automatic:
                if self.completed_full_report(previous, identity):
                    return None
                # Infrastructure exceptions are durable too. Retry explicitly
                # or when source bytes/metadata change; do not hammer CPFS or
                # repeatedly replace colleagues' report revisions every minute.
                if (current and current.get("mode") == "full"
                        and current.get("status") == "failed"
                        and current.get("source_identity") == identity):
                    return current
            job = {"id": uuid.uuid4().hex, "session_id": sid, "mode": mode,
                   "status": "queued", "requested_at": now()}
            if automatic:
                job.update(automatic=True, trigger="automatic", source_identity=identity,
                           previous_report_revision=previous.get("report_revision") if previous else None)
            with closing(self.connect()) as c, c:
                c.execute("INSERT INTO history(session_id,body) VALUES (?,?)", (sid, json.dumps({"previous_job": current, "previous_report": previous})))
            # A new scan invalidates a prior pass immediately; preserve its
            # historical report above. Never export against an old approval.
            running_report = self.catalog.qc.save_report(sid, {"mode": mode, "overall_status": "running",
                                            "status": "running", "created_at": now(),
                                            "scan_job_id": job["id"], "checks": [], "manual_checks": []})
            job["running_report_revision"] = running_report["report_revision"]
            self.put(job)
            try:
                self.catalog.reconcile(sid)
            except Exception as exc:
                print(f"Reconcile pending for queued scan {sid}: {type(exc).__name__}", flush=True)
            finally:
                self.executor.submit(self.run, job)
            return job

    def enqueue_missing_full_scans(self, rows):
        """One catalog-sync pass, with independent failures for each source."""
        result = {"queued": 0, "skipped": 0, "unavailable": []}
        # Resolve N sources once, not twice per row (which made discovery O(N²)
        # on CPFS). Execution still resolves the live source again before scan.
        source_map = self.catalog.sources.sessions()
        for row in rows:
            if row.get("status") != "ready":
                result["skipped"] += 1
                continue
            sid = row["id"]
            try:
                before = self.get(sid)
                job = self.submit(sid, "full", automatic=True, _session=source_map[sid])
                if job and (not before or before["id"] != job["id"]):
                    result["queued"] += 1
                else:
                    result["skipped"] += 1
            except (OSError, ValueError, KeyError) as exc:
                # Mounted robots can be transferring/unavailable independently.
                # Do not mark data bad or touch a previous report on an I/O error.
                result["unavailable"].append({"session_id": sid, "error": f"{type(exc).__name__}: {exc}"[:500]})
        return result

    def run(self, job):
        sid = job["session_id"]
        try:
            job.update(status="running", started_at=now())
            self.put(job)
            session, cache = self.catalog.session(sid), self.catalog.cache_for(sid)
            report = scan_session(session, cache,
                                  job["mode"], self.catalog.qc.profile())
            report["scan_job_id"] = job["id"]
            saved_report = self.catalog.qc.save_report(sid, report)
            job.update(status="succeeded", completed_at=now(),
                       report_revision=saved_report["report_revision"])
        except Exception as exc:
            job.update(status="failed", completed_at=now(), error=f"{type(exc).__name__}: {exc}"[:1000])
            # A crashed scanner is not an automatic QC result and cannot be
            # manually accepted as a completed scan. Expose it instead of
            # leaving the report permanently saying 'running'.
            self.catalog.qc.save_report(sid, {"mode": job["mode"], "overall_status": "error",
                "status": "error", "created_at": now(), "scan_job_id": job["id"],
                "scan_error": job["error"], "checks": [{"name": "scan_execution", "status": "fail",
                "message": job["error"]}], "manual_checks": [], **job.get("source_identity", {})})
        finally:
            self.put(job)
            try:
                self.catalog.reconcile(sid)
            except Exception as exc:
                print(f"Reconcile pending for {sid}: {type(exc).__name__}", flush=True)
        if job["status"] == "succeeded" and job["mode"] == "full" and report.get("overall_status") in {"pass", "needs_review", "warning"}:
            from trajectory_warmup import schedule
            schedule(session, cache)


class AutomaticFullScans:
    """Periodic, page-independent discovery; durable work stays in ScanQueue."""
    def __init__(self, catalog, scans, interval=60):
        self.catalog, self.scans = catalog, scans
        self.interval = max(1.0, float(interval))
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, name="qc-auto-discovery", daemon=True)
        self.last_result = None
        self.last_error = None

    def status(self):
        return {"enabled": self.thread.is_alive() and not self.stopped.is_set(),
                "interval_seconds": self.interval, "last_result": self.last_result,
                "last_error": self.last_error}

    def once(self):
        rows = self.catalog.list_sessions()["sessions"]
        self.last_result = dict(self.scans.enqueue_missing_full_scans(rows), checked_at=now())
        self.last_error = None
        return self.last_result

    def run(self):
        while not self.stopped.is_set():
            try:
                self.once()
            except Exception as exc:
                # A catalog outage must not kill future discovery or invalidate
                # existing reviews. Retry on the next bounded interval.
                print(f"Automatic QC discovery pending: {type(exc).__name__}: {exc}", flush=True)
                self.last_error = {"checked_at": now(), "error": f"{type(exc).__name__}: {exc}"[:500]}
            self.stopped.wait(self.interval)

    def close(self):
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)


class TeamHandler(TimelineHandler):
    def send_json(self, value, status=200):
        # Existing document/review POST handlers remain authoritative and retain
        # their CSRF token, version-conflict and raw-data confinement checks.
        parts = unquote(urlsplit(getattr(self, "path", "")).path).strip("/").split("/")
        if (getattr(self, "command", "") == "POST" and status < 300 and isinstance(value, dict)
                and len(parts) == 5 and parts[:2] == ["api", "timeline"]
                and parts[3] == "qc" and parts[4] in {"document", "report"}):
            try:
                value = dict(value, workflow=self.server.catalog.reconcile(parts[2]))
            except Exception as exc:
                value = dict(value, workflow={"status": "pending", "reason": "Saved; worker will reconcile", "error": type(exc).__name__})
        if getattr(self, 'command', '') == 'POST' and status < 300:
            self.server.catalog.invalidate_board()
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(raw) >= 4096 and accepts_gzip(self.headers.get('Accept-Encoding')):
            raw = gzip.compress(raw, compresslevel=3)
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            if self.command != 'HEAD': self.wfile.write(raw)
        else:
            self.send_bytes(raw, 'application/json; charset=utf-8', status)

    def do_GET(self):
        if handle_idle_request(self, "GET"):
            return
        path = unquote(urlsplit(self.path).path)
        if path.startswith("/api/qc/"):
            if not self.trusted_host():
                self.send_json({"error": "localhost Host required"}, 403)
                return
            try:
                catalog = self.server.catalog
                if path == "/api/qc/scans":
                    self.send_json({"automatic_full_scans": self.server.automatic_scans.status(),
                                    "raw_read_only": True})
                    return
                if path == "/api/qc/workflow":
                    board = decorate_pointnav(catalog.board_snapshot())
                    board.update(links={"replay_url": os.environ.get("VLN_QC_REPLAY_URL", "/")}, updated_at=now())
                    self.send_json(board)
                    return
                if path == "/api/qc/analytics" or path.startswith("/api/qc/analytics?"):
                    # The dashboard consumes the same board snapshot as the
                    # task list; date filters are applied to recording dates
                    # by QCWorkflow.analytics (never upload/conversion time).
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    start = query.get("start", [""])[0]
                    end = query.get("end", [""])[0]
                    efficiency_start = query.get("efficiency_start", [""])[0]
                    efficiency_end = query.get("efficiency_end", [""])[0]
                    if any(len(query.get(key, [])) > 1 for key in
                           ("start", "end", "efficiency_start", "efficiency_end")):
                        self.send_json({"error": "日期参数不能重复"}, 400)
                        return
                    try:
                        result = catalog.analytics_snapshot(start, end,
                            efficiency_start=efficiency_start, efficiency_end=efficiency_end)
                    except ValueError as exc:
                        self.send_json({"error": str(exc)}, 400)
                        return
                    self.send_json(result)
                    return
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[:3] == ["api", "qc", "scans"]:
                    catalog.session(parts[3])
                    self.send_json({"job": self.server.scans.get(parts[3]), "report": catalog.qc.report(parts[3])})
                    return
                self.send_json({"error": "unknown workflow endpoint"}, 404)
            except KeyError as exc:
                self.send_json({"error": str(exc)}, 404)
            except Exception as exc:
                self.send_json({"error": f"{type(exc).__name__}: {exc}"[:500]}, 500)
            return
        if path in {"/qc_collaboration.js", "/qc_collaboration.css", "/objectnav_categories.json"}:
            if not self.trusted_host():
                self.send_json({"error": "localhost Host required"}, 403)
                return
            file = self.server.catalog.static / path.lstrip("/")
            try:
                content_type = {".js": "application/javascript", ".css": "text/css", ".json": "application/json"}[file.suffix]
                self.send_bytes(file.read_bytes(), content_type + "; charset=utf-8")
            except FileNotFoundError:
                self.send_json({"error": "asset unavailable"}, 404)
            return
        super().do_GET()

    def do_POST(self):
        if handle_idle_request(self, "POST"):
            return
        parts = unquote(urlsplit(self.path).path).strip("/").split("/")
        if not (len(parts) == 5 and parts[:2] == ["api", "timeline"] and parts[3] == "qc"
                and parts[4] in {"scan", "complete", "reject", "document", "report"}):
            super().do_POST()
            return
        self.close_connection = True
        try:
            if not self.trusted_host():
                self.send_json({"error": "localhost Host required"}, 403)
                return
            if (self.headers.get_all("Origin", []) != ["http://" + self.headers["Host"]]
                    or self.headers.get("Sec-Fetch-Site", "same-origin") not in {"same-origin", "none"}
                    or self.headers.get_all("X-Annotation-Token", []) != [self.server.annotation_token]):
                self.send_json({"error": "Same-origin request and token required"}, 403)
                return
            if self.headers.get_content_type() != "application/json":
                self.send_json({"error": "application/json required"}, 415)
                return
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not lengths[0].isdigit() or self.headers.get("Transfer-Encoding"):
                self.send_json({"error": "single Content-Length required"}, 411)
                return
            length = int(lengths[0])
            if not 0 < length <= 512 * 1024:
                self.send_json({"error": "body too large"}, 413)
                return
            self.connection.settimeout(10)
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete body")
            body = json.loads(raw)
            if parts[4] in {"document", "report"}:
                catalog = self.server.catalog
                catalog.session(parts[2])
                if not isinstance(body, dict):
                    raise ValueError("提交内容必须为 JSON 对象")
                upgrade_message = "请刷新页面，使用“确认人工复核并转换”统一提交"
                if parts[4] == "report":
                    if body.get("approved") is True:
                        raise ValueError(upgrade_message)
                    report = catalog.qc.review_report(parts[2], body)
                    self.send_json({"report": report, "raw_read_only": True})
                    return
                document = body.get("document", body)
                if not isinstance(document, dict):
                    raise ValueError("标注文档必须为 JSON 对象")
                if document.get("status") == "approved":
                    raise ValueError(upgrade_message)
                document = dict(document)
                if "expected_version" in body:
                    document["expected_version"] = body["expected_version"]
                reference = catalog.annotation_reference(parts[2])
                record = catalog.qc.save_document(parts[2], document, reference)
                catalog.invalidate_board()
                self.send_json({"document": record, "version": record["version"], "raw_read_only": True})
                return
            if parts[4] in {"complete", "reject"}:
                catalog = self.server.catalog
                catalog.session(parts[2])
                # Serialize completion with new scan submission. A scanner
                # already running is rejected by the qualification gate.
                with self.server.scans.lock:
                    reference = catalog.workflow_reference(parts[2])
                    action = catalog.workflow.reject if parts[4] == "reject" else catalog.workflow.complete
                    result = action(parts[2], body, reference)
                catalog.invalidate_board()
                self.send_json(result)
                return
            if not isinstance(body, dict) or body.get("mode", "sampled") not in {"sampled", "full"}:
                raise ValueError("mode must be sampled or full")
            job = self.server.scans.submit(parts[2], body.get("mode", "sampled"))
            self.send_json({"job": job, "raw_read_only": True}, 202)
        except QCConflict as exc:
            self.send_json({"error": "标注或检查报告已被更新，请先刷新核对后重新提交", "current": exc.current}, 409)
        except KeyError as exc:
            self.send_json({"error": str(exc)}, 404)
        except (ValueError, TypeError, UnicodeError) as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": f"{type(exc).__name__}: {exc}"[:500]}, 500)


class TeamServer(TimelineHTTPServer):
    def __init__(self, addr, catalog, *, auto_full_scan=True, auto_scan_interval=60):
        super().__init__(addr, catalog, entry="qc.html")
        self.RequestHandlerClass = TeamHandler
        self.scans = ScanQueue(catalog)
        from qc_region_stats import start_regional_scans
        self.regional_scan_stop = start_regional_scans(catalog, self.scans)
        self.automatic_scans = AutomaticFullScans(catalog, self.scans, auto_scan_interval)
        if auto_full_scan:
            self.automatic_scans.thread.start()

    def server_close(self):
        if hasattr(self, "regional_scan_stop"):
            self.regional_scan_stop.set()
        if not hasattr(self, "automatic_scans"):
            return super().server_close()
        self.automatic_scans.close()
        self.scans.executor.shutdown(wait=False)
        super().server_close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", required=True, type=Path)
    p.add_argument("--cache", required=True, type=Path)
    p.add_argument("--qc-root", required=True, type=Path)
    p.add_argument("--annotations-root", required=True, type=Path)
    p.add_argument("--output-root", required=True, type=Path)
    p.add_argument("--shared-output", action="store_true",
                   help="Publish Episode files with all-user read/write permissions")
    p.add_argument("--converter", required=True, type=Path)
    p.add_argument("--export-date", default="", help="YYYYMMDD batch label for task-grouped output; capture timestamps stay unchanged")
    p.add_argument("--static", type=Path, default=Path(__file__).resolve().parents[1] / "web")
    p.add_argument("--port", type=int, default=8096)
    p.add_argument("--no-auto-full-scan", action="store_true", help="Disable background full-QC discovery (administrative diagnostic use)")
    p.add_argument("--auto-scan-interval", type=float, default=60, help="Seconds between background full-QC discovery passes")
    args = p.parse_args()
    catalog = TeamCatalog(args.root, args.cache, args.static, args.annotations_root, args.qc_root,
                          output_root=args.output_root, converter=args.converter,
                          shared_output=args.shared_output, export_date=args.export_date)
    with TeamServer(("127.0.0.1", args.port), catalog, auto_full_scan=not args.no_auto_full_scan,
                    auto_scan_interval=args.auto_scan_interval) as server:
        print(f"QC team server: http://127.0.0.1:{args.port}/", flush=True)
        threading.Thread(target=catalog.list_sessions, daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
