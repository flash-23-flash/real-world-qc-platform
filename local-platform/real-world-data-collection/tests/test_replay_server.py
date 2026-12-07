#!/usr/bin/env python3
"""Offline regression checks for finalized-session replay and HTTP video seeking."""
from __future__ import annotations

import http.client
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote

from http.server import ThreadingHTTPServer

from replay_server import Catalog, make_handler, safe_file


RUN_ID = "run_offline_001"


def write_json(path: Path, value):
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


class ReplayFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="vln-replay-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "recordings"
        self.session = self.root / "raw" / "robot7" / "2026-09-21" / RUN_ID
        self.derived = self.session / "derived"
        self.derived.mkdir(parents=True)
        self.episode = {
            "episode_id": RUN_ID,
            "robot_id": "robot7",
            "instruction": "Turn toward the door.",
            "task_success": True,
        }
        self.manifest = {
            "episode_id": RUN_ID,
            "files": [{"path": "raw/bag/recording.mcap", "bytes": 12345, "sha256": "a" * 64}],
        }
        write_json(self.session / "episode.json", self.episode)
        write_json(self.session / "manifest.json", self.manifest)
        write_json(self.session / "_SUCCESS", {"episode_id": RUN_ID})
        write_json(self.session / "CPFS_READY", {"verified": True})
        self.payload = bytes(range(256)) * 8193 + b"end-of-video"
        self.video = self.derived / "head_rgb.mp4"
        self.video.write_bytes(self.payload)
        self.catalog = Catalog(self.root)

    def make_symlink(self, link: Path, target: Path):
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlink creation is unavailable: {exc}")


