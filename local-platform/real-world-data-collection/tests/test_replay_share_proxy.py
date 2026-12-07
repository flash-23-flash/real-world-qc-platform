"""Isolated HTTP/security checks for the company replay sharing gateway.

Only loopback ephemeral ports are used; no real recordings or robots are read.
"""
from concurrent.futures import ThreadPoolExecutor
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import threading
import time
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from replay_share_proxy import ShareHandler, ShareServer, allowed_path, share_html


SAFE_HEALTH = {
    "ok": True,
    "read_only": True,
    "annotations_enabled": False,
    "qc_enabled": False,
    "entry": "data.html",
}
HTML = b'''<!doctype html><html><head><title>Replay</title></head><body>
<header><a href="http://127.0.0.1:8094/qc.html">QC</a>
<a id="storage-switch" href="http://127.0.0.1:8091/">Download</a>
<a href="http://localhost:8092/">Private timeline</a>
<a href="/data.html">Replay</a></header></body></html>'''
VIDEO = b"0123456789abcdef"
MAPPED_HOST = "qc.example.invalid:43193"


class MockUpstream(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        state = self.server.state
        path = urlsplit(self.path).path
        with state["lock"]:
            state["requests"].append((self.command, self.path, dict(self.headers)))
        status, typ, extra = 200, "application/json", {}
        if path == "/api/timeline/health":
            status = state["health_status"]
            value = state["health"]
            body = value if isinstance(value, bytes) else json.dumps(value).encode()
        elif path == "/api/timeline/sessions":
            if state["sessions_delay"]:
                time.sleep(state["sessions_delay"])
            status = state["sessions_status"]
            body = state["sessions"]
        elif path in {"/", "/index.html", "/data.html", "/timeline.html"}:
            typ, body = "text/html; charset=utf-8", state["html"]
        elif path == "/timeline.js":
            typ, body = "application/javascript", b"window.replayReady = true;"
        elif path == "/api/timeline/run/video":
            typ, body = "video/mp4", VIDEO
            extra["Accept-Ranges"] = "bytes"
            if self.headers.get("Range") == "bytes=2-5":
                status, body = 206, VIDEO[2:6]
                extra["Content-Range"] = f"bytes 2-5/{len(VIDEO)}"
        else:
            body = b'{"ok":true,"read_only":true}'
        self.send_response(status)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


class ShareGatewayHTTPTests(unittest.TestCase):
    def setUp(self):
        self.logs = patch.object(ShareHandler, "log_message", lambda *a: None)
        self.logs.start()
        self.addCleanup(self.logs.stop)
        self.request_logs = patch.object(ShareHandler, "log_request", lambda *a: None)
        self.request_logs.start()
        self.addCleanup(self.request_logs.stop)
        self.state = {
            "lock": threading.Lock(), "requests": [],
            "health": dict(SAFE_HEALTH), "health_status": 200,
            "sessions": b'{"sessions":[{"session_id":"run"}]}',
            "sessions_status": 200, "sessions_delay": 0, "html": HTML,
        }
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
        self.upstream.daemon_threads = True
        self.upstream.state = self.state
        self.gateway = ShareServer(
            ("127.0.0.1", 0), self.upstream.server_port, ["127.0.0.0/8"],
            [MAPPED_HOST],
        )
        self.threads = []
        for server in (self.upstream, self.gateway):
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
            )
            thread.start()
            self.threads.append(thread)
        self.addCleanup(self.stop_servers)

    def stop_servers(self):
        for server in (self.gateway, self.upstream):
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(timeout=2)

    @property
    def host(self):
        return f"127.0.0.1:{self.gateway.server_port}"

    def request(self, path="/", method="GET", headers=None, hosts=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=5)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for host in ([self.host] if hosts is None else hosts):
                conn.putheader("Host", host)
            for key, value in (headers or {}).items():
                conn.putheader(key, value)
            conn.endheaders()
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def upstream_requests(self, path=None):
        with self.state["lock"]:
            requests = list(self.state["requests"])
        return requests if path is None else [r for r in requests if urlsplit(r[1]).path == path]

    def test_allowed_client_gets_replay_and_security_headers(self):
        status, body, headers = self.request()
        self.assertEqual(status, 200)
        self.assertIn(b"Replay", body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(int(headers["Content-Length"]), len(body))

    def test_disallowed_client_denied_before_upstream(self):
        self.gateway.networks = (ipaddress.ip_network("PRIVATE_NETWORK_HOST/16"),)
        status, _, _ = self.request(headers={"X-Forwarded-For": "PRIVATE_NETWORK_HOST"})
        self.assertEqual(status, 403)
        self.assertEqual(self.upstream_requests(), [])

    def test_denied_client_response_reports_actual_peer_not_forwarded_headers(self):
        self.gateway.networks = (ipaddress.ip_network("PRIVATE_NETWORK_HOST/16"),)
        status, body, _ = self.request(headers={
            "X-Forwarded-For": "PRIVATE_NETWORK_HOST",
            "X-Real-IP": "PRIVATE_NETWORK_HOST",
            "Forwarded": "for=PUBLIC_EGRESS_IP",
        })
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body), {
            "error": "Company network access only",
            "client_ip": "127.0.0.1",
        })
        self.assertEqual(self.upstream_requests(), [])

    def test_bad_missing_or_duplicate_host_denied(self):
        for hosts in ([], ["evil.example"], ["localhost:" + str(self.gateway.server_port)],
                      ["127.0.0.1"], [self.host, self.host]):
            with self.subTest(hosts=hosts):
                self.assertEqual(self.request(hosts=hosts)[0], 403)
        self.assertEqual(self.upstream_requests(), [])

    def test_explicit_mapped_host_allowed_without_changing_upstream_host(self):
        status, body, _ = self.request("/api/timeline/run", hosts=[MAPPED_HOST])
        self.assertEqual(status, 200)
        self.assertIn(b'"ok":true', body)
        for _, _, headers in self.upstream_requests():
            self.assertEqual(headers["Host"], f"127.0.0.1:{self.upstream.server_port}")

    def test_mapped_host_is_exact_and_duplicate_host_still_denied(self):
        cases = [
            ["qc.example.invalid"], ["qc.example.invalid:43194"],
            ["qc.example.invalid:18093"], ["39.101.65.228:43193"],
            [MAPPED_HOST + ".evil.example"], [MAPPED_HOST + "@evil.example"],
            [MAPPED_HOST, MAPPED_HOST], [MAPPED_HOST, self.host],
            [self.host, MAPPED_HOST], [MAPPED_HOST + ", " + self.host],
        ]
        for hosts in cases:
            with self.subTest(hosts=hosts):
                self.assertEqual(self.request(hosts=hosts)[0], 403)
        self.assertEqual(self.upstream_requests(), [])

    def test_forwarded_host_cannot_authorize_actual_unlisted_host(self):
        status, _, _ = self.request(hosts=["evil.example:43193"], headers={
            "X-Forwarded-Host": MAPPED_HOST,
            "Forwarded": f"for=PRIVATE_NETWORK_HOST;host={MAPPED_HOST}",
        })
        self.assertEqual(status, 403)
        self.assertEqual(self.upstream_requests(), [])

    def test_mapped_host_does_not_bypass_actual_peer_allowlist(self):
        self.gateway.networks = (ipaddress.ip_network("PRIVATE_NETWORK_HOST/16"),)
        status, _, _ = self.request(hosts=[MAPPED_HOST], headers={
            "X-Forwarded-For": "PRIVATE_NETWORK_HOST",
            "X-Real-IP": "PRIVATE_NETWORK_HOST",
            "Forwarded": f"for=PRIVATE_NETWORK_HOST;host={MAPPED_HOST}",
        })
        self.assertEqual(status, 403)
        self.assertEqual(self.upstream_requests(), [])

    def test_denied_routes_never_reach_upstream(self):
        paths = [
            "/qc.html", "/qc_platform.js", "/timeline_annotations.js",
            "/api/timeline/qc", "/api/timeline/annotations/export",
            "/api/timeline/run/annotation", "/api/timeline/run/qc/document",
            "/api/timeline/run/download", "/api/timeline/run/raw",
            "/files/raw.mcap", "/api/record/start", "/api/stop",
            "/../data.html", "/%2e%2e/data.html", "/%252e%252e/data.html",
            "/api/timeline/%2e%2e/image", "/api/timeline/run/%2e%2e",
            "/api/timeline/run%5cother/image", "/api/timeline/run%00/image",
            "/data.html#fragment", "http://evil.example/data.html",
            "/data.html?" + "&".join(f"x{i}=1" for i in range(41)),
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.upstream_requests(), [])

    def test_readonly_timeline_actions_allowed(self):
        for action in ("", "/info", "/snapshot?t=1&topics=rgb", "/step?t=1", "/trajectory",
                       "/image?t=1&topic=rgb", "/videos"):
            with self.subTest(action=action):
                self.assertEqual(self.request("/api/timeline/run" + action)[0], 200)

    def test_head_has_same_metadata_and_no_body(self):
        for path in ("/", "/timeline.js", "/api/timeline/sessions", "/api/timeline/run"):
            with self.subTest(path=path):
                status, body, get_headers = self.request(path)
                head_status, head_body, head_headers = self.request(path, "HEAD")
                self.assertEqual(head_status, status)
                self.assertEqual(head_body, b"")
                self.assertEqual(head_headers["Content-Length"], str(len(body)))
                self.assertEqual(head_headers["Content-Type"], get_headers["Content-Type"])

    def test_write_and_proxy_methods_rejected_without_upstream(self):
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT"):
            with self.subTest(method=method):
                self.assertEqual(self.request("/api/timeline/run/annotation", method)[0], 405)
        self.assertEqual(self.request("/", "TRACE")[0], 501)
        self.assertEqual(self.upstream_requests(), [])

    def test_denied_head_has_no_body(self):
        status, body, headers = self.request("/qc.html", "HEAD")
        self.assertEqual(status, 404)
        self.assertEqual(body, b"")
        self.assertGreater(int(headers["Content-Length"]), 0)

    def test_backend_health_rejects_write_capabilities_and_wrong_entry(self):
        changes = [
            {"qc_enabled": True}, {"annotations_enabled": True}, {"read_only": False},
            {"ok": False}, {"entry": "qc.html"}, {"entry": "timeline.html"},
            {"read_only": 1}, {"annotations_enabled": 0},
        ]
        for change in changes:
            with self.subTest(change=change):
                self.state["health"] = dict(SAFE_HEALTH, **change)
                self.gateway.health_time = 0
                self.assertEqual(self.request()[0], 502)
        self.assertEqual(self.upstream_requests("/"), [])

    def test_backend_missing_health_fields_rejected(self):
        for field in SAFE_HEALTH:
            with self.subTest(field=field):
                self.state["health"] = {k: v for k, v in SAFE_HEALTH.items() if k != field}
                self.gateway.health_time = 0
                self.assertEqual(self.request()[0], 502)
        self.assertEqual(self.upstream_requests("/"), [])

    def test_backend_health_non_200_or_invalid_json_rejected(self):
        self.state["health_status"] = 503
        self.assertEqual(self.request()[0], 502)
        self.state["health_status"] = 200
        self.state["health"] = b"not JSON"
        self.assertEqual(self.request()[0], 502)
        self.assertEqual(self.upstream_requests("/"), [])

    def test_backend_health_non_object_json_fails_closed_with_502(self):
        for value in ([], None, True, "safe"):
            with self.subTest(value=value):
                self.state["health"] = value
                self.gateway.health_time = 0
                self.assertEqual(self.request()[0], 502)
        self.assertEqual(self.upstream_requests("/"), [])

    def test_health_cache_rechecks_after_expiry(self):
        self.assertEqual(self.request("/timeline.js")[0], 200)
        self.assertEqual(self.request("/timeline.js")[0], 200)
        self.assertEqual(len(self.upstream_requests("/api/timeline/health")), 1)
        self.gateway.health_time -= 16
        self.state["health"]["qc_enabled"] = True
        self.assertEqual(self.request("/timeline.js")[0], 502)
        self.assertEqual(len(self.upstream_requests("/timeline.js")), 2)

    def test_html_removes_private_links_and_keeps_hidden_storage_element(self):
        status, body, _ = self.request()
        self.assertEqual(status, 200)
        self.assertNotIn(b"127.0.0.1", body)
        self.assertNotIn(b"localhost", body)
        self.assertIn(b'<a id="storage-switch" hidden href="#"></a>', body)
        self.assertIn(b"#storage-switch{display:none!important}", body)
        self.assertIn(b'href="/data.html"', body)

    def test_html_removes_single_quoted_and_case_insensitive_private_links(self):
        self.state["html"] = b'''<html><head></head><body><header>
<a href='http://localhost:8094/qc.html'>QC single quote</a>
<A HREF="http://127.0.0.1:8091/">Download uppercase</A>
</header></body></html>'''
        status, body, _ = self.request()
        self.assertEqual(status, 200)
        self.assertNotIn(b"localhost", body)
        self.assertNotIn(b"127.0.0.1", body)

    def test_video_byte_range_and_if_range_forwarded(self):
        status, body, headers = self.request(
            "/api/timeline/run/video?camera=front",
            headers={"Range": "bytes=2-5", "If-Range": '"video-v1"'},
        )
        self.assertEqual(status, 206)
        self.assertEqual(body, VIDEO[2:6])
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(headers["Content-Range"], f"bytes 2-5/{len(VIDEO)}")
        self.assertEqual(headers["Content-Length"], "4")
        forwarded = self.upstream_requests("/api/timeline/run/video")[-1]
        self.assertEqual(forwarded[1], "/api/timeline/run/video?camera=front")
        self.assertEqual(forwarded[2]["Range"], "bytes=2-5")
        self.assertEqual(forwarded[2]["If-Range"], '"video-v1"')

    def test_video_head_range_has_no_body(self):
        status, body, headers = self.request(
            "/api/timeline/run/video", "HEAD", headers={"Range": "bytes=2-5"}
        )
        self.assertEqual(status, 206)
        self.assertEqual(body, b"")
        self.assertEqual(headers["Content-Length"], "4")
        self.assertEqual(headers["Content-Range"], f"bytes 2-5/{len(VIDEO)}")

    def test_client_secrets_and_proxy_headers_not_forwarded(self):
        self.request("/api/timeline/run", headers={
            "Authorization": "Bearer test-only", "Cookie": "test-only=1",
            "X-Forwarded-For": "1.2.3.4", "X-Forwarded-Host": "evil.example",
        })
        for _, _, headers in self.upstream_requests():
            for key in ("Authorization", "Cookie", "X-Forwarded-For", "X-Forwarded-Host"):
                self.assertNotIn(key, headers)

    def test_sessions_cache_reuses_body_until_expiry(self):
        first = self.request("/api/timeline/sessions")
        self.state["sessions"] = b'{"sessions":[{"session_id":"new"}]}'
        second = self.request("/api/timeline/sessions")
        self.assertEqual(first[:2], second[:2])
        self.assertEqual(len(self.upstream_requests("/api/timeline/sessions")), 1)
        cached_at, cached_body = self.gateway.list_cache
        self.gateway.list_cache = (cached_at - 46, cached_body)
        third = self.request("/api/timeline/sessions")
        self.assertEqual(third[1], self.state["sessions"])
        self.assertEqual(len(self.upstream_requests("/api/timeline/sessions")), 2)

    def test_concurrent_sessions_share_one_upstream_scan(self):
        self.state["sessions_delay"] = 0.08
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.request("/api/timeline/sessions"), range(6)))
        self.assertTrue(all(r[0] == 200 for r in results))
        self.assertTrue(all(r[1] == results[0][1] for r in results))
        self.assertEqual(len(self.upstream_requests("/api/timeline/sessions")), 1)

    def test_invalid_sessions_not_cached(self):
        self.state["sessions"] = b"bad JSON"
        self.assertEqual(self.request("/api/timeline/sessions")[0], 502)
        self.assertIsNone(self.gateway.list_cache)
        self.state["sessions"] = b'{"sessions":[]}'
        self.assertEqual(self.request("/api/timeline/sessions")[0], 200)
        self.assertEqual(len(self.upstream_requests("/api/timeline/sessions")), 2)

    def test_busy_gateway_returns_429_without_upstream(self):
        for _ in range(12):
            self.gateway.slots.acquire()
        try:
            self.assertEqual(self.request()[0], 429)
            self.assertEqual(self.upstream_requests(), [])
        finally:
            for _ in range(12):
                self.gateway.slots.release()


