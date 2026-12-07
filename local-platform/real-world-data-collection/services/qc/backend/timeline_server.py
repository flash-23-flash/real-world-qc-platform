#!/usr/bin/env python3

"""Local multimodal MCAP replay with optional, separate human annotations.



python timeline_server.py --root D:/vln-recordings --cache D:/vln-recordings/.timeline-cache --port 8091

Only binds 127.0.0.1. Raw data always stays read-only. --annotations-root enables

versioned human instructions outside raw data/cache. No robot/ROS commands.

Build indexes separately with timeline_index.py after transfer verification.

"""

from __future__ import annotations



import argparse

from collections import OrderedDict

from datetime import datetime, timezone

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import json

import hashlib

import mimetypes

from pathlib import Path

import secrets

import threading

from urllib.parse import parse_qs, unquote, urlsplit

import os

import re



STREAM_CHUNK_SIZE = 1024 * 1024



from timeline_index import Timeline, cache_path, confined, read_json, session_paths
from verified_relocations import catalog_read_json, catalog_file_exists, reject_reserved_source

from timeline_annotations import AnnotationConflict, AnnotationStore, MAX_BODY_BYTES

from qc_store import QCConflict, QCStore

from qc_scan import scan_session

from recording_sources import RecordingSources





def chronological_key(row):

    """Order by episode time, not run-name prefix; unknown timestamps go last."""

    value = row.get("started_at")

    try:

        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))

        if stamp.tzinfo is None:

            stamp = stamp.replace(tzinfo=timezone.utc)

        return (stamp.timestamp(), row["id"])

    except (TypeError, ValueError, OverflowError):

        return (float("-inf"), row["id"])





