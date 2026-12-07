import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from test_timeline_index import make_fixture
from timeline_index import build_index
from timeline_server import Catalog, TimelineHTTPServer, chronological_key


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.session = make_fixture(self.root)
        self.cache = self.root / ".cache"
        build_index(self.session, self.cache, lambda _: None)
        self.static = Path(__file__).parent / "replay_static"
        self.server = TimelineHTTPServer(("127.0.0.1", 0), Catalog(self.root, self.cache, self.static))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.temp.cleanup()

    def get(self, path, headers=None, method=None):
        request = Request(self.url + path, headers=headers or {}, method=method)
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, response.read(), dict(response.headers)
        except HTTPError as response:
            return response.code, response.read(), dict(response.headers)

    def test_list_info_and_snapshot(self):
        status, body, _ = self.get("/api/timeline/sessions")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["storage_mode"], "local")
        self.assertEqual(data["sessions"][0]["status"], "ready")
        _, body, _ = self.get("/api/timeline/test_run")
        topic = next(t for t in json.loads(body)["topics"] if t["topic"] == "/odom")
        status, body, _ = self.get("/api/timeline/test_run/snapshot?t=2&topics="+topic["id"])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["samples"][0]["t"], 2)

    def test_bounds_and_unknown_endpoints(self):
        for path, status in [
            ("/api/timeline/test_run/snapshot?t=nan&topics=x", 400),
            ("/api/timeline/test_run/snapshot?t=-1&topics=x", 400),
            ("/api/timeline/nope", 404),
            ("/api/timeline/../../credentials.json", 404),
            ("/%2e%2e/credentials.json", 404),
            ("/timeline_index.py", 404),
            ("/api/timeline/test_run/image?sample=1", 400),
        ]:
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], status)

    def test_readonly_and_host_and_static(self):
        self.assertEqual(self.get("/api/timeline/sessions", method="POST")[0], 405)
        self.assertEqual(self.get("/api/timeline/sessions", headers={"Host": "evil.example"})[0], 403)
        status, body, headers = self.get("/api/timeline/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["read_only"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.get("/timeline.js")[0], 200)

    def test_legacy_video_not_misreported_as_downloading(self):
        old = self.root / "raw/robot/2026-09-21/run_old"
        old.mkdir(parents=True)
        (old / "episode.json").write_text(json.dumps({"started_at": "2026-09-21T08:00:00Z"}))
        (old / "preview.mp4").write_bytes(b"synthetic placeholder not used for decode")
        missing = self.root / "raw/robot/2026-09-22/rec_new"
        missing.mkdir(parents=True)
        (missing / "episode.json").write_text(json.dumps({"started_at": "2026-09-22T08:00:00Z"}))
        catalog = self.server.catalog
        rows = catalog.list_sessions()["sessions"]
        self.assertEqual(rows[0]["id"], "rec_new")
        self.assertEqual(next(r["status"] for r in rows if r["id"] == "run_old"), "video_only")
        self.assertEqual(next(r["status"] for r in rows if r["id"] == "rec_new"), "raw_unavailable")
        (self.root / "download_status.json").write_text(json.dumps({"run_id": "rec_new", "event": "downloading", "completed_bytes": 1, "total_bytes": 2}))
        rows = catalog.list_sessions()["sessions"]
        self.assertEqual(next(r["status"] for r in rows if r["id"] == "rec_new"), "copying")
        self.assertEqual(next(r["status"] for r in rows if r["id"] == "run_old"), "video_only")

    def test_legacy_video_inventory_and_confined_range_stream(self):
        old = self.root / "raw/robot/2026-09-21/run_video"
        old.mkdir(parents=True)
        (old / "episode.json").write_text(json.dumps({"started_at": "2026-09-21T08:00:00Z"}))
        derived = old / "derived"
        derived.mkdir()
        payload = bytes(range(256)) * 8
        (derived / "head_rgb.mp4").write_bytes(payload)
        (derived / "secret.mp4").write_bytes(b"not in the known legacy allowlist")
        status, body, headers = self.get("/api/timeline/run_video/videos")
        self.assertEqual(status, 200)
        self.assertEqual([v["path"] for v in json.loads(body)["videos"]], ["derived/head_rgb.mp4"])
        status, body, headers = self.get("/api/timeline/run_video/video?path=derived%2Fhead_rgb.mp4", headers={"Range": "bytes=10-29"})
        self.assertEqual(status, 206)
        self.assertEqual(body, payload[10:30])
        self.assertEqual(headers["Content-Range"], f"bytes 10-29/{len(payload)}")
        status, body, headers = self.get("/api/timeline/run_video/video?path=derived%2Fsecret.mp4")
        self.assertEqual(status, 404)
        status, body, headers = self.get("/api/timeline/run_video/video?path=derived%2F..%2Fepisode.json")
        self.assertEqual(status, 404)
        status, body, headers = self.get("/api/timeline/run_video/video?path=derived%2Fhead_rgb.mp4", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(int(headers["Content-Length"]), len(payload))

    def test_chronological_sort_normalizes_timezones(self):
        earlier = {"id": "zzzz", "started_at": "2026-09-22T09:00:00+08:00"}
        later = {"id": "aaaa", "started_at": "2026-09-22T02:00:00Z"}
        unknown = {"id": "unknown", "started_at": None}
        self.assertEqual(sorted([unknown, earlier, later], key=chronological_key, reverse=True), [later, earlier, unknown])


if __name__ == "__main__":
    unittest.main()