class ShareGatewayPolicyTests(unittest.TestCase):
    def test_log_before_request_parsing_does_not_require_command(self):
        handler = ShareHandler.__new__(ShareHandler)
        handler.client_address = ("127.0.0.1", 1)
        with patch("builtins.print") as output:
            handler.log_message("Request timed out: %r", TimeoutError())
            handler.log_request(408)
        self.assertEqual(output.call_count, 2)

    def test_extra_host_configuration_rejects_urls_wildcards_and_header_injection(self):
        for host in ("http://replay.example.invalid:43193", "*:43193", "qc.example.invalid",
                     "qc.example.invalid:0", "qc.example.invalid:65536", "qc.example.invalid:43193/",
                     "qc.example.invalid:43193,evil.example", "qc.example.invalid:43193\r\nX-Test:1"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    ShareServer(("127.0.0.1", 0), 1, ["127.0.0.0/8"], [host])

    def test_verified_public_egress_is_only_one_address(self):
        with ShareServer(
            ("127.0.0.1", 0), 1, ["127.0.0.0/8"], [MAPPED_HOST],
            ["PUBLIC_EGRESS_IP"],
        ) as server:
            for source, expected in (("PUBLIC_EGRESS_IP", True),
                                     ("PUBLIC_EGRESS_IP", False),
                                     ("PUBLIC_EGRESS_IP", False),
                                     ("1.1.1.1", False)):
                with self.subTest(source=source):
                    allowed = any(ipaddress.ip_address(source) in n for n in server.networks)
                    self.assertEqual(allowed, expected)

    def test_egress_requires_individual_global_ip_not_cidr_or_private_address(self):
        for source in ("PUBLIC_EGRESS_IP/24", "PUBLIC_EGRESS_IP/32", "0.0.0.0/0",
                       "0.0.0.0", "PRIVATE_NETWORK_HOST", "PRIVATE_NETWORK_HOST", "127.0.0.1",
                       "169.254.1.1", "192.0.2.1", "::1", "fc00::1",
                       "example.com", "PUBLIC_EGRESS_IP,1.1.1.1"):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    ShareServer(("127.0.0.1", 0), 1, ["127.0.0.0/8"], [], [source])

    def test_default_constructor_does_not_allow_public_host(self):
        with ShareServer(("127.0.0.1", 0), 1, ["127.0.0.0/8"]) as server:
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
            )
            thread.start()
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                with patch.object(ShareHandler, "log_request", lambda *a: None):
                    conn.request("GET", "/", headers={"Host": MAPPED_HOST})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 403)
                    self.assertIn(b"Invalid sharing Host", response.read())
            finally:
                conn.close()
                server.shutdown()
                thread.join(timeout=2)

    def test_bind_and_network_allowlist_are_explicit_and_private(self):
        for bind, networks in (
            ("0.0.0.0", ["PRIVATE_NETWORK_HOST/16"]),
            ("8.8.8.8", ["PRIVATE_NETWORK_HOST/16"]),
            ("127.0.0.1", []),
            ("127.0.0.1", ["0.0.0.0/0"]),
            ("127.0.0.1", ["8.8.8.0/24"]),
        ):
            with self.subTest(bind=bind, networks=networks):
                with self.assertRaises(ValueError):
                    ShareServer((bind, 0), 1, networks)

    def test_path_policy_rejects_network_path_and_malformed_escapes(self):
        for target in ("//evil.example/data.html", "/data.html%", "/data.html%ZZ",
                       "/api/timeline/%FF/image", "/data.html?" + "x" * 8200,
                       "/api/timeline/run/../../../data.html"):
            with self.subTest(target=target[:80]):
                self.assertFalse(allowed_path(target))

    def test_share_html_hides_existing_relative_storage_switch(self):
        result = share_html(b'<html><head></head><body><header>'
                            b'<a id="storage-switch" href="/local">Local</a>'
                            b'</header></body></html>')
        self.assertEqual(result.count(b'id="storage-switch"'), 1)
        self.assertIn(b"#storage-switch{display:none!important}", result)


if __name__ == "__main__":
    unittest.main()