class Catalog:

    def __init__(self, root: Path, cache: Path, static: Path, annotations_root: Path | None = None,

                 qc_root: Path | None = None):

        self.root, self.cache, self.static = root.resolve(), cache.resolve(), static.resolve()

        self.sources = RecordingSources(self.root)

        for writable in (annotations_root, qc_root):

            if writable is not None:

                self.sources.require_separate(writable)

        self.annotations = AnnotationStore(annotations_root, self.root, self.cache) if annotations_root else None

        self.qc = QCStore(qc_root, self.root, self.cache, sources=self.sources) if qc_root else None

        self.engines = OrderedDict()

        self.lock = threading.RLock()

        self.engine_load_locks = {}



    def session(self, sid):
        reject_reserved_source(sid)
        # The targeted resolver preserves confinement and duplicate checks.
        # A single replay must not wait for a full fleet directory scan.
        session = self.sources.locate(sid)
        if session is None:
            raise KeyError("unknown session ID")
        return session

    def cache_for(self, sid):

        return self.sources.cache_for(self.session(sid), self.cache)



    def annotation_reference(self, sid):

        session = self.session(sid)

        episode_file = confined(session / "episode.json", session)

        raw = episode_file.read_bytes()

        episode = json.loads(raw.decode("utf-8-sig"))

        return {"episode_id": episode.get("episode_id") or episode.get("task_id") or sid,

                "run_id": sid, "robot_id": episode.get("robot_id") or session.parent.parent.name,

                "source_ref": self.sources.reference(session),

                "source_episode_sha256": hashlib.sha256(raw).hexdigest(),

                "original_instruction": episode.get("instruction") or episode.get("instruction_text") or episode.get("task_description") or ""}



    def annotation(self, sid):

        reference = self.annotation_reference(sid)

        current = self.annotations.latest(sid) if self.annotations else None

        return {"enabled": self.annotations is not None, "raw_read_only": True,

                "reference": reference, "annotation": current, "version": current["version"] if current else 0}



    def qc_document(self, sid):

        if not self.qc:

            raise PermissionError("QC disabled; start with --qc-root")

        return self.qc.document(sid, self.annotation_reference(sid))



    def qc_report(self, sid):

        if not self.qc:

            raise PermissionError("QC disabled; start with --qc-root")

        self.session(sid)

        return self.qc.report(sid)



    def qc_history(self, sid):

        if not self.qc:

            raise PermissionError("QC disabled; start with --qc-root")

        self.session(sid)

        return self.qc.history(sid)



    def videos(self, sid):

        """Return only existing, confined video files known to this session.



        Finalized playback metadata is preferred.  The legacy smoke pipeline

        predates that metadata and has one deliberately supported conventional

        export, ``derived/head_rgb.mp4``.  Callers receive relative paths which

        are later checked against this inventory before any bytes are opened.

        """

        session = self.session(sid)

        candidates = []

        legacy_fallback_allowed = True

        for name in ("derived/playback.json", "derived/multimodal.json"):

            data = catalog_read_json(session / name, session)

            if isinstance(data, dict) and data.get("status") not in (None, "ready"):

                legacy_fallback_allowed = False

                continue

            rows = data.get("videos", []) if isinstance(data, dict) else []

            if isinstance(rows, list):

                for row in rows:

                    if isinstance(row, dict) and isinstance(row.get("path"), str):

                        candidates.append((row["path"], row.get("label") or row.get("stream") or row["path"]))

        # Names emitted by the legacy exporter (the *_web variant is an

        # optional browser-compatible remux when the camera stream needs it).

        if legacy_fallback_allowed:

            candidates.extend((("derived/head_rgb_web.mp4", "Head RGB (browser copy)"),

                               ("derived/head_rgb.mp4", "Head RGB")))

        out, seen = [], set()

        for relative, label in candidates:

            # Video names are metadata, never arbitrary request paths.  Keep

            # the extension allowlist and confinement check defense in depth.

            if "\x00" in relative or not re.search(r"\.(?:mp4|webm|mov|m4v|ogv)$", relative, re.I):

                continue

            try:

                if not catalog_file_exists(session / relative, session):
                    continue
                path = confined(session / relative, session)

                if path in seen:

                    continue

                seen.add(path)

                out.append({"path": path.relative_to(session).as_posix(), "label": str(label),

                            "size_bytes": path.stat().st_size,

                            "content_type": mimetypes.guess_type(str(path))[0] or "application/octet-stream"})

            except (OSError, ValueError):

                continue

        return out



    def video(self, sid, relative):

        """Resolve a video only when it is in the session's known inventory."""

        normalized = unquote(str(relative or ""))

        for item in self.videos(sid):

            if item["path"] == normalized:

                return confined(self.session(sid) / normalized, self.session(sid))

        raise KeyError("unknown video file")



    def engine(self, sid):
        # Resolve before consulting the LRU: a verified migration can change
        # the physical path while preserving this session's logical identity.
        session = self.session(sid)
        with self.lock:
            cached = self.engines.get(sid)
            if cached is not None and cached.session == session and cached.index_revision == cached._index_revision():
                self.engines.move_to_end(sid)
                return cached
            self.engines.pop(sid, None)
            load_lock = self.engine_load_locks.setdefault(sid, threading.Lock())
        with load_lock:
            session = self.session(sid)
            with self.lock:
                cached = self.engines.get(sid)
                if cached is not None and cached.session == session and cached.index_revision == cached._index_revision():
                    self.engines.move_to_end(sid)
                    return cached
                self.engines.pop(sid, None)
            index = cache_path(self.sources.cache_for(session, self.cache), session)
            if not index.is_file():
                raise FileNotFoundError("recording is transferring or not indexed yet")
            engine = Timeline(session, index)
            with self.lock:
                while len(self.engines) >= 8:
                    self.engines.popitem(last=False)
                self.engines[sid] = engine
            return engine

    def list_sessions(self):

        sessions = []

        download = read_json(self.root / "download_status.json")

        for sid, path in self.sources.sessions().items():

            episode = read_json(path / "episode.json")

            marker = read_json(path / "LOCAL_COPY_VERIFIED.json")

            remote_marker = read_json(path / "MIGRATION_VERIFIED.json")

            row = {"id": sid, "title": episode.get("instruction") or episode.get("instruction_text") or episode.get("task_description") or sid,

                   "robot_id": episode.get("robot_id") or path.parent.parent.name,

                   "started_at": episode.get("started_at") or episode.get("start_time"),

                   "duration_s": None, "topics_count": None, "message_count": None,

                   "size_bytes": sum(p.stat().st_size for p in (path / "raw" / "bag").glob("*.mcap")),

                   "status": "not_indexed", "local_verified": marker.get("all_file_sha256_verified") is True,

                   "cpfs_verified": remote_marker.get("status") == "verified",

                   "videos": self.videos(sid)}

            if download.get("run_id") == sid:

                row.update(completed_bytes=download.get("completed_bytes"), total_bytes=download.get("total_bytes"))

            if not row["size_bytes"]:

                # Legacy video-only smoke tests have no bag to download or

                # index. Do not present their permanent format limitation as

                # a still-active transfer.

                row["status"] = "video_only" if any(path.rglob("*.mp4")) else "raw_unavailable"

                if (download.get("run_id") == sid and not row["local_verified"]

                        and download.get("event") in {"downloading", "verifying_local_file"}):

                    row["status"] = "copying"

            if cache_path(self.sources.cache_for(path, self.cache), path).is_file():

                try:

                    info = self.engine(sid).info()

                    row.update(status="ready", duration_s=info["duration_s"], topics_count=len(info["topics"]), message_count=info["message_count"])

                except Exception as exc:

                    row.update(status="error", error=str(exc)[:300])

            if self.annotations:

                annotation = self.annotations.latest(sid)

                row["human_annotation"] = {key: annotation[key] for key in ("version", "status", "instruction_text", "updated_at")} if annotation else None

            if self.qc:

                report = self.qc.report(sid)

                row["qc_status"] = report.get("overall_status") if report else None

            sessions.append(row)

        return {"sessions": sorted(sessions, key=chronological_key, reverse=True),

                "read_only": True, "annotations_enabled": self.annotations is not None,

                "qc_enabled": self.qc is not None, "root": str(self.root),

                "storage_mode": "cpfs" if str(self.root).startswith("/mnt/cpfs/") else "local",

                "download": download}





