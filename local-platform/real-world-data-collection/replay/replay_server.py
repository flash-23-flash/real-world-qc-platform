#!/usr/bin/env python3
"""Read-only CPFS replay server for finalized VLN sessions."""
from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


DEFAULT_ROOT = "/opt/vln-data/USERS/flash/vln-recordings"
PLAYBACK_SCHEMA = "vln-playback-0.1"
STREAM_CHUNK_SIZE = 1024 * 1024
MULTIMODAL_SCHEMA = "vln-multimodal-0.1"
TELEMETRY_KINDS = ("trajectory", "joints", "commands", "poses")
TELEMETRY_MAX_POINTS = 3000
TELEMETRY_MAX_SCAN_BYTES = 64 * 1024 * 1024
TELEMETRY_MAX_LINE_BYTES = 64 * 1024
TELEMETRY_MAX_SAMPLE_BYTES = 8 * 1024 * 1024
TELEMETRY_MAX_SCAN_ROWS = 500000


def finite_number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def telemetry_rows(path: Path, kind: str, limit=2000, topic=None, frame_id=None,
                   start=None, end=None) -> dict:
    """Stream and thin JSONL with bounded line, scan, response, and group sizes.

    Counts describe the scanned portion when truncated is true. JSONL remains
    available through the original download endpoint for complete analysis.
    """
    limit = max(2, min(TELEMETRY_MAX_POINTS, int(limit)))
    result = {"kind": kind, "rows": [], "scanned_count": 0, "matched_count": 0,
              "invalid_count": 0, "returned_count": 0, "downsampled_count": 0,
              "truncated": False, "groups_truncated": False, "groups": [],
              "scan_bytes": 0, "limit": limit, "sampling_stride": 1}
    groups, samples = {}, []
    stride, sample_bytes, last = 1, 0, None
    with path.open("rb") as stream:
        while (result["scan_bytes"] < TELEMETRY_MAX_SCAN_BYTES
               and result["scanned_count"] < TELEMETRY_MAX_SCAN_ROWS):
            budget = min(TELEMETRY_MAX_LINE_BYTES + 1,
                         TELEMETRY_MAX_SCAN_BYTES - result["scan_bytes"])
            raw = stream.readline(budget)
            if not raw:
                break
            result["scan_bytes"] += len(raw)
            result["scanned_count"] += 1
            if len(raw) > TELEMETRY_MAX_LINE_BYTES or (not raw.endswith(b"\n") and len(raw) == budget):
                # Discard a long line in bounded chunks; never parse a prefix.
                while not raw.endswith(b"\n") and result["scan_bytes"] < TELEMETRY_MAX_SCAN_BYTES:
                    raw = stream.readline(min(TELEMETRY_MAX_LINE_BYTES,
                                              TELEMETRY_MAX_SCAN_BYTES - result["scan_bytes"]))
                    result["scan_bytes"] += len(raw)
                    if not raw:
                        break
                result["invalid_count"] += 1
                continue
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                result["invalid_count"] += 1
                continue
            if (not isinstance(row, dict) or not finite_number(row.get("t"))
                    or not isinstance(row.get("topic", ""), str)
                    or not isinstance(row.get("frame_id", ""), str)):
                result["invalid_count"] += 1
                continue
            group = (row.get("topic", "")[:512], row.get("frame_id", "")[:256])
            if group in groups:
                groups[group] += 1
            elif len(groups) < 256:
                groups[group] = 1
            else:
                result["groups_truncated"] = True
            if ((topic is not None and row.get("topic", "") != topic)
                    or (frame_id is not None and row.get("frame_id", "") != frame_id)
                    or (start is not None and row["t"] < start)
                    or (end is not None and row["t"] > end)):
                continue
            # Reject non-finite nested values so the response is valid JSON.
            try:
                encoded_size = len(json.dumps(row, allow_nan=False).encode("utf-8"))
            except (ValueError, TypeError, RecursionError):
                result["invalid_count"] += 1
                continue
            result["matched_count"] += 1
            last = (row, encoded_size)
            if (result["matched_count"] - 1) % stride == 0:
                samples.append(last)
                sample_bytes += encoded_size
            while len(samples) > limit or sample_bytes > TELEMETRY_MAX_SAMPLE_BYTES:
                samples = samples[::2]
                stride *= 2
                sample_bytes = sum(size for _, size in samples)
        result["truncated"] = stream.read(1) != b""
    if last and (not samples or samples[-1] is not last):
        while samples and (len(samples) >= limit or sample_bytes + last[1] > TELEMETRY_MAX_SAMPLE_BYTES):
            _, removed_size = samples.pop()
            sample_bytes -= removed_size
        samples.append(last)
    result["rows"] = [row for row, _ in samples]
    result["returned_count"] = len(samples)
    result["downsampled_count"] = result["matched_count"] - len(samples)
    result["sampling_stride"] = stride
    result["groups"] = [{"topic": key[0], "frame_id": key[1], "count": count}
                        for key, count in groups.items()]
    return result


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def safe_file(session: Path, relative: str) -> Path:
    """Resolve a portable session-relative path without allowing link escapes."""
    if not isinstance(relative, str) or not relative or any(char in relative for char in ("\\", ":", "\x00")):
        raise ValueError("invalid relative path")
    if any(part in {"", ".", ".."} for part in relative.split("/")):
        raise ValueError("invalid relative path")
    try:
        session = session.resolve()
        candidate = (session / relative).resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("invalid relative path") from exc
    if session not in candidate.parents:
        raise ValueError("path escapes session")
    if not candidate.is_file():
        raise FileNotFoundError(relative)
    return candidate