class CatalogTests(ReplayFixture):
    def test_multiple_robots_with_duplicate_episode_ids_get_distinct_record_ids(self):
        other = self.root / "raw" / "robot8" / "2026-09-21" / RUN_ID
        (other / "derived").mkdir(parents=True)
        for name, value in (("episode.json", {"episode_id": RUN_ID, "robot_id": "robot8"}),
                            ("manifest.json", {"files": []}),
                            ("_SUCCESS", {"episode_id": RUN_ID}),
                            ("CPFS_READY", {"verified": True})):
            write_json(other / name, value)
        sessions = self.catalog.sessions()
        self.assertEqual(set(sessions), {"raw/robot7/2026-09-21/" + RUN_ID,
                                         "raw/robot8/2026-09-21/" + RUN_ID})
        self.assertEqual(self.catalog.robots(), [{"robot_id": "robot7", "run_count": 1},
                                                  {"robot_id": "robot8", "run_count": 1}])
        self.assertEqual(set(self.catalog.filtered_sessions("robot8")),
                         {"raw/robot8/2026-09-21/" + RUN_ID})

    def test_only_finalized_cpfs_sessions_are_listed(self):
        self.assertEqual(self.catalog.sessions(), {RUN_ID: self.session})
        for required in ("_SUCCESS", "CPFS_READY", "manifest.json", "episode.json"):
            with self.subTest(required=required):
                path = self.session / required
                original = path.read_bytes()
                path.unlink()
                try:
                    self.assertEqual(self.catalog.sessions(), {})
                finally:
                    path.write_bytes(original)

    def test_required_markers_must_be_files(self):
        for marker in ("_SUCCESS", "CPFS_READY"):
            with self.subTest(marker=marker):
                path = self.session / marker
                original = path.read_bytes()
                path.unlink()
                path.mkdir()
                try:
                    self.assertEqual(self.catalog.sessions(), {})
                finally:
                    path.rmdir()
                    path.write_bytes(original)

    def test_metadata_must_be_valid_json_objects(self):
        for name in ("episode.json", "manifest.json"):
            path = self.session / name
            original = path.read_bytes()
            try:
                for invalid in ("{broken", "[]", "null", '"text"'):
                    with self.subTest(name=name, content=invalid):
                        path.write_text(invalid, encoding="utf-8")
                        self.assertEqual(self.catalog.sessions(), {})
            finally:
                path.write_bytes(original)

    def test_summary_and_detail_preserve_raw_manifest_files(self):
        playback = {
            "status": "ready",
            "videos": [{"path": "derived/head_rgb.mp4", "stream": "head", "codec": "h264"}],
        }
        write_json(self.derived / "playback.json", playback)
        metadata = {
            name: ((self.session / name).read_bytes(), (self.session / name).stat().st_mtime_ns)
            for name in ("manifest.json", "episode.json", "_SUCCESS", "CPFS_READY")
        }
        for method in (self.catalog.summary, self.catalog.detail):
            with self.subTest(method=method.__name__):
                row = method(RUN_ID, self.session)
                self.assertEqual(row["files"], self.manifest["files"])
                self.assertEqual(row["playback"]["videos"][0]["path"], "derived/head_rgb.mp4")
                self.assertEqual(row["episode_id"], RUN_ID)
                self.assertEqual(row["instruction"], self.episode["instruction"])
        for name, expected in metadata.items():
            path = self.session / name
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), expected)

    def test_playback_omits_missing_and_unsafe_video_paths(self):
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"outside session")
        bad_paths = [
            "derived/missing.mp4",
            "../outside.mp4",
            str(outside),
            "C:/outside.mp4",
            "C:outside.mp4",
            "derived\\head_rgb.mp4",
            "derived/../derived/head_rgb.mp4",
            "derived/head_rgb.mp4\x00",
        ]
        write_json(self.derived / "playback.json", {
            "videos": [{"path": "derived/head_rgb.mp4", "stream": "head"}]
            + [{"path": path} for path in bad_paths],
        })
        result = self.catalog.summary(RUN_ID, self.session)
        self.assertEqual([video["path"] for video in result["playback"]["videos"]],
                         ["derived/head_rgb.mp4"])

    def test_playback_rejects_symlink_escape(self):
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"outside session")
        self.make_symlink(self.derived / "outside.mp4", outside)
        write_json(self.derived / "playback.json", {
            "videos": [{"path": "derived/outside.mp4"}, {"path": "derived/head_rgb.mp4"}],
        })
        row = self.catalog.summary(RUN_ID, self.session)
        self.assertEqual([video["path"] for video in row["playback"]["videos"]],
                         ["derived/head_rgb.mp4"])

    def test_playback_preserves_video_metadata_and_checks_source_path(self):
        (self.derived / "head_rgb_web.mp4").write_bytes(b"browser-compatible video")
        video = {
            "path": "derived/head_rgb_web.mp4",
            "label": "Head RGB",
            "codec": "h264",
            "fps": 15.0,
            "duration_s": 20.0,
            "source_path": "derived/head_rgb.mp4",
            "source_duration_s": 20.0,
            "speed_factor": 1.0,
            "timing_source": "bag_timestamp",
            "note": "Source preserved.",
        }
        invalid_sources = ("derived/missing.mp4", "../outside.mp4", str(self.video.resolve()), None)
        write_json(self.derived / "playback.json", {
            "schema_version": "vln-playback-0.1",
            "videos": [video] + [dict(video, source_path=source) for source in invalid_sources]
            + [None, "not an object", {}, {"path": None}],
        })
        for method in (self.catalog.summary, self.catalog.detail):
            with self.subTest(method=method.__name__):
                self.assertEqual(method(RUN_ID, self.session)["playback"], {
                    "schema_version": "vln-playback-0.1", "videos": [video],
                })

    def test_absent_or_invalid_playback_does_not_break_raw_session(self):
        path = self.derived / "playback.json"
        for content in (None, "{broken json", "[]", "null", '{"videos": {}}'):
            with self.subTest(content=content):
                if content is not None:
                    path.write_text(content, encoding="utf-8")
                self.assertEqual(self.catalog.sessions(), {RUN_ID: self.session})
                row = self.catalog.detail(RUN_ID, self.session)
                self.assertEqual(row["files"], self.manifest["files"])
                self.assertEqual(row["playback"], {
                    "schema_version": "vln-playback-0.1", "videos": [],
                })

    def test_detail_keeps_valid_events_around_malformed_lines(self):
        events = [{"type": "start", "timestamp": 1}, {"type": "stop", "timestamp": 2}]
        (self.session / "events.jsonl").write_text(
            json.dumps(events[0]) + "\nnot json\n\n" + json.dumps(events[1]) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(self.catalog.detail(RUN_ID, self.session)["events"], events)


class SafeFileTests(ReplayFixture):
    def test_existing_relative_file(self):
        self.assertEqual(safe_file(self.session, "derived/head_rgb.mp4"), self.video.resolve())

    def test_unsafe_paths_are_rejected_even_if_normalization_would_stay_inside(self):
        for relative in (
            "../outside.mp4", "/absolute.mp4", str(self.video.resolve()),
            "C:/outside.mp4", "C:outside.mp4", "\\\\server\\share\\video.mp4",
            "derived\\head_rgb.mp4", "derived/../derived/head_rgb.mp4",
            "derived/head_rgb.mp4\x00",
        ):
            with self.subTest(relative=relative):
                with self.assertRaises(ValueError):
                    safe_file(self.session, relative)

    def test_missing_files_and_directories_are_not_served(self):
        for relative in ("derived/missing.mp4", "derived"):
            with self.subTest(relative=relative):
                with self.assertRaises(FileNotFoundError):
                    safe_file(self.session, relative)

    def test_symlink_cannot_escape_session(self):
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"private")
        self.make_symlink(self.derived / "outside.mp4", outside)
        with self.assertRaises(ValueError):
            safe_file(self.session, "derived/outside.mp4")