class TimelineHTTPServer(ThreadingHTTPServer):

    daemon_threads = True



    def __init__(self, addr, catalog, entry="timeline.html"):

        if addr[0] != "127.0.0.1":

            raise ValueError("Timeline must bind to 127.0.0.1; use an authenticated SSH tunnel")

        if entry not in {"timeline.html", "qc.html", "data.html"}:

            raise ValueError("unknown platform entry")

        if entry == "data.html" and (catalog.annotations is not None or catalog.qc is not None):

            raise ValueError("Data replay must not enable annotation or QC writes")

        self.entry = entry

        self.catalog = catalog

        self.annotation_token = secrets.token_urlsafe(32)

        # Bound simultaneous decoder work; static responses remain cheap.

        self.preview_slots = threading.BoundedSemaphore(3)
        self.trajectory_slots = threading.BoundedSemaphore(2)
        self.metadata_slots = threading.BoundedSemaphore(4)

        super().__init__(addr, TimelineHandler)





class TimelineHandler(BaseHTTPRequestHandler):

    server_version = "VLNReadonlyTimeline/1"



    def send_bytes(self, body, typ, status=200, cache="no-store"):

        self.send_response(status)

        self.send_header("Content-Type", typ)

        self.send_header("Content-Length", str(len(body)))

        self.send_header("Cache-Control", cache)

        self.send_header("X-Content-Type-Options", "nosniff")

        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")

        self.end_headers()

        if self.command != "HEAD":

            self.wfile.write(body)



    def send_json(self, value, status=200):

        self.send_bytes(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"), "application/json; charset=utf-8", status)



    def do_HEAD(self):

        self.do_GET()



    def trusted_host(self):

        hosts = self.headers.get_all("Host", [])

        if len(hosts) != 1:

            return False

        try:

            value = urlsplit("http://" + hosts[0])

            return value.hostname in {"127.0.0.1", "localhost"} and not value.username and not value.password and not value.path and value.port is not None

        except ValueError:

            return False



    def do_GET(self):

        try:

            # Restrict Host against DNS rebinding into a user's local MCAP API.

            if not self.trusted_host():

                self.send_json({"error": "localhost Host required"}, 403)

                return

            parsed = urlsplit(self.path)

            path = unquote(parsed.path)

            query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=40)

            one = lambda key, default=None: query.get(key, [default])[0]

            catalog = self.server.catalog

            if path == "/api/timeline/sessions":

                self.send_json(catalog.list_sessions())

                return

            if path == "/api/timeline/health":

                self.send_json({"ok": True, "read_only": True, "annotations_enabled": catalog.annotations is not None,

                                "qc_enabled": catalog.qc is not None, "entry": self.server.entry,

                                "root": str(catalog.root), "download": read_json(catalog.root / "download_status.json")})

                return

            if path.startswith("/api/timeline/qc/versions/"):

                if not catalog.qc:

                    raise PermissionError("QC disabled; start with --qc-root")

                version_id = path.rsplit("/", 1)[-1]

                self.send_json({"version": catalog.qc.version(version_id), "raw_read_only": True})

                return

            if path == "/api/timeline/qc/versions":

                if not catalog.qc:

                    raise PermissionError("QC disabled; start with --qc-root")

                self.send_json({"versions": catalog.qc.versions(), "raw_read_only": True})

                return

            if path == "/api/timeline/qc/profile":

                if not catalog.qc:

                    raise PermissionError("QC disabled; start with --qc-root")

                self.send_json({"profile": catalog.qc.profile(), "raw_read_only": True})

                return

            if path == "/api/timeline/annotations/export":

                if not catalog.annotations:

                    self.send_json({"error": "Annotations disabled; start with --annotations-root"}, 403)

                    return

                selection = one("status", "approved")

                if selection not in {"approved", "all"}:

                    raise ValueError("status must be approved or all")

                # Only export recordings still addressable by this catalog.

                sessions = catalog.sources.sessions()

                rows = [r for r in catalog.annotations.export_rows(approved_only=selection == "approved")

                        if r["session_id"] in sessions and r["source_ref"] == catalog.sources.reference(sessions[r["session_id"]])]

                body = "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows).encode("utf-8")

                self.send_bytes(body, "application/x-ndjson; charset=utf-8")

                return

            parts = path.strip("/").split("/")

            # QC endpoints are intentionally separate from the legacy whole-

            # recording annotation API.  They only touch the sidecar store.

            if parts[:2] == ["api", "timeline"] and len(parts) >= 4 and parts[3] == "qc":

                if not catalog.qc:

                    raise PermissionError("QC disabled; start with --qc-root")

                sid = parts[2]

                action = parts[4] if len(parts) >= 5 else "document"

                if action == "document":

                    value = catalog.qc_document(sid)

                    value["csrf_token"] = self.server.annotation_token

                    self.send_json(value)

                    return

                if action == "report":

                    self.send_json({"report": catalog.qc_report(sid)})

                    return

                if action == "history":

                    self.send_json({"history": catalog.qc_history(sid), "limit": 100})

                    return

                if action == "versions":

                    self.send_json({"versions": catalog.qc.versions(), "raw_read_only": True})

                    return

                raise KeyError("unknown QC endpoint")

            if parts[:2] == ["api", "timeline"] and len(parts) in {3, 4}:

                sid = parts[2]

                action = parts[3] if len(parts) == 4 else "info"

                if action == "annotation":

                    value = catalog.annotation(sid)

                    if catalog.annotations or catalog.qc:

                        value["csrf_token"] = self.server.annotation_token

                    self.send_json(value)

                    return

                if action == "annotation-history":

                    catalog.session(sid)

                    self.send_json({"revisions": catalog.annotations.history(sid) if catalog.annotations else [], "limit": 100})

                    return

                if action == "videos":

                    videos = catalog.videos(sid)

                    self.send_json({"videos": videos, "video_files": videos, "read_only": True})

                    return

                if action == "video":

                    relative = one("path", one("file", ""))

                    self.send_video(catalog.video(sid, relative))

                    return

                if action == 'trajectory':
                    from replay_requests import trajectory
                    engine = catalog.engine(sid)
                    options = tuple(one(k, default) for k, default in (
                        ('auto_tags',''),('whole',''),('start',''),('stop',''),('topic',''),('limit','1200')))
                    self.send_json(trajectory(engine, options))
                    return

                slots = self.server.trajectory_slots if action == 'trajectory' else self.server.metadata_slots if action in {'info', 'control-events'} else self.server.preview_slots
                if not slots.acquire(timeout=1):

                    self.send_json({"error": "preview busy; retry latest cursor"}, 429)

                    return

                try:

                    engine = catalog.engine(sid)

                    action = parts[3] if len(parts) == 4 else "info"

                    if action == "info":

                        self.send_json(engine.info())

                    elif action == "control-events":

                        from control_events import for_session

                        supplement = catalog.qc.root / "control_events" if catalog.qc else None

                        self.send_json(for_session(engine.session, engine.zero, engine.duration, supplement))

                    elif action == "snapshot":

                        result = engine.snapshot(one("t", "0"), one("topics", "").split(","))
                        if self.headers.get('X-VLN-Inline-Images') == '1' or one('inline_images','') == '1':
                            from replay_requests import inline_snapshot
                            result = inline_snapshot(engine, result, one('known_samples',''))
                        self.send_json(result)

                    elif action == "step":

                        self.send_json(engine.step(one("topic", ""), one("t", "0"), one("direction", "next")))

                    elif action == "trajectory":

                        if one("auto_tags", "") == "1":

                            if one("whole", "") == "1":
                                from trajectory_precheck import check_engine
                                self.send_json(check_engine(engine))
                            else:
                                from real_trajectory_tags import automatic_tags
                                self.send_json(automatic_tags(engine, one("start", ""), one("stop", "")))

                        else:

                            self.send_json(engine.trajectory(one("topic", ""), int(one("limit", "1200"))))

                    elif action == "image":

                        if 'depth_x' in query or 'depth_y' in query:
                            from depth_pixel_probe import probe
                            self.send_json(probe(engine,int(one('sample','-1')),int(one('depth_x','-1')),int(one('depth_y','-1'))))
                        else:
                            self.send_bytes(engine.image(int(one("sample", "-1"))), "image/jpeg", cache="private, max-age=3600")

                    else:

                        raise KeyError("unknown endpoint")

                finally:

                    slots.release()

                return

            if path.startswith("/api/"):

                raise KeyError("unknown endpoint")

            relative = self.server.entry if path in {"/", "/index.html", "/timeline"} else path.lstrip("/")

            if self.server.entry == "data.html":

                # Old bookmarked entry paths must still open the data viewer,

                # never the combined QC/annotation interface.

                if relative == "timeline.html":

                    relative = "data.html"

                if relative not in {"data.html", "timeline.js", "timeline.css"}:

                    raise KeyError("static file not allowed on data platform")

            # Do not expose source Python, bag credentials or other directories.

            if relative not in {"timeline.html", "data.html", "qc.html", "qc_platform.js", "timeline.js", "timeline.css", "timeline_annotations.js",

                                "qc_workbench.js", "qc_workbench.css", "qc_analytics.html", "qc_analytics.js", "qc_analytics.css"}:

                raise KeyError("static file not allowed")

            static = confined(catalog.static / relative, catalog.static)

            self.send_bytes(static.read_bytes(), (mimetypes.guess_type(str(static))[0] or "application/octet-stream") + ("; charset=utf-8" if static.suffix in {".html", ".js", ".css"} else ""))

        except KeyError as exc:

            self.send_json({"error": str(exc)}, 404)

        except FileNotFoundError as exc:

            self.send_json({"error": str(exc)}, 409)

        except (ValueError, TypeError, OverflowError) as exc:

            self.send_json({"error": str(exc)}, 400)

        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):

            pass

        except Exception as exc:

            self.send_json({"error": type(exc).__name__ + ": " + str(exc)[:300]}, 500)



    def send_video(self, file_path):

        """Stream a confined video with single byte-range GET support."""

        try:

            stream = file_path.open("rb")

        except OSError:

            raise FileNotFoundError("video file not found")

        with stream:

            size = os.fstat(stream.fileno()).st_size

            start, end, status = 0, size - 1, 200

            requested = self.headers.get("Range") if self.command == "GET" else None

            if requested is not None and not self.headers.get("If-Range"):

                match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", requested.strip())

                valid = bool(match and any(match.groups()) and size)

                if valid:

                    first, last = match.groups()

                    if first:

                        start = int(first); end = min(int(last), size - 1) if last else size - 1

                    else:

                        suffix = int(last); start, end = max(0, size - suffix), size - 1

                    valid = start <= end and start < size

                if not valid:

                    self.send_response(416); self.send_header("Accept-Ranges", "bytes")

                    self.send_header("Content-Range", f"bytes */{size}"); self.send_header("Content-Length", "0"); self.end_headers(); return

                status = 206

            length = max(0, end - start + 1)

            self.send_response(status)

            self.send_header("Content-Type", mimetypes.guess_type(str(file_path))[0] or "application/octet-stream")

            self.send_header("Accept-Ranges", "bytes"); self.send_header("Content-Length", str(length))

            if status == 206: self.send_header("Content-Range", f"bytes {start}-{end}/{size}")

            self.send_header("Cache-Control", "private, max-age=3600"); self.send_header("X-Content-Type-Options", "nosniff"); self.end_headers()

            if self.command == "HEAD": return

            stream.seek(start); remaining = length

            while remaining:

                chunk = stream.read(min(STREAM_CHUNK_SIZE, remaining))

                if not chunk: break

                self.wfile.write(chunk); remaining -= len(chunk)



    def do_POST(self):

        # No wildcard CORS, localhost binding, exact Origin + anti-CSRF token.

        # The SSH tunnel may use a different port, so compare Origin to Host,

        # not to the server's remote listening port.

        self.close_connection = True

        if not self.trusted_host():

            self.send_json({"error": "localhost Host required"}, 403)

            return

        parts = unquote(urlsplit(self.path).path).strip("/").split("/")

        is_annotation = len(parts) == 4 and parts[:2] == ["api", "timeline"] and parts[3] == "annotation"

        is_qc = (len(parts) == 5 and parts[:2] == ["api", "timeline"] and parts[3] == "qc"

                 and parts[4] in {"document", "scan", "report", "versions"})

        is_profile = parts == ["api", "timeline", "qc", "profile"]

        if not (is_annotation or is_qc or is_profile):

            self.send_json({"error": "raw data is read-only; only annotation/QC sidecar writes are allowed"}, 405)

            return

        catalog = self.server.catalog

        if is_annotation and not catalog.annotations:

            self.send_json({"error": "Annotations disabled; start with --annotations-root"}, 403)

            return

        if (is_qc or is_profile) and not catalog.qc:

            self.send_json({"error": "QC disabled; start with --qc-root"}, 403)

            return

        origins = self.headers.get_all("Origin", [])

        token = self.headers.get("X-Annotation-Token", "")

        if (origins != ["http://" + self.headers["Host"]]

                or self.headers.get("Sec-Fetch-Site", "same-origin") not in {"same-origin", "none"}

                or not secrets.compare_digest(token, self.server.annotation_token)):

            self.send_json({"error": "Same-origin annotation request and token required"}, 403)

            return

        if self.headers.get_content_type() != "application/json":

            self.send_json({"error": "application/json required"}, 415)

            return

        lengths = self.headers.get_all("Content-Length", [])

        if len(lengths) != 1 or not lengths[0].isdigit() or self.headers.get("Transfer-Encoding"):

            self.send_json({"error": "Single Content-Length required; no transfer encoding"}, 411)

            return

        length = int(lengths[0])

        max_body = MAX_BODY_BYTES if is_annotation else 512 * 1024

        if not 0 < length <= max_body:

            self.send_json({"error": f"request must be 1..{max_body} bytes"}, 413)

            return

        try:

            self.connection.settimeout(10)

            raw = self.rfile.read(length)

            if len(raw) != length:

                raise ValueError("Incomplete request body")

            body = json.loads(raw.decode("utf-8"))

            if is_annotation:

                reference = catalog.annotation_reference(parts[2])

                record = catalog.annotations.save(parts[2], body, reference)

                self.send_json({"annotation": record, "version": record["version"], "raw_read_only": True})

                return

            if is_profile:

                self.send_json({"profile": catalog.qc.save_profile(body), "raw_read_only": True})

                return

            sid = parts[2]

            if parts[4] == "scan":

                if not isinstance(body, dict) or body.get("mode", "sampled") not in {"sampled", "full"}:

                    raise ValueError("mode must be sampled or full")

                mode = body.get("mode", "sampled")

                report = scan_session(catalog.session(sid), catalog.cache_for(sid), mode, catalog.qc.profile())

                catalog.qc.save_report(sid, report)

                self.send_json({"report": report, "raw_read_only": True})

                return

            if parts[4] == "report":

                report = catalog.qc.review_report(sid, body)

                self.send_json({"report": report, "raw_read_only": True})

                return

            reference = catalog.annotation_reference(sid)

            if parts[4] == "document":

                document = body.get("document", body) if isinstance(body, dict) else body

                if isinstance(body, dict) and "expected_version" in body:

                    document = dict(document)

                    document["expected_version"] = body["expected_version"]

                record = catalog.qc.save_document(sid, document, reference)

                self.send_json({"document": record, "version": record["version"], "raw_read_only": True})

                return

            if parts[4] == "versions":

                label = body.get("label", "") if isinstance(body, dict) else ""

                if not isinstance(label, str) or len(label) > 80:

                    raise ValueError("label must be text <= 80 characters")

                report = catalog.qc.report(sid)

                manifest = catalog.qc.publish(sid, reference, report, label=label.strip())

                self.send_json({"version": manifest, "versions": catalog.qc.versions(), "raw_read_only": True})

                return

        except AnnotationConflict as exc:

            self.send_json({"error": str(exc), "current": exc.current}, 409)

        except QCConflict as exc:

            self.send_json({"error": str(exc), "current": exc.current}, 409)

        except KeyError as exc:

            self.send_json({"error": str(exc)}, 404)

        except (ValueError, TypeError, UnicodeError) as exc:

            self.send_json({"error": str(exc)}, 400)

        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):

            pass

        except Exception as exc:

            self.send_json({"error": type(exc).__name__ + ": " + str(exc)[:300]}, 500)