def session_json(session: Path, relative: str, default):
    try:
        return load_json(safe_file(session, relative), default)
    except (ValueError, OSError):
        return default


class Catalog:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def _discover(self) -> dict[str, Path]:
        """Discover finalized sessions below any robot/date/run layout.

        The old service used ``episode_id`` as the URL key.  That is convenient
        for a single robot, but two robots may legitimately generate the same
        run id.  We keep the old key when it is unique and use a URL-encoded
        relative path only for collisions, while exposing ``record_id`` to new
        clients.  No robot name is hard-coded here.
        """
        found = []
        for marker in self.root.rglob("_SUCCESS"):
            try:
                session = marker.parent.resolve()
                if session != self.root and self.root not in session.parents:
                    continue
                safe_file(session, "_SUCCESS")
                safe_file(session, "CPFS_READY")
                data = session_json(session, "episode.json", None)
                manifest = session_json(session, "manifest.json", None)
                if isinstance(data, dict) and isinstance(manifest, dict):
                    episode_id = str(data.get("episode_id") or session.name)
                    robot_id = str(data.get("robot_id") or self._robot_from_path(session) or "")
                    relative = session.relative_to(self.root).as_posix()
                    found.append({"episode_id": episode_id, "robot_id": robot_id,
                                  "relative": relative, "path": session})
            except (ValueError, OSError, RuntimeError):
                continue
        counts = {}
        for item in found:
            counts[item["episode_id"]] = counts.get(item["episode_id"], 0) + 1
        out = {}
        for item in found:
            # A slash is safe in the encoded URL form and retains the source
            # robot/date/run identity for duplicate run ids.
            key = item["episode_id"] if counts[item["episode_id"]] == 1 else item["relative"]
            if key in out:
                # Defensive disambiguation for malformed duplicate paths.
                key = item["relative"] + "#" + str(len(out))
            item["record_id"] = key
            out[key] = item["path"]
        return out

    def _robot_from_path(self, session: Path) -> str:
        try:
            parts = session.relative_to(self.root).parts
        except ValueError:
            return ""
        # Standard layout is raw/<robot>/<date>/<run>.  Accept a direct
        # robot/date/run root as well for installations with a custom prefix.
        if len(parts) >= 4 and parts[0] == "raw":
            return parts[1]
        return parts[-3] if len(parts) >= 3 else ""

    def sessions(self) -> dict[str, Path]:
        return {item["record_id"]: item["path"] for item in self._discover_records()}

    def _discover_records(self) -> list[dict]:
        sessions = self._discover()
        records = []
        for record_id, session in sessions.items():
            episode = session_json(session, "episode.json", {})
            records.append({"record_id": record_id, "path": session,
                            "episode_id": episode.get("episode_id", session.name) if isinstance(episode, dict) else session.name,
                            "robot_id": episode.get("robot_id", self._robot_from_path(session)) if isinstance(episode, dict) else self._robot_from_path(session)})
        return records

    def filtered_sessions(self, robot_id: str | None = None) -> dict[str, Path]:
        records = self._discover_records()
        if robot_id is not None:
            records = [r for r in records if r["robot_id"] == robot_id]
        return {r["record_id"]: r["path"] for r in records}

    def robots(self) -> list[dict]:
        counts = {}
        for record in self._discover_records():
            robot = record["robot_id"] or "unknown"
            counts[robot] = counts.get(robot, 0) + 1
        return [{"robot_id": robot, "run_count": count}
                for robot, count in sorted(counts.items(), key=lambda pair: pair[0])]

    def playback(self, session: Path) -> dict:
        """Read optional derived playback metadata without altering the manifest."""
        data = session_json(session, "derived/playback.json", {})
        result = {"schema_version": PLAYBACK_SCHEMA, "videos": []}
        source_info = session_json(session, "derived/multimodal.json", {})
        is_multimodal = isinstance(source_info, dict) and source_info.get("schema_version") == MULTIMODAL_SCHEMA
        if is_multimodal:
            result["status"] = data.get("status", "processing") if isinstance(data, dict) else "processing"
            if result["status"] != "ready":
                return result
        if not isinstance(data, dict):
            return result
        if "status" in data:
            result["status"] = data["status"]
            if data["status"] != "ready":
                return result
        if not isinstance(data.get("videos"), list):
            return result
        seen_sources = set()
        for video in data["videos"]:
            if not isinstance(video, dict):
                continue
            try:
                safe_file(session, video.get("path"))
                if "source_path" in video:
                    safe_file(session, video["source_path"])
            except (ValueError, OSError):
                continue
            identity = video.get("source_path", video["path"])
            if identity in seen_sources:
                continue
            seen_sources.add(identity)
            result["videos"].append(video)
        return result

    def multimodal(self, session: Path) -> dict:
        data = session_json(session, "derived/multimodal.json", {})
        result = {"schema_version": MULTIMODAL_SCHEMA, "available": False,
                  "topics": [], "videos": [], "warnings": []}
        if not isinstance(data, dict) or data.get("schema_version") != MULTIMODAL_SCHEMA:
            return result
        result["available"] = True
        if isinstance(data.get("time_origin_ns"), int):
            result["time_origin_ns"] = data["time_origin_ns"]
        for name in ("topics", "warnings"):
            if isinstance(data.get(name), list):
                result[name] = data[name][:512]
        for kind in TELEMETRY_KINDS:
            item = data.get(kind)
            if not isinstance(item, dict):
                continue
            try:
                safe_file(session, item.get("path"))
            except (ValueError, OSError):
                continue
            result[kind] = item
        for video in data.get("videos", []) if isinstance(data.get("videos"), list) else []:
            if not isinstance(video, dict):
                continue
            try:
                safe_file(session, video.get("path"))
            except (ValueError, OSError):
                continue
            result["videos"].append(video)
        return result

    def telemetry(self, session: Path, kind: str, **filters) -> dict:
        if kind not in TELEMETRY_KINDS:
            raise ValueError("unknown telemetry kind")
        item = self.multimodal(session).get(kind)
        if not item:
            return {"kind": kind, "available": False, "rows": [], "groups": [],
                    "scanned_count": 0, "matched_count": 0, "returned_count": 0,
                    "downsampled_count": 0, "invalid_count": 0, "truncated": False}
        result = telemetry_rows(safe_file(session, item["path"]), kind, **filters)
        result.update(available=True, path=item["path"], declared_count=item.get("count"))
        return result

    def summary(self, session_id: str, session: Path) -> dict:
        episode = session_json(session, "episode.json", {})
        manifest = session_json(session, "manifest.json", {})
        episode = episode if isinstance(episode, dict) else {}
        manifest = manifest if isinstance(manifest, dict) else {}
        return {
            # ``episode_id`` remains the source task/run id for compatibility;
            # ``record_id`` is the unique URL identifier for multi-robot roots.
            "record_id": session_id,
            "episode_id": episode.get("episode_id", session_id),
            "robot_id": episode.get("robot_id") or self._robot_from_path(session),
            "task_type": episode.get("task_type", ""),
            "task_id": episode.get("task_id", ""),
            "instruction": episode.get("instruction", ""),
            "started_at": episode.get("started_at", ""),
            "ended_at": episode.get("ended_at", ""),
            "task_success": episode.get("task_success"),
            "termination_reason": episode.get("termination_reason", ""),
            "failure_reason": episode.get("failure_reason", ""),
            "goal": episode.get("goal", {}),
            "files": manifest.get("files", []),
            "playback": self.playback(session),
            "session_path": str(session),
        }

    def detail(self, session_id: str, session: Path) -> dict:
        data = self.summary(session_id, session)
        data["multimodal"] = self.multimodal(session)
        events = []
        try:
            with safe_file(session, "events.jsonl").open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except (ValueError, OSError):
            pass
        data["events"] = events
        return data


