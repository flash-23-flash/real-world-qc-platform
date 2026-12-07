"""Isolated loopback HTTP/security tests; never touches robot or CPFS data."""
import http.client
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from qc_share_proxy import (MAX_REQUEST_BODY, QCShareHandler, QCShareServer,
                            allowed_path, share_html)


HOST = "qc.example.invalid:43194"
TOKEN = "isolated-test-token-not-a-secret"
HEALTH = {"ok": True, "read_only": True, "annotations_enabled": True,
          "qc_enabled": True, "entry": "qc.html"}
HTML = b'''<!doctype html><html><head><title>QC</title></head><body><header>
<a href="http://127.0.0.1:8093/">Private replay</a>
<a id="storage-switch" href='http://localhost:8094/'>Private QC</a>
<a href="/qc.html">Team QC</a></header></body></html>'''


class FakeBackend(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_value(self, code, value, typ="application/json", extra=None):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(body)))
        for key, val in (extra or {}).items():
            self.send_header(key, val)
        self.end_headers()
        self.wfile.write(body)

    def remember(self, raw=b""):
        self.server.state["requests"].append((self.command, self.path, dict(self.headers), raw))

    def do_GET(self):
        self.remember()
        path = urlsplit(self.path).path
        if path == "/api/timeline/health":
            self.send_value(self.server.state["health_status"], self.server.state["health"])
        elif path in {"/", "/index.html", "/timeline.html", "/qc.html"}:
            self.send_value(200, HTML, "text/html; charset=utf-8")
        elif path == "/api/timeline/run/video":
            if self.headers.get("Range") == "bytes=2-5":
                self.send_value(206, b"2345", "video/mp4",
                                {"Accept-Ranges": "bytes", "Content-Range": "bytes 2-5/10"})
            else:
                self.send_value(200, b"0123456789", "video/mp4")
        else:
            self.send_value(200, {"ok": True, "csrf_token": TOKEN,
                                  "revision": self.server.state["revision"]})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.remember(raw)
        expected_origin = f"http://127.0.0.1:{self.server.server_port}"
        if (self.headers.get("X-Annotation-Token") != TOKEN
                or self.headers.get("Origin") != expected_origin
                or self.headers.get("Sec-Fetch-Site") != "same-origin"):
            self.send_value(403, {"error": "Backend token/origin validation failed"})
            return
        if self.server.state["conflict"]:
            self.send_value(409, {"error": "Revision conflict", "current": {"version": 9}})
            return
        if self.path.endswith("/scan"):
            self.send_value(202, {"job": {"status": "queued"}})
            return
        self.server.state["revision"] += 1
        self.send_value(200, {"ok": True, "version": self.server.state["revision"]})