class HttpReplayTests(ReplayFixture):
    def setUp(self):
        super().setUp()
        self.static = self.base / "static"
        self.static.mkdir()
        self.index = b"<!doctype html><title>Offline replay fixture</title>"
        (self.static / "index.html").write_bytes(self.index)
        handler = make_handler(self.catalog, self.static)
        handler.log_message = lambda *_args: None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.url = f"/files/{RUN_ID}/derived/head_rgb.mp4"

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method="GET", path=None, headers=None):
        if method == "HEAD":
            # HTTPResponse.read() always discards a HEAD body. Inspect the wire
            # so accidentally written entity bytes cannot make this test pass.
            lines = [f"HEAD {path or self.url} HTTP/1.1", "Host: 127.0.0.1", "Connection: close"]
            lines.extend(f"{name}: {value}" for name, value in (headers or {}).items())
            with socket.create_connection(self.server.server_address, timeout=5) as connection:
                connection.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
                chunks = []
                while chunk := connection.recv(65536):
                    chunks.append(chunk)
            raw_headers, body = b"".join(chunks).split(b"\r\n\r\n", 1)
            status_line, raw_headers = raw_headers.split(b"\r\n", 1)
            parsed_headers = http.client.parse_headers(io.BytesIO(raw_headers + b"\r\n\r\n"))
            return int(status_line.split()[1]), dict(parsed_headers.items()), body
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            connection.request(method, path or self.url, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_full_video_has_length_mime_and_range_support(self):
        status, headers, body = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(body, self.payload)
        self.assertEqual(headers["Content-Length"], str(len(self.payload)))
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertNotIn("Content-Range", headers)

    def test_closed_open_and_suffix_byte_ranges(self):
        size = len(self.payload)
        ranges = (
            ("bytes=0-0", 0, 0),
            ("bytes=100-999", 100, 999),
            (f"bytes={size - 11}-", size - 11, size - 1),
            ("bytes=-17", size - 17, size - 1),
            (f"bytes={size - 5}-{size + 500}", size - 5, size - 1),
            (f"bytes=-{size + 100}", 0, size - 1),
        )
        for requested, start, end in ranges:
            with self.subTest(range=requested):
                status, headers, body = self.request(headers={"Range": requested})
                self.assertEqual(status, 206)
                self.assertEqual(body, self.payload[start:end + 1])
                self.assertEqual(headers["Content-Length"], str(end - start + 1))
                self.assertEqual(headers["Content-Range"], f"bytes {start}-{end}/{size}")
                self.assertEqual(headers["Accept-Ranges"], "bytes")
                self.assertEqual(headers["Content-Type"], "video/mp4")

    def test_invalid_or_unsatisfiable_ranges_return_416(self):
        size = len(self.payload)
        for requested in (
            f"bytes={size}-", f"bytes={size + 1}-{size + 20}",
            "bytes=5-4", "bytes=-0", "bytes=", "bytes=-", "bytes=abc-def",
            "bytes=0-1,3-4", "items=0-1", "bytes=+0-1", "bytes=0--1",
        ):
            with self.subTest(range=requested):
                status, headers, body = self.request(headers={"Range": requested})
                self.assertEqual(status, 416)
                self.assertEqual(headers["Content-Range"], f"bytes */{size}")
                self.assertEqual(headers["Accept-Ranges"], "bytes")
                self.assertEqual(int(headers["Content-Length"]), len(body))

    def test_empty_file_supports_full_get_but_no_satisfiable_range(self):
        (self.derived / "empty.mp4").write_bytes(b"")
        path = f"/files/{RUN_ID}/derived/empty.mp4"
        status, headers, body = self.request(path=path)
        self.assertEqual((status, headers["Content-Length"], body), (200, "0", b""))
        for requested in ("bytes=0-0", "bytes=0-", "bytes=-1"):
            with self.subTest(range=requested):
                status, headers, _body = self.request(path=path, headers={"Range": requested})
                self.assertEqual(status, 416)
                self.assertEqual(headers["Content-Range"], "bytes */0")

    def test_video_get_and_range_never_use_path_read_bytes(self):
        original_open = Path.open
        test_case = self
        read_sizes = []

        class BoundedReader:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def read(self, size=-1):
                test_case.assertGreater(size, 0, "unbounded file read")
                test_case.assertLessEqual(size, 1024 * 1024, "video chunk exceeds 1 MiB")
                read_sizes.append(size)
                return self.stream.read(size)

        def guarded_open(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            mode = args[0] if args else kwargs.get("mode", "r")
            return BoundedReader(stream) if path == self.video and mode == "rb" else stream

        with patch.object(Path, "read_bytes", side_effect=AssertionError("video must stream")), \
                patch.object(Path, "open", guarded_open):
            self.assertEqual(self.request()[2], self.payload)
            self.assertGreaterEqual(len(read_sizes), 3)
            status, _headers, body = self.request(headers={"Range": "bytes=99-199"})
            self.assertEqual((status, body), (206, self.payload[99:200]))
            reads_before_head = len(read_sizes)
            self.assertEqual(self.request(method="HEAD")[0], 200)
            self.assertEqual(len(read_sizes), reads_before_head)

    def test_head_video_ignores_range_and_describes_full_get(self):
        for requested in (None, "bytes=0-3", "bytes=bogus", f"bytes={len(self.payload)}-"):
            with self.subTest(range=requested):
                status, headers, body = self.request(
                    method="HEAD", headers={} if requested is None else {"Range": requested},
                )
                self.assertEqual((status, body), (200, b""))
                self.assertEqual(headers["Content-Length"], str(len(self.payload)))
                self.assertEqual(headers["Content-Type"], "video/mp4")
                self.assertEqual(headers["Accept-Ranges"], "bytes")
                self.assertNotIn("Content-Range", headers)

    def test_api_list_and_detail_include_playback_without_mutating_manifest(self):
        write_json(self.derived / "playback.json", {
            "videos": [{"path": "derived/head_rgb.mp4", "stream": "head"}],
        })
        status, headers, body = self.request(path="/api/runs")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["Content-Type"])
        listing = json.loads(body)
        self.assertEqual(len(listing["runs"]), 1)
        status, _headers, body = self.request(path=f"/api/runs/{RUN_ID}")
        self.assertEqual(status, 200)
        for row in (listing["runs"][0], json.loads(body)):
            self.assertEqual(row["files"], self.manifest["files"])
            self.assertEqual(row["playback"]["videos"][0]["path"], "derived/head_rgb.mp4")

    def test_head_api_static_and_errors_match_get_headers_without_body(self):
        for path in (
            "/api/runs", f"/api/runs/{RUN_ID}", "/", "/index.html", "/unknown",
            "/api/runs/missing", "/files/missing/video.mp4",
            f"/files/{RUN_ID}/derived/missing.mp4",
        ):
            with self.subTest(path=path):
                get_status, get_headers, get_body = self.request(path=path)
                head_status, head_headers, head_body = self.request(method="HEAD", path=path)
                self.assertEqual(head_status, get_status)
                self.assertEqual(head_body, b"")
                self.assertEqual(head_headers["Content-Length"], str(len(get_body)))
                for name in ("Content-Type", "Cache-Control", "Accept-Ranges"):
                    self.assertEqual(head_headers.get(name), get_headers.get(name))

    def test_file_url_decodes_safe_spaces(self):
        (self.derived / "head camera.mp4").write_bytes(b"spaced name")
        status, _headers, body = self.request(path=f"/files/{RUN_ID}/derived/head%20camera.mp4")
        self.assertEqual((status, body), (200, b"spaced name"))

    def test_file_endpoint_rejects_encoded_unsafe_paths(self):
        for relative in (
            "../episode.json", "derived/../episode.json", str(self.video.resolve()),
            "C:/outside.mp4", "derived\\head_rgb.mp4", "derived/head_rgb.mp4\x00",
        ):
            with self.subTest(relative=relative):
                status, _headers, body = self.request(path=f"/files/{RUN_ID}/{quote(relative, safe='')}")
                self.assertEqual(status, 404)
                self.assertIn("error", json.loads(body))

    def test_file_endpoint_rejects_symlink_escape(self):
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"must never leave the session")
        self.make_symlink(self.derived / "outside.mp4", outside)
        status, _headers, body = self.request(path=f"/files/{RUN_ID}/derived/outside.mp4")
        self.assertEqual(status, 404)
        self.assertNotIn(b"must never leave", body)

    def test_unready_session_is_hidden_from_api_and_files(self):
        (self.session / "CPFS_READY").unlink()
        self.assertEqual(json.loads(self.request(path="/api/runs")[2])["runs"], [])
        self.assertEqual(self.request(path=f"/api/runs/{RUN_ID}")[0], 404)
        self.assertEqual(self.request()[0], 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
