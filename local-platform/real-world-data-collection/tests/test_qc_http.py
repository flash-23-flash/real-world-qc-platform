import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen

from test_timeline_index import make_fixture
from timeline_index import build_index
from timeline_server import Catalog, TimelineHTTPServer


class QCHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.session = make_fixture(root)
        self.cache = root / ".cache"
        build_index(self.session, self.cache, lambda _: None)
        self.qc = root.parent / (root.name + "-qc")
        self.server = TimelineHTTPServer(("127.0.0.1", 0), Catalog(root, self.cache, Path(__file__).parent / "replay_static", qc_root=self.qc))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.base = "http://127.0.0.1:" + str(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(2); self.temp.cleanup()

    def call(self, path, body=None, token=None):
        headers = {"Origin": self.base, "Content-Type": "application/json"} if body is not None else {}
        if token: headers["X-Annotation-Token"] = token
        req = Request(self.base + path, data=(json.dumps(body).encode() if body is not None else None), headers=headers, method="POST" if body is not None else "GET")
        with urlopen(req, timeout=10) as response: return json.loads(response.read())

    def test_document_scan_and_review(self):
        auth = self.call("/api/timeline/test_run/annotation")
        token = auth["csrf_token"]
        report = self.call("/api/timeline/test_run/qc/scan", {"mode": "sampled"}, token)["report"]
        self.assertIn(report["overall_status"], {"fail", "needs_review"})
        document = {"expected_version": 0, "document": {"status": "approved", "segments": [{"id": "s", "task_type": "PointNav", "nav_start": 0, "nav_stop": 2, "quality": "normal", "status": "approved"}]}}
        saved = self.call("/api/timeline/test_run/qc/document", document, token)
        self.assertEqual(saved["version"], 1)
        self.assertEqual(self.call("/api/timeline/test_run/qc/report")["report"]["schema_version"], "vln-qc-report/1")

    def test_profile_sidecar(self):
        self.assertEqual(self.call("/api/timeline/qc/profile")["profile"]["name"], "vln-default")

    def test_workbench_assets(self):
        with urlopen(self.base + "/qc.html") as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b"qc_platform.js", response.read())
        with urlopen(self.base + "/qc_platform.js") as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b"qc-only-platform", response.read())
        with urlopen(self.base + "/qc_workbench.js") as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b"qc-workbench", response.read())
        with urlopen(self.base + "/qc_workbench.css") as response:
            self.assertEqual(response.status, 200)


if __name__ == "__main__": unittest.main()