def byte_range(value: str, size: int) -> tuple[int, int]:
    """Parse a single inclusive HTTP byte range, rejecting unsatisfiable input."""
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value.strip())
    if not match or not any(match.groups()) or size == 0:
        raise ValueError("invalid range")
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
        if start > end:
            raise ValueError("unsatisfiable range")
    else:
        suffix = int(last)
        if suffix == 0:
            raise ValueError("unsatisfiable range")
        start, end = max(0, size - suffix), size - 1
    return start, end


def pipeline_status(status_path: Path | None) -> dict:
    if status_path is None:
        return {"available": False, "state": "unconfigured"}
    data = load_json(status_path, None)
    if not isinstance(data, dict):
        return {"available": False, "state": "unavailable"}
    result = {"available": True}
    for name in ("state", "updated_at", "last_session", "last_error_code"):
        value = data.get(name)
        if isinstance(value, str) and len(value) <= 200:
            if name in {"state", "last_error_code"} and not re.fullmatch(r"[a-zA-Z0-9_.-]{0,80}", value):
                continue
            result[name] = value
    for name in ("synced_count", "prepared_count", "poll_seconds"):
        if finite_number(data.get(name)) and data[name] >= 0:
            result[name] = data[name]
    return result


def make_handler(catalog: Catalog, static_dir: Path, status_path: Path | None = None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args):
            sys.stderr.write(fmt % args + "\n")

        def send_json(self, code: int, value):
            raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
            except ConnectionError:
                return

        def send_file(self, file_path: Path):
            try:
                stream = file_path.open("rb")
            except OSError:
                self.send_json(404, {"error": "file not found"})
                return
            with stream:
                size = os.fstat(stream.fileno()).st_size
                start, end, status = 0, size - 1, 200
                # Range only applies to GET. With no entity validators available,
                # If-Range falls back to the full representation.
                requested_range = self.headers.get("Range") if self.command == "GET" else None
                if requested_range is not None and not self.headers.get("If-Range"):
                    try:
                        start, end = byte_range(requested_range, size)
                    except ValueError:
                        self.send_response(416)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    status = 206
                length = end - start + 1
                self.send_response(status)
                content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
                if content_type == "text/html":
                    content_type += "; charset=utf-8"
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                if self.command == "HEAD":
                    return
                stream.seek(start)
                remaining = length
                try:
                    while remaining:
                        chunk = stream.read(min(STREAM_CHUNK_SIZE, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except ConnectionError:
                    # Browsers cancel an old stream when the user seeks.
                    return

        def do_GET(self):
            self.serve_request()

        def do_HEAD(self):
            self.serve_request()

        def serve_request(self):
            parsed = urlparse(self.path)
            path = parsed.path
            # Catalog discovery is intentionally recursive and does not assume
            # a particular robot.  ``robot_id`` is an optional UI/API filter.
            query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=12)
            requested_robot = query.get("robot_id", [None])[0]
            sessions = catalog.filtered_sessions(requested_robot) if path.startswith(("/api/runs", "/files/")) else {}
            if path == "/api/pipeline":
                self.send_json(200, pipeline_status(status_path))
                return
            if path == "/api/robots":
                self.send_json(200, {"robots": catalog.robots()})
                return
            if path == "/api/runs":
                rows = [catalog.summary(sid, session) for sid, session in sorted(sessions.items(), reverse=True)]
                self.send_json(200, {"root": str(catalog.root), "robots": catalog.robots(),
                                     "robot_id": requested_robot, "runs": rows})
                return
            if path.startswith("/api/runs/"):
                suffix = path[len("/api/runs/"):]
                is_telemetry = suffix.endswith("/telemetry")
                sid = unquote(suffix[:-len("/telemetry")] if is_telemetry else suffix)
                session = sessions.get(sid)
                if not session:
                    self.send_json(404, {"error": "run not found"})
                    return
                if is_telemetry:
                    try:
                        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=12)
                        kind = query.get("kind", ["trajectory"])[0]
                        filters = {name: query[name][0] for name in ("topic", "frame_id") if name in query}
                        filters["limit"] = int(query.get("limit", ["2000"])[0])
                        if not 2 <= filters["limit"] <= TELEMETRY_MAX_POINTS:
                            raise ValueError("limit must be between 2 and 3000")
                        for name in ("start", "end"):
                            if name in query:
                                filters[name] = float(query[name][0])
                                if not math.isfinite(filters[name]):
                                    raise ValueError("time must be finite")
                        if "start" in filters and "end" in filters and filters["start"] > filters["end"]:
                            raise ValueError("start must not exceed end")
                        self.send_json(200, catalog.telemetry(session, kind, **filters))
                    except (ValueError, OverflowError) as exc:
                        self.send_json(400, {"error": str(exc)})
                    except OSError:
                        self.send_json(404, {"error": "telemetry file not found"})
                    return
                self.send_json(200, catalog.detail(sid, session))
                return
            if path.startswith("/files/"):
                pieces = path[len("/files/"):].split("/", 1)
                if len(pieces) != 2 or unquote(pieces[0]) not in sessions:
                    self.send_json(404, {"error": "file not found"})
                    return
                sid, relative = unquote(pieces[0]), unquote(pieces[1])
                try:
                    file_path = safe_file(sessions[sid], relative)
                except (ValueError, OSError):
                    self.send_json(404, {"error": "file not found"})
                    return
                self.send_file(file_path)
                return
            index = static_dir / "index.html"
            if path in {"/", "/index.html"} and index.is_file():
                self.send_file(index)
                return
            self.send_json(404, {"error": "not found"})

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("VLN_REPLAY_ROOT") or os.environ.get("VLN_RECORDINGS_DEST") or DEFAULT_ROOT))
    parser.add_argument("--host", default=os.environ.get("VLN_REPLAY_HOST") or "127.0.0.1")
    parser.add_argument("--port", type=int, default=os.environ.get("VLN_REPLAY_PORT") or "8093")
    parser.add_argument("--static", type=Path, default=Path(__file__).resolve().parent / "replay_static")
    parser.add_argument("--pipeline-status", type=Path, default=os.environ.get("VLN_PIPELINE_STATUS") or None)
    args = parser.parse_args()
    catalog = Catalog(args.root)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(catalog, args.static, args.pipeline_status))
    print(f"VLN replay: http://{args.host}:{args.port} root={catalog.root}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