def main():

    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--root", type=Path, required=True)

    parser.add_argument("--cache", type=Path, required=True)

    parser.add_argument("--static", type=Path, default=Path(__file__).resolve().parents[1] / "web")

    parser.add_argument("--port", type=int, default=8091)

    parser.add_argument("--annotations-root", type=Path, help="Separate persistent directory; omit to disable human annotation writes")

    parser.add_argument("--qc-root", type=Path, help="Separate persistent directory for QC reports/segments/versions")

    parser.add_argument("--entry", choices=("timeline.html", "qc.html", "data.html"), default="timeline.html",

                        help="Default HTML entry; data.html requires annotation and QC writes disabled")

    args = parser.parse_args()

    if args.entry == "data.html" and (args.annotations_root or args.qc_root):

        parser.error("data.html is read-only; omit --annotations-root and --qc-root")

    qc_root = args.qc_root

    if qc_root is None and args.annotations_root is not None:

        qc_root = args.annotations_root / "qc"

    server = TimelineHTTPServer(("127.0.0.1", args.port), Catalog(args.root, args.cache, args.static, args.annotations_root, qc_root), entry=args.entry)

    print(f"Read-only timeline: http://127.0.0.1:{args.port}/{args.entry}", flush=True)

    try:

        server.serve_forever()

    except KeyboardInterrupt:

        pass

    finally:

        server.server_close()





if __name__ == "__main__":

    main()