class QCGatewayTests(unittest.TestCase):
    def test_complete_routes_only_same_origin_authorized_post(self):
        self.assertTrue(allowed_path("/api/timeline/run/qc/complete", "POST"))
        self.assertFalse(allowed_path("/api/timeline/run/qc/complete", "GET"))
        self.assertFalse(allowed_path("/api/timeline/run/qc/complete?bypass=1", "POST"))
        self.assertEqual(self.write("/api/timeline/run/qc/complete")[0], 200)
        self.assertEqual(self.write("/api/timeline/run/qc/complete", replace={"Origin": "http://evil.test"})[0], 403)
        self.assertEqual(self.write("/api/timeline/run/qc/complete", replace={"X-Annotation-Token": "wrong-token"})[0], 403)

    def test_taxonomy_is_read_only_public_asset(self):
        self.assertTrue(allowed_path("/objectnav_categories.json", "GET"))
        self.assertTrue(allowed_path("/objectnav_categories.json", "HEAD"))
        self.assertFalse(allowed_path("/objectnav_categories.json", "POST"))
        self.assertEqual(self.request("/objectnav_categories.json")[0], 200)

    def setUp(self):
        for attr in ("log_message", "log_request"):
            mocked = patch.object(QCShareHandler, attr, lambda *a: None)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.state = {"requests": [], "health": dict(HEALTH), "health_status": 200,
                      "revision": 0, "conflict": False}
        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)
        self.backend.daemon_threads = True
        self.backend.state = self.state
        self.gateway = QCShareServer(("127.0.0.1", 0), self.backend.server_port,
                                     ["127.0.0.0/8"], [HOST])
        self.threads = []
        for server in (self.backend, self.gateway):
            thread = threading.Thread(target=server.serve_forever,
                                      kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            self.threads.append(thread)
        self.addCleanup(self.shutdown)

    def shutdown(self):
        for server in (self.gateway, self.backend):
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(2)

    def request(self, path="/", method="GET", headers=(), body=b"", hosts=(HOST,)):
        conn = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=5)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for host in hosts:
                conn.putheader("Host", host)
            for key, val in headers:
                conn.putheader(key, val)
            conn.endheaders(body)
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def write(self, path="/api/timeline/run/qc/document", *, replace=None, extra=(),
              body=b'{"document":{"status":"draft"}}', hosts=(HOST,)):
        headers = {"Origin": "http://" + hosts[0], "Sec-Fetch-Site": "same-origin",
                   "X-Annotation-Token": TOKEN, "Content-Type": "application/json",
                   "Content-Length": str(len(body))}
        for key, val in (replace or {}).items():
            if val is None:
                headers.pop(key, None)
            else:
                headers[key] = val
        return self.request(path, "POST", list(headers.items()) + list(extra), body, hosts)

    def test_html_is_shared_and_private_links_hidden(self):
        status, body, headers = self.request()
        self.assertEqual(status, 200)
        self.assertNotIn(b"localhost", body)
        self.assertNotIn(b"127.0.0.1", body)
        self.assertIn(b'id="storage-switch"', body)
        self.assertIn(b"#storage-switch{display:none!important}", body)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_actual_peer_denied_despite_forged_forwarded_headers(self):
        self.gateway.networks = (ipaddress.ip_network("PRIVATE_NETWORK_HOST/16"),)
        code, _, _ = self.request(headers=[("X-Forwarded-For", "PRIVATE_NETWORK_HOST"),
                                           ("X-Real-IP", "PRIVATE_NETWORK_HOST")])
        self.assertEqual(code, 403)
        self.assertEqual(self.state["requests"], [])
        self.assertEqual(self.write()[0], 403)

    def test_invalid_missing_duplicate_host_denied(self):
        for hosts in ((), ("evil.example:43194",), (HOST, HOST),
                      ("qc.example.invalid:43193",), ("qc.example.invalid",)):
            with self.subTest(hosts=hosts):
                self.assertEqual(self.request(hosts=hosts)[0], 403)
        self.assertEqual(self.state["requests"], [])

    def test_correct_post_preserves_token_and_translates_validated_origin(self):
        code, raw, _ = self.write()
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["version"], 1)
        method, path, headers, body = self.state["requests"][-1]
        self.assertEqual((method, path), ("POST", "/api/timeline/run/qc/document"))
        self.assertEqual(headers["Origin"], f"http://127.0.0.1:{self.backend.server_port}")
        self.assertEqual(headers["Host"], f"127.0.0.1:{self.backend.server_port}")
        self.assertEqual(headers["X-Annotation-Token"], TOKEN)
        self.assertEqual(headers["Sec-Fetch-Site"], "same-origin")
        self.assertEqual(json.loads(body)["document"]["status"], "draft")

    def test_backend_rejects_wrong_token_gateway_does_not_invent_one(self):
        code, raw, _ = self.write(replace={"X-Annotation-Token": "wrong-token"})
        self.assertEqual(code, 403)
        self.assertIn(b"Backend token", raw)
        self.assertEqual(self.state["revision"], 0)

    def test_csrf_invalid_or_missing_origin_rejected_before_backend(self):
        for origin in (None, "null", "https://" + HOST, "http://evil.example:43194",
                       "http://" + HOST + "/", "http://127.0.0.1:8096"):
            with self.subTest(origin=origin):
                self.assertEqual(self.write(replace={"Origin": origin})[0], 403)
        self.assertEqual(self.state["requests"], [])

    def test_duplicate_security_headers_rejected(self):
        for key, value, expected in (("Origin", "http://" + HOST, 403),
                                     ("X-Annotation-Token", TOKEN, 403),
                                     ("Sec-Fetch-Site", "same-origin", 403),
                                     ("Content-Type", "application/json", 415)):
            with self.subTest(key=key):
                self.assertEqual(self.write(extra=[(key, value)])[0], expected)
        self.assertEqual(self.state["requests"], [])

    def test_cross_site_fetch_metadata_rejected(self):
        for value in ("cross-site", "same-site", "none", "", "same-origin, cross-site"):
            self.assertEqual(self.write(replace={"Sec-Fetch-Site": value})[0], 403)
        self.assertEqual(self.state["requests"], [])

    def test_absent_fetch_metadata_supported_for_plain_http_browser(self):
        self.assertEqual(self.write(replace={"Sec-Fetch-Site": None})[0], 200)

    def test_empty_or_missing_token_rejected(self):
        for token in (None, "", "x" * 1025):
            self.assertEqual(self.write(replace={"X-Annotation-Token": token})[0], 403)
        self.assertEqual(self.state["requests"], [])

    def test_json_content_type_required(self):
        for typ in (None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            self.assertEqual(self.write(replace={"Content-Type": typ})[0], 415)
        self.assertEqual(self.state["requests"], [])
        self.assertEqual(self.write(replace={"Content-Type": "application/json; charset=utf-8"})[0], 200)

    def test_duplicate_or_missing_content_length_and_transfer_encoding_rejected(self):
        for replace, extra in (({"Content-Length": None}, []),
                               ({"Content-Length": "-1"}, []),
                               ({"Content-Length": "abc"}, []),
                               ({"Content-Length": "1, 1"}, []),
                               ({}, [("Content-Length", "33")]),
                               ({}, [("Transfer-Encoding", "chunked")]),
                               ({}, [("Transfer-Encoding", "")]),
                               ({}, [("Expect", "100-continue")])):
            with self.subTest(replace=replace, extra=extra):
                self.assertEqual(self.write(replace=replace, extra=extra)[0], 411)
        self.assertEqual(self.state["requests"], [])

    def test_size_limits_checked_before_reading_body(self):
        for size in (0, MAX_REQUEST_BODY + 1):
            self.assertEqual(self.write(replace={"Content-Length": str(size)}, body=b"")[0], 413)
        self.assertEqual(self.state["requests"], [])

    def test_invalid_json_non_object_and_bad_unicode_rejected(self):
        for raw in (b"{", b"[]", b"null", b'"hello"', b"\xff"):
            with self.subTest(raw=raw):
                self.assertEqual(self.write(body=raw)[0], 400)
        self.assertEqual(self.state["requests"], [])

    def test_post_whitelist_and_async_scan(self):
        for action in ("document", "report", "versions", "scan"):
            with self.subTest(action=action):
                self.assertEqual(self.write("/api/timeline/run/qc/" + action)[0],
                                 202 if action == "scan" else 200)
        self.assertEqual(self.write("/api/timeline/run/annotation")[0], 200)

    def test_global_profile_robot_controls_raw_download_and_workflow_writes_denied(self):
        for path in ("/api/timeline/qc/profile", "/api/record/start", "/api/stop",
                     "/api/timeline/run/raw", "/api/timeline/run/qc/document/extra",
                     "/api/timeline/run/qc/document?write=1", "/api/qc/workflow",
                     "/api/qc/workflow/session/run", "/api/qc/scans/run"):
            with self.subTest(path=path):
                self.assertEqual(self.write(path)[0], 405)
        self.assertEqual(self.state["requests"], [])

    def test_get_whitelist_has_preview_annotation_qc_and_team_workflow(self):
        paths = ["/qc.html", "/qc_platform.js", "/qc_workbench.js", "/qc_workbench.css",
                 "/timeline.html", "/timeline.js", "/timeline.css", "/timeline_annotations.js",
                 "/qc_collaboration.js", "/qc_collaboration.css", "/api/timeline/sessions",
                 "/api/timeline/run", "/api/timeline/run/info", "/api/timeline/run/annotation",
                 "/api/timeline/run/annotation-history", "/api/timeline/run/qc",
                 "/api/timeline/run/qc/document", "/api/timeline/run/qc/report",
                 "/api/timeline/run/qc/history", "/api/timeline/run/qc/versions",
                 "/api/timeline/qc/profile", "/api/timeline/qc/versions",
                 "/api/timeline/qc/versions/v1", "/api/timeline/annotations/export",
                 "/api/qc/workflow", "/api/qc/workflow/session/run", "/api/qc/jobs/j1",
                 "/api/qc/scans/run", "/api/timeline/run/snapshot?t=1&topics=head"]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 200)

    def test_read_unknown_path_scan_get_and_traversal_denied(self):
        paths = ["/api/timeline/run/qc/scan", "/api/admin", "/files/raw.mcap",
                 "/api/timeline/run/raw", "/api/timeline/run/download", "/credentials.json",
                 "/api/timeline/run/qc/document/extra", "/api/qc/workflow/session/",
                 "/%2e%2e/qc.html", "/%252e%252e/qc.html", "/api/timeline/run%5cdir/image",
                 "/api/timeline/%00/image", "/qc.html#fragment", "/qc.html%ZZ",
                 "http://evil.example/qc.html", "/api/qc/jobs/../workflow",
                 "/api/timeline/run/qc/document/", "/api/timeline/run/%2e%2e",
                 "/qc.html?" + "&".join(f"a{i}=1" for i in range(41))]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.state["requests"], [])

    def test_other_methods_denied_without_contacting_backend(self):
        for method in ("PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"):
            with self.subTest(method=method):
                self.assertEqual(self.request("/api/timeline/run/qc/document", method)[0], 405)
        self.assertEqual(self.state["requests"], [])

    def test_health_requires_correct_qc_backend(self):
        for change in ({"qc_enabled": False}, {"qc_enabled": 1}, {"read_only": False},
                       {"ok": False}, {"entry": "data.html"}, {"entry": "timeline.html"}):
            with self.subTest(change=change):
                self.state["health"] = dict(HEALTH, **change)
                self.gateway.health_time = 0
                self.assertEqual(self.request()[0], 502)
        self.assertTrue(all(r[1] == "/api/timeline/health" for r in self.state["requests"]))

    def test_health_invalid_shape_json_or_status_fails_closed(self):
        for health in ([], None, True, b"bad-json", {}, {"qc_enabled": True}):
            self.state["health"] = health
            self.gateway.health_time = 0
            self.assertEqual(self.write()[0], 502)
        self.state["health"] = dict(HEALTH)
        self.state["health_status"] = 503
        self.assertEqual(self.request()[0], 502)
        self.assertEqual(self.state["revision"], 0)

    def test_backend_health_is_rechecked_after_expiry(self):
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(len([r for r in self.state["requests"] if r[1].endswith("health")]), 1)
        self.gateway.health_time -= 16
        self.state["health"]["qc_enabled"] = False
        self.assertEqual(self.request()[0], 502)

    def test_conflicts_pass_through_without_success(self):
        self.state["conflict"] = True
        code, raw, _ = self.write()
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(raw)["current"]["version"], 9)
        self.assertEqual(self.state["revision"], 0)

    def test_team_workflow_not_cached_and_updates_visible(self):
        path = "/api/qc/workflow"
        first = json.loads(self.request(path)[1])
        self.write()
        second = json.loads(self.request(path)[1])
        self.assertEqual((first["revision"], second["revision"]), (0, 1))

    def test_video_range_and_head(self):
        code, raw, headers = self.request("/api/timeline/run/video", headers=[("Range", "bytes=2-5")])
        self.assertEqual((code, raw), (206, b"2345"))
        self.assertEqual(headers["Content-Range"], "bytes 2-5/10")
        code, raw, headers = self.request("/api/timeline/run/video", "HEAD", [("Range", "bytes=2-5")])
        self.assertEqual((code, raw), (206, b""))
        self.assertEqual(headers["Content-Length"], "4")

    def test_head_html_and_denial_have_no_body(self):
        get = self.request()
        head = self.request(method="HEAD")
        self.assertEqual(head[0], 200)
        self.assertEqual(head[1], b"")
        self.assertEqual(head[2]["Content-Length"], str(len(get[1])))
        self.assertEqual(self.request("/credentials.json", "HEAD")[:2], (404, b""))

    def test_forwarded_headers_cookies_and_auth_never_reach_backend(self):
        self.write(extra=[("Authorization", "Bearer not-real"), ("Cookie", "not-real=1"),
                          ("X-Forwarded-For", "8.8.8.8"), ("Forwarded", "host=evil.example")])
        for _, _, headers, _ in self.state["requests"]:
            for key in ("Authorization", "Cookie", "X-Forwarded-For", "Forwarded"):
                self.assertNotIn(key, headers)

    def test_slot_limit_before_backend(self):
        for _ in range(12):
            self.gateway.slots.acquire()
        try:
            self.assertEqual(self.request()[0], 429)
            self.assertEqual(self.write()[0], 429)
            self.assertEqual(self.state["requests"], [])
        finally:
            for _ in range(12):
                self.gateway.slots.release()


