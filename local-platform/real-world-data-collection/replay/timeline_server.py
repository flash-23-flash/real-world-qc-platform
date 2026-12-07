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

from timeline_index import Timeline, cache_path, confined, read_json, session_paths
from timeline_annotations import AnnotationConflict, AnnotationStore, MAX_BODY_BYTES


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
    def __init__(self, root: Path, cache: Path, static: Path, annotations_root: Path | None = None):
        self.root, self.cache, self.static = root.resolve(), cache.resolve(), static.resolve()
        self.annotations = AnnotationStore(annotations_root, self.root, self.cache) if annotations_root else None
        self.engines = OrderedDict()
        self.lock = threading.RLock()

    def session(self, sid):
        # User strings are looked up as IDs, never concatenated into paths.
        sessions = session_paths(self.root)
        if sid not in sessions:
            raise KeyError("unknown session ID")
        return sessions[sid]

    def annotation_reference(self, sid):
        session = self.session(sid)
        episode_file = confined(session / "episode.json", session)
        raw = episode_file.read_bytes()
        episode = json.loads(raw.decode("utf-8-sig"))
        return {"episode_id": episode.get("episode_id") or episode.get("task_id") or sid,
                "run_id": sid, "robot_id": episode.get("robot_id") or session.parent.parent.name,
                "source_ref": session.relative_to(self.root).as_posix(),
                "source_episode_sha256": hashlib.sha256(raw).hexdigest(),
                "original_instruction": episode.get("instruction") or episode.get("instruction_text") or episode.get("task_description") or ""}

    def annotation(self, sid):
        reference = self.annotation_reference(sid)
        current = self.annotations.latest(sid) if self.annotations else None
        return {"enabled": self.annotations is not None, "raw_read_only": True,
                "reference": reference, "annotation": current, "version": current["version"] if current else 0}

    def engine(self, sid):
        with self.lock:
            if sid in self.engines:
                self.engines.move_to_end(sid)
                return self.engines[sid]
            session = self.session(sid)
            index = cache_path(self.cache, session)
            if not index.is_file():
                raise FileNotFoundError("recording is transferring or not indexed yet")
            engine = Timeline(session, index)
            while len(self.engines) >= 2:
                self.engines.popitem(last=False)
            self.engines[sid] = engine
            return engine

    def list_sessions(self):
        sessions = []
        download = read_json(self.root / "download_status.json")
        for sid, path in session_paths(self.root).items():
            episode = read_json(path / "episode.json")
            marker = read_json(path / "LOCAL_COPY_VERIFIED.json")
            remote_marker = read_json(path / "MIGRATION_VERIFIED.json")
            row = {"id": sid, "title": episode.get("instruction") or episode.get("instruction_text") or episode.get("task_description") or sid,
                   "robot_id": episode.get("robot_id") or path.parent.parent.name,
                   "started_at": episode.get("started_at") or episode.get("start_time"),
                   "duration_s": None, "topics_count": None, "message_count": None,
                   "size_bytes": sum(p.stat().st_size for p in (path / "raw" / "bag").glob("*.mcap")),
                   "status": "not_indexed", "local_verified": marker.get("all_file_sha256_verified") is True,
                   "cpfs_verified": remote_marker.get("status") == "verified"}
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
            if cache_path(self.cache, path).is_file():
                try:
                    info = self.engine(sid).info()
                    row.update(status="ready", duration_s=info["duration_s"], topics_count=len(info["topics"]), message_count=info["message_count"])
                except Exception as exc:
                    row.update(status="error", error=str(exc)[:300])
            if self.annotations:
                annotation = self.annotations.latest(sid)
                row["human_annotation"] = {key: annotation[key] for key in ("version", "status", "instruction_text", "updated_at")} if annotation else None
            sessions.append(row)
        return {"sessions": sorted(sessions, key=chronological_key, reverse=True),
                "read_only": True, "annotations_enabled": self.annotations is not None, "root": str(self.root),
                "storage_mode": "cpfs" if str(self.root).startswith("/opt/vln-data/") else "local",
                "download": download}


class TimelineHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, catalog):
        if addr[0] != "127.0.0.1":
            raise ValueError("Timeline must bind to 127.0.0.1; use an authenticated SSH tunnel")
        self.catalog = catalog
        self.annotation_token = secrets.token_urlsafe(32)
        # Bound simultaneous decoder work; static responses remain cheap.
        self.preview_slots = threading.BoundedSemaphore(3)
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
                                "root": str(catalog.root), "download": read_json(catalog.root / "download_status.json")})
                return
            if path == "/api/timeline/annotations/export":
                if not catalog.annotations:
                    self.send_json({"error": "Annotations disabled; start with --annotations-root"}, 403)
                    return
                selection = one("status", "approved")
                if selection not in {"approved", "all"}:
                    raise ValueError("status must be approved or all")
                # Only export recordings still addressable by this catalog.
                sessions = session_paths(catalog.root)
                rows = [r for r in catalog.annotations.export_rows(approved_only=selection == "approved")
                        if r["session_id"] in sessions and r["source_ref"] == sessions[r["session_id"]].relative_to(catalog.root).as_posix()]
                body = "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows).encode("utf-8")
                self.send_bytes(body, "application/x-ndjson; charset=utf-8")
                return
            parts = path.strip("/").split("/")
            if parts[:2] == ["api", "timeline"] and len(parts) in {3, 4}:
                sid = parts[2]
                action = parts[3] if len(parts) == 4 else "info"
                if action == "annotation":
                    value = catalog.annotation(sid)
                    if catalog.annotations:
                        value["csrf_token"] = self.server.annotation_token
                    self.send_json(value)
                    return
                if action == "annotation-history":
                    catalog.session(sid)
                    self.send_json({"revisions": catalog.annotations.history(sid) if catalog.annotations else [], "limit": 100})
                    return
                if not self.server.preview_slots.acquire(timeout=1):
                    self.send_json({"error": "preview busy; retry latest cursor"}, 429)
                    return
                try:
                    engine = catalog.engine(sid)
                    action = parts[3] if len(parts) == 4 else "info"
                    if action == "info":
                        self.send_json(engine.info())
                    elif action == "snapshot":
                        self.send_json(engine.snapshot(one("t", "0"), one("topics", "").split(",")))
                    elif action == "step":
                        self.send_json(engine.step(one("topic", ""), one("t", "0"), one("direction", "next")))
                    elif action == "trajectory":
                        self.send_json(engine.trajectory(one("topic", ""), int(one("limit", "1200"))))
                    elif action == "image":
                        self.send_bytes(engine.image(int(one("sample", "-1"))), "image/jpeg", cache="private, max-age=3600")
                    else:
                        raise KeyError("unknown endpoint")
                finally:
                    self.server.preview_slots.release()
                return
            if path.startswith("/api/"):
                raise KeyError("unknown endpoint")
            relative = "timeline.html" if path in {"/", "/timeline"} else path.lstrip("/")
            # Do not expose source Python, bag credentials or other directories.
            if relative not in {"timeline.html", "timeline.js", "timeline.css", "timeline_annotations.js"}:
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

    def do_POST(self):
        # No wildcard CORS, localhost binding, exact Origin + anti-CSRF token.
        # The SSH tunnel may use a different port, so compare Origin to Host,
        # not to the server's remote listening port.
        self.close_connection = True
        if not self.trusted_host():
            self.send_json({"error": "localhost Host required"}, 403)
            return
        parts = unquote(urlsplit(self.path).path).strip("/").split("/")
        if len(parts) != 4 or parts[:2] != ["api", "timeline"] or parts[3] != "annotation":
            self.send_json({"error": "raw data is read-only; only annotation writes are allowed"}, 405)
            return
        catalog = self.server.catalog
        if not catalog.annotations:
            self.send_json({"error": "Annotations disabled; start with --annotations-root"}, 403)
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
        if not 0 < length <= MAX_BODY_BYTES:
            self.send_json({"error": "Annotation request must be 1..65536 bytes"}, 413)
            return
        try:
            self.connection.settimeout(10)
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete request body")
            body = json.loads(raw.decode("utf-8"))
            reference = catalog.annotation_reference(parts[2])
            record = catalog.annotations.save(parts[2], body, reference)
            self.send_json({"annotation": record, "version": record["version"], "raw_read_only": True})
        except AnnotationConflict as exc:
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
    parser.add_argument("--static", type=Path, default=Path(__file__).parent / "replay_static")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--annotations-root", type=Path, help="Separate persistent directory; omit to disable human annotation writes")
    args = parser.parse_args()
    server = TimelineHTTPServer(("127.0.0.1", args.port), Catalog(args.root, args.cache, args.static, args.annotations_root))
    print(f"Read-only timeline: http://127.0.0.1:{args.port}/timeline.html", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
