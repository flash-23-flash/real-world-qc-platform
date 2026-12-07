"""Regression: data platform reads MCAP frames without QC/annotation writes."""
import json
import unittest

from test_timeline_server import HTTPTests
from timeline_server import Catalog, TimelineHTTPServer


class DataReplayHTTPTests(HTTPTests):
    def setUp(self):
        super().setUp()
        self.server.entry = "data.html"

    def test_data_entry_and_no_qc_assets(self):
        for path in ("/", "/index.html", "/timeline", "/timeline.html", "/data.html"):
            status, body, _ = self.get(path)
            self.assertEqual(status, 200, path)
            self.assertIn(b'id="cameras"', body)
            self.assertIn(b'id="seek"', body)
            self.assertIn(b'/timeline.js', body)
            self.assertNotIn(b'id="annotation-panel"', body)
            self.assertNotIn(b'qc_workbench.js', body)
            self.assertNotIn(b'timeline_annotations.js', body)
        for path in ("/qc.html", "/qc_platform.js", "/qc_workbench.js", "/timeline_annotations.js"):
            self.assertEqual(self.get(path)[0], 404)

    def test_no_sidecar_writes(self):
        _, body, _ = self.get("/api/timeline/health")
        health = json.loads(body)
        self.assertEqual(health["entry"], "data.html")
        self.assertFalse(health["qc_enabled"])
        self.assertFalse(health["annotations_enabled"])
        for path in ("/api/timeline/test_run/annotation", "/api/timeline/test_run/qc/document"):
            self.assertEqual(self.get(path, method="POST")[0], 403)

    def test_mcap_image_works_without_exported_mp4(self):
        _, body, _ = self.get("/api/timeline/test_run")
        image = next(t for t in json.loads(body)["topics"] if t["kind"] == "image")
        _, body, _ = self.get("/api/timeline/test_run/snapshot?t=2&topics=" + image["id"])
        sample = json.loads(body)["samples"][0]
        self.assertEqual(sample["status"], "ok")
        image_url = sample.get("image_url")
        self.assertIsNotNone(image_url)
        status, data, headers = self.get(image_url)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertTrue(data.startswith(b"\xff\xd8"))

    def test_data_platform_rejects_sidecar_configuration(self):
        catalog = Catalog(self.root, self.cache, self.static)
        # Only check configuration, without creating or writing a sidecar.
        catalog.qc = object()
        with self.assertRaisesRegex(ValueError, "must not enable"):
            TimelineHTTPServer(("127.0.0.1", 0), catalog, entry="data.html")


if __name__ == "__main__":
    unittest.main()