class QCPolicyTests(unittest.TestCase):
    def test_two_verified_company_egresses_do_not_allow_neighboring_addresses(self):
        egresses = ["PUBLIC_EGRESS_IP", "PUBLIC_EGRESS_IP"]
        with QCShareServer(("127.0.0.1", 0), 8096, ["PRIVATE_NETWORK_HOST/16"],
                           [HOST], egresses) as server:
            for peer, expected in ((egresses[0], True), (egresses[1], True),
                                   ("PUBLIC_EGRESS_IP", False), ("PUBLIC_EGRESS_IP", False),
                                   ("PUBLIC_EGRESS_IP", False), ("PUBLIC_EGRESS_IP", False),
                                   ("8.8.8.8", False), ("127.0.0.1", False)):
                with self.subTest(peer=peer):
                    handler = QCShareHandler.__new__(QCShareHandler)
                    handler.server = server
                    handler.client_address = (peer, 12345)
                    handler.headers = Message()
                    handler.headers["Host"] = HOST
                    handler.reply = Mock()
                    self.assertEqual(handler.authorized_peer(), expected)
                    if expected:
                        handler.reply.assert_not_called()
                    else:
                        handler.reply.assert_called_once_with(403, "Company network access only")

    def test_new_company_egress_cannot_be_impersonated_by_forwarded_headers(self):
        with QCShareServer(("127.0.0.1", 0), 8096, ["PRIVATE_NETWORK_HOST/16"],
                           [HOST], ["PUBLIC_EGRESS_IP", "PUBLIC_EGRESS_IP"]) as server:
            for claimed_peer in ("PUBLIC_EGRESS_IP", "PUBLIC_EGRESS_IP"):
                with self.subTest(claimed_peer=claimed_peer):
                    handler = QCShareHandler.__new__(QCShareHandler)
                    handler.server = server
                    handler.client_address = ("PUBLIC_EGRESS_IP", 12345)
                    handler.headers = Message()
                    handler.headers["Host"] = HOST
                    handler.headers["X-Forwarded-For"] = claimed_peer
                    handler.headers["X-Real-IP"] = claimed_peer
                    handler.headers["Forwarded"] = "for=" + claimed_peer
                    handler.reply = Mock()
                    self.assertFalse(handler.authorized_peer())
                    handler.reply.assert_called_once_with(403, "Company network access only")

    def test_explicit_private_binding_and_source_required(self):
        for bind, networks in (("0.0.0.0", ["PRIVATE_NETWORK_HOST/16"]), ("8.8.8.8", ["PRIVATE_NETWORK_HOST/8"]),
                               ("127.0.0.1", []), ("127.0.0.1", ["0.0.0.0/0"]),
                               ("127.0.0.1", ["8.8.8.0/24"])):
            with self.subTest(bind=bind, networks=networks), self.assertRaises(ValueError):
                QCShareServer((bind, 0), 8096, networks)

    def test_public_egress_must_be_single_verified_address(self):
        with QCShareServer(("127.0.0.1", 0), 8096, ["127.0.0.0/8"],
                           [HOST], ["PUBLIC_EGRESS_IP"]) as server:
            self.assertTrue(any(ipaddress.ip_address("PUBLIC_EGRESS_IP") in n for n in server.networks))
            self.assertFalse(any(ipaddress.ip_address("PUBLIC_EGRESS_IP") in n for n in server.networks))
        for value in ("0.0.0.0/0", "PUBLIC_EGRESS_IP/24", "PRIVATE_NETWORK_HOST", "PRIVATE_NETWORK_HOST",
                      "localhost", "0.0.0.0", "192.0.2.1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                QCShareServer(("127.0.0.1", 0), 8096, ["127.0.0.0/8"], [HOST], [value])

    def test_exact_allowed_host_configuration(self):
        for value in ("http://" + HOST, "*:43194", "qc.example.invalid", "host:0", "host:65536",
                      "host:43194/", "host:43194\r\nOther:1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                QCShareServer(("127.0.0.1", 0), 8096, ["127.0.0.0/8"], [value])

    def test_path_control_and_network_target_rejected(self):
        for target in ("//evil.example/qc.html", "/qc.html\x00", "/qc.html\r\n",
                       "/qc.html%", "/api/timeline/%FF/image", "/qc.html?" + "a" * 8192):
            self.assertFalse(allowed_path(target))

    def test_storage_id_is_not_duplicated(self):
        body = b"<html><head></head><body><header><a id='storage-switch' href='/private'>X</a></header></body></html>"
        self.assertEqual(share_html(body).count(b"id='storage-switch'"), 1)

    def test_log_before_command_exists_is_safe(self):
        handler = QCShareHandler.__new__(QCShareHandler)
        handler.client_address = ("127.0.0.1", 1)
        with patch("builtins.print") as output:
            handler.log_message("Request timeout")
            handler.log_request(408)
        self.assertEqual(output.call_count, 2)


if __name__ == "__main__":
    unittest.main()
