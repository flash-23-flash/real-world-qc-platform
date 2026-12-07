#!/usr/bin/env python3
"""Company-network read-only gateway to the existing loopback replay service.

No arbitrary proxy targets, raw bag download, robot control, or QC writes.
Keep the upstream bound to loopback. Bind this gateway to one company IP and
use a narrowly scoped source allowlist. DNAT must preserve the real client IP;
only verified, individual company public egress addresses may be added.
"""
from __future__ import annotations

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit


STATIC = {"/", "/index.html", "/data.html", "/timeline", "/timeline.html",
          "/timeline.js", "/timeline.css"}
ACTIONS = {"info", "snapshot", "step", "trajectory", "image", "videos", "video"}
MAX_BODY = 32 * 1024 * 1024


def allowed_path(target):
    if len(target) > 8192 or not target.startswith("/") or target.startswith("//"):
        return False
    try:
        parsed = urlsplit(target)
        path = unquote(parsed.path, errors="strict")
        parse_qs(parsed.query, max_num_fields=40)
    except (ValueError, UnicodeError):
        return False
    if parsed.scheme or parsed.netloc or parsed.fragment or any(ord(c) < 32 for c in path):
        return False
    if "\\" in path or "%" in path or any(p in {".", ".."} for p in path.split("/")):
        return False
    if path in STATIC or path in {"/api/timeline/health", "/api/timeline/sessions"}:
        return True
    parts = path.split("/")
    return (len(parts) in {4, 5} and parts[1:3] == ["api", "timeline"]
            and bool(parts[3]) and parts[3] not in {"qc", "annotations", "health", "sessions"}
            and (len(parts) == 4 or parts[4] in ACTIONS))


def share_html(body):
    text = body.decode("utf-8")
    # Do not send colleagues to their own computer's private QC/download ports.
    text = re.sub(r'''<a\b[^>]*\bhref\s*=\s*(["'])http://(?:127\.0\.0\.1|localhost):[^"']*\1[^>]*>.*?</a\s*>''',
                  '', text, flags=re.DOTALL | re.IGNORECASE)
    # timeline.js expects this element even though the local-only link is hidden.
    if 'id="storage-switch"' not in text:
        text = text.replace('</header>', '<a id="storage-switch" hidden href="#"></a></header>', 1)
    text = text.replace('</head>', '<style>#storage-switch{display:none!important}</style></head>', 1)
    text = text.replace('真机数据回放平台</strong>', '真机数据回放 · 公司内网共享</strong>', 1)
    return text.encode("utf-8")


class ShareServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 24

    def __init__(self, addr, upstream_port, networks, allowed_hosts=(), egress_ips=()):
        address = ipaddress.ip_address(addr[0])
        if address.is_unspecified or not address.is_private:
            raise ValueError("Bind a specific private company address, never all interfaces/public IP")
        self.networks = tuple(ipaddress.ip_network(n, strict=True) for n in networks)
        if not self.networks or any(not n.is_private for n in self.networks):
            raise ValueError("An explicit private source network allowlist is required")
        for value in egress_ips:
            egress = ipaddress.ip_address(value)
            if not egress.is_global or egress.is_multicast:
                raise ValueError("Company egress must be a verified individual global unicast IP")
            self.networks += (ipaddress.ip_network(f"{egress}/{egress.max_prefixlen}"),)
        extra_hosts = set()
        for host in allowed_hosts:
            # Exact authorities only: never trust arbitrary Host/Forwarded headers.
            if not re.fullmatch(r"[A-Za-z0-9.-]+:[0-9]{1,5}", host):
                raise ValueError("Allowed Host must be an explicit hostname:port, without a URL or wildcard")
            if not 1 <= int(host.rsplit(":", 1)[1]) <= 65535:
                raise ValueError("Invalid allowed Host port")
            extra_hosts.add(host)
        self.upstream_port = upstream_port
        self.health_lock = threading.Lock()
        self.health_time = 0.0
        self.list_lock = threading.Lock()
        self.list_cache = None
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(addr, ShareHandler)
        self.allowed_hosts = frozenset(extra_hosts | {f"{self.server_address[0]}:{self.server_address[1]}"})

    def get_upstream(self, target, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.upstream_port, timeout=120)
        try:
            conn.request("GET", target, headers=headers or {})
            response = conn.getresponse()
            return conn, response
        except Exception:
            conn.close()
            raise

    def require_readonly_backend(self):
        with self.health_lock:
            if time.monotonic() - self.health_time < 15:
                return
            conn, response = self.get_upstream("/api/timeline/health")
            try:
                health = json.loads(response.read(16384))
                if (response.status != 200 or not isinstance(health, dict) or health.get("ok") is not True
                        or health.get("read_only") is not True
                        or health.get("annotations_enabled") is not False
                        or health.get("qc_enabled") is not False
                        or health.get("entry") != "data.html"):
                    raise ValueError("Upstream is not the read-only data platform")
                self.health_time = time.monotonic()
            finally:
                conn.close()

    def sessions(self):
        # One slow CPFS directory scan, shared across viewers, rather than one
        # full scan per colleague/poll. No mutation of the raw-data catalog.
        with self.list_lock:
            if self.list_cache and time.monotonic() - self.list_cache[0] < 45:
                return self.list_cache[1]
            conn, response = self.get_upstream("/api/timeline/sessions")
            try:
                body = response.read(MAX_BODY + 1)
                if response.status != 200 or len(body) > MAX_BODY:
                    raise ValueError("Session catalog unavailable")
                json.loads(body)
                self.list_cache = (time.monotonic(), body)
                return body
            finally:
                conn.close()


