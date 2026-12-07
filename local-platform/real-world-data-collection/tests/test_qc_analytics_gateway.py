"""Standalone analytics tests use only isolated loopback fixture servers."""
import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import ipaddress
import json
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import deploy_qc_analytics_standalone as deploy
from qc_analytics_gateway import AnalyticsHandler, AnalyticsServer, analytics_path


HOST = "qc.example.invalid:43195"


class Backend(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.requests.append((self.command, self.path))
        path = urlsplit(self.path).path
        if path == "/api/timeline/health":
            body = json.dumps({"ok": True, "qc_enabled": True,
                               "read_only": True, "entry": "qc.html"}).encode()
            typ = "application/json"
        elif path == "/qc_analytics.html":
            body = b'<html><head></head><header><a href="/">Back to QC</a></header></html>'
            typ = "text/html; charset=utf-8"
        else:
            body = b'{"summary":{"records":138}}'
            typ = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class AnalyticsGatewayTests(unittest.TestCase):
    def setUp(self):
        for name in ("log_message", "log_request"):
            mocker = patch.object(AnalyticsHandler, name, lambda *args: None)
            mocker.start()
            self.addCleanup(mocker.stop)
        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        self.backend.requests = []
        self.gateway = AnalyticsServer(("127.0.0.1", 0), self.backend.server_port,
                                       ["127.0.0.0/8"], [HOST])
        for server in (self.backend, self.gateway):
            thread = threading.Thread(target=server.serve_forever,
                                      kwargs={"poll_interval": .01}, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def request(self, path="/", method="GET", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=3)
        try:
            conn.request(method, path, headers={"Host": HOST, **(headers or {})})
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def test_root_renders_dashboard_and_back_link_leaves_analytics(self):
        code, body, headers = self.request("/?start=2026-10-01")
        self.assertEqual(code, 200)
        self.assertIn(b'href="http://qc.example.invalid:43194/"', body)
        self.assertIn(("GET", "/qc_analytics.html?start=2026-10-01"), self.backend.requests)
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_head_matches_root_get_length_without_body(self):
        get = self.request()
        head = self.request(method="HEAD")
        self.assertEqual(head[:2], (200, b""))
        self.assertEqual(int(head[2]["Content-Length"]), len(get[1]))

    def test_analytics_api_and_assets_are_available(self):
        for path in ("/index.html", "/qc_analytics.html", "/qc_analytics.js",
                     "/qc_analytics.css", "/api/qc/analytics?start=2026-10-01"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 200)

    def test_qc_raw_robot_and_unknown_routes_are_unreachable(self):
        for path in ("/qc.html", "/api/timeline/sessions", "/api/qc/workflow",
                     "/api/timeline/run/image", "/api/timeline/run/qc/document",
                     "/api/record/start", "/../qc_analytics.html", "/%2e%2e/qc_analytics.html",
                     "/api/qc/analytics/", "//evil.test/qc_analytics.html"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.backend.requests, [])

    def test_all_writes_are_denied_before_backend(self):
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"):
            with self.subTest(method=method):
                self.assertEqual(self.request("/api/qc/analytics", method)[0], 405)
        self.assertEqual(self.backend.requests, [])

    def test_real_peer_acl_cannot_be_forged(self):
        self.gateway.networks = (ipaddress.ip_network("PRIVATE_NETWORK_HOST/16"),)
        code, body, _ = self.request(headers={"X-Forwarded-For": "PRIVATE_NETWORK_HOST"})
        self.assertEqual(code, 403)
        self.assertIn(b"Company network access only", body)
        self.assertEqual(self.backend.requests, [])

    def test_wrong_host_cannot_access(self):
        self.assertEqual(self.request(headers={"Host": "qc.example.invalid:43194"})[0], 403)
        self.assertEqual(self.backend.requests, [])


class DeploymentContractTests(unittest.TestCase):
    def test_remote_program_compiles_and_success_does_not_exit_in_rollback(self):
        tree = ast.parse(deploy.REMOTE)
        self.assertFalse(any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                             and node.func.id == "SystemExit" for node in ast.walk(tree)))
        self.assertTrue(isinstance(tree.body[-1], ast.Expr))
        self.assertIn('"public_verification_required": True', deploy.REMOTE)

    def test_self_contained_isolated_payload(self):
        self.assertEqual(set(deploy.FILES), {"qc_analytics_gateway.py", "qc_share_proxy.py",
                                            "start_qc_analytics_standalone.sh"})
        self.assertTrue(deploy.REMOTE_DIR.endswith("/analytics_standalone"))
        self.assertTrue(all(path.is_file() for path in deploy.FILES.values()))
        self.assertIn("backend_ready()", deploy.REMOTE)
        self.assertIn('probe.bind(("PRIVATE_NETWORK_HOST", 43195))', deploy.REMOTE)

    def test_path_policy_and_qc_origin_configuration(self):
        self.assertFalse(analytics_path("/api/qc/analytics", "POST"))
        self.assertFalse(analytics_path("/qc_analytics.html#x", "GET"))
        for url in ("javascript:alert(1)", "//evil.test", "http://x/y", "http://u:p@x/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                AnalyticsServer(("127.0.0.1", 0), 8096, ["127.0.0.0/8"], qc_url=url)


if __name__ == "__main__":
    unittest.main()