class ShareHandler(BaseHTTPRequestHandler):
    server_version = "VLNCompanyReplay/1"
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(130)

    def log_message(self, fmt, *args):
        # Avoid recording query strings containing instructions or message data.
        print(f"{self.log_date_time_string()} {self.client_address[0]} {getattr(self, 'command', '-')}", flush=True)

    def log_request(self, code="-", size="-"):
        print(f"{self.log_date_time_string()} {self.client_address[0]} "
              f"{getattr(self, 'command', '-')} status={code}", flush=True)

    def response_headers(self, status, typ, length=None):
        self.send_response(status)
        self.send_header("Content-Type", typ)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")

    def reply(self, status, body, typ="application/json; charset=utf-8"):
        self.response_headers(status, typ, len(body))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        try:
            peer = ipaddress.ip_address(self.client_address[0])
            if not any(peer in n for n in self.server.networks):
                self.reply(403, json.dumps({
                    "error": "Company network access only",
                    "client_ip": str(peer),
                }).encode("utf-8"))
                return
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or hosts[0] not in self.server.allowed_hosts:
                self.reply(403, b'{"error":"Invalid sharing Host"}')
                return
            if not allowed_path(self.path):
                self.reply(404, b'{"error":"Read-only replay path required"}')
                return
            if not self.server.slots.acquire(blocking=False):
                self.reply(429, b'{"error":"Replay busy; retry shortly"}')
                return
            try:
                self.server.require_readonly_backend()
                if urlsplit(self.path).path == "/api/timeline/sessions":
                    self.reply(200, self.server.sessions())
                    return
                headers = {}
                for key in ("Range", "If-Range"):
                    if self.headers.get(key):
                        headers[key] = self.headers[key]
                conn, response = self.server.get_upstream(self.path, headers)
                try:
                    typ = response.getheader("Content-Type", "application/octet-stream")
                    if "text/html" in typ:
                        body = response.read(MAX_BODY + 1)
                        if len(body) > MAX_BODY:
                            raise ValueError("Oversized HTML")
                        self.reply(response.status, share_html(body), typ)
                        return
                    self.response_headers(response.status, typ, response.getheader("Content-Length"))
                    for key in ("Accept-Ranges", "Content-Range"):
                        value = response.getheader(key)
                        if value:
                            self.send_header(key, value)
                    self.end_headers()
                    if self.command != "HEAD":
                        while chunk := response.read(128 * 1024):
                            self.wfile.write(chunk)
                finally:
                    conn.close()
            finally:
                self.server.slots.release()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (OSError, ValueError, http.client.HTTPException):
            self.reply(502, b'{"error":"Replay backend unavailable; check SSH tunnel"}')

    do_HEAD = do_GET

    def readonly(self):
        self.close_connection = True
        self.reply(405, b'{"error":"Sharing endpoint is read-only"}')

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_CONNECT = readonly


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True)
    parser.add_argument("--port", type=int, default=18093)
    parser.add_argument("--upstream-port", type=int, default=8093)
    parser.add_argument("--allow-net", action="append", required=True)
    parser.add_argument("--allow-host", action="append", default=[],
                        help="Additional exact Host header, e.g. the mapped IP:port")
    parser.add_argument("--allow-egress-ip", action="append", default=[],
                        help="Verified individual company public egress IP; no CIDRs")
    args = parser.parse_args()
    with ShareServer((args.bind, args.port), args.upstream_port, args.allow_net,
                     args.allow_host, args.allow_egress_ip) as server:
        server.require_readonly_backend()
        print(f"Company read-only replay: http://{args.bind}:{args.port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
