#!/usr/bin/env python3
"""QC gateway with optional public network access; raw recordings and the replay gateway stay unchanged.

The upstream must listen on loopback and identify itself as the QC platform.
Only QC/annotation sidecar writes are exposed, with same-origin/token checks.
DNAT must preserve the real client source; never trust forwarded IP headers.
"""
from __future__ import annotations

import argparse
import http.client
import gzip
import html
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit


STATIC = {"/", "/index.html", "/qc.html", "/qc_platform.js", "/qc_workbench.js",
          "/qc_workbench.css", "/timeline", "/timeline.html", "/timeline.js",
          "/timeline.css", "/timeline_annotations.js", "/qc_collaboration.js",
          "/qc_collaboration.css", "/qc_analytics.html", "/qc_analytics.js",
          "/qc_analytics.css", "/objectnav_categories.json"}
READ_ACTIONS = {"info", "snapshot", "step", "trajectory", "image", "videos", "video",
                "annotation", "annotation-history", "control-events"}
QC_READ_ACTIONS = {"document", "report", "history", "versions"}
QC_WRITE_ACTIONS = {"document", "report", "scan", "versions", "complete", "reject"}
RESERVED = {"qc", "annotations", "health", "sessions"}
MAX_REQUEST_BODY = 512 * 1024
MAX_RESPONSE_BODY = 32 * 1024 * 1024
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "fc00::/7", "::1/128"))


def parsed_target(target):
    if (len(target) > 8192 or not target.startswith("/") or target.startswith("//")
            or any(ord(c) < 32 or ord(c) == 127 for c in target)):
        return None
    try:
        parsed = urlsplit(target)
        path = unquote(parsed.path, errors="strict")
        parse_qs(parsed.query, max_num_fields=40)
    except (ValueError, UnicodeError):
        return None
    if (parsed.scheme or parsed.netloc or parsed.fragment or "\\" in path or "%" in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)
            or any(p in {".", ".."} for p in path.split("/"))):
        return None
    return parsed, path


def allowed_path(target, method="GET"):
    value = parsed_target(target)
    if value is None:
        return False
    parsed, path = value
    parts = path.strip("/").split("/")
    # A trailing slash must not be normalized into a different API route.
    if path != "/" and path.endswith("/"):
        return False
    session_route = (len(parts) >= 3 and parts[:2] == ["api", "timeline"]
                     and bool(parts[2]) and parts[2] not in RESERVED)
    if method == "POST":
        if parsed.query:
            return False
        return (session_route and ((len(parts) == 4 and parts[3] == "annotation")
                or (len(parts) == 5 and parts[3] == "qc" and parts[4] in QC_WRITE_ACTIONS)))
    if method not in {"GET", "HEAD"}:
        return False
    if path in STATIC or path in {"/api/timeline/health", "/api/timeline/sessions",
                                 "/api/timeline/annotations/export", "/api/timeline/qc/profile",
                                 "/api/timeline/qc/versions", "/api/qc/workflow",
                                 "/api/qc/analytics"}:
        return True
    if (len(parts) == 5 and parts[:4] == ["api", "qc", "workflow", "session"]
            and bool(parts[4])):
        return True
    if (len(parts) == 4 and parts[:2] == ["api", "qc"]
            and parts[2] in {"jobs", "scans"} and bool(parts[3])):
        return True
    if len(parts) == 5 and parts[:4] == ["api", "timeline", "qc", "versions"] and parts[4]:
        return True
    return (session_route and (len(parts) == 3
            or (len(parts) == 4 and parts[3] in READ_ACTIONS | {"qc"})
            or (len(parts) == 5 and parts[3] == "qc" and parts[4] in QC_READ_ACTIONS)))


def request_lane(target, method):
    if method == 'POST':
        return 'write'
    path = urlsplit(target).path
    parts = path.strip('/').split('/')
    if (len(parts) >= 3 and parts[:2] == ['api', 'timeline'] and parts[2] not in RESERVED
            and (len(parts) == 3 or len(parts) == 4 and parts[3] in
                 {'info','snapshot','step','trajectory','image','videos','video','control-events'})):
        return 'replay'
    return 'review'


def share_html(body):
    text = body.decode("utf-8")
    # Private localhost links would point to the colleague's own computer.
    text = re.sub(r'''<a\b[^>]*\bhref\s*=\s*(["'])http://(?:127\.0\.0\.1|localhost):[^"']*\1[^>]*>.*?</a\s*>''',
                  "", text, flags=re.DOTALL | re.IGNORECASE)
    # timeline.js needs the element even when its local-only link is removed.
    if not re.search(r'''\bid\s*=\s*(["'])storage-switch\1''', text, flags=re.IGNORECASE):
        text = re.sub(r"</header\s*>", '<a id="storage-switch" hidden href="#"></a></header>',
                      text, count=1, flags=re.IGNORECASE)
    text = re.sub(r"</head\s*>", '<style>#storage-switch{display:none!important}</style></head>',
                  text, count=1, flags=re.IGNORECASE)
    for key, default in (("analytics", "/qc_analytics.html"), ("replay", "/timeline.html")):
        url = os.environ.get(f"VLN_QC_{key.upper()}_URL")
        if url:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError(f"Invalid {key} URL")
            original = f'<meta name="qc-{key}-url" content="{default}">'
            replacement = f'<meta name="qc-{key}-url" content="{html.escape(url, quote=True)}">'
            text = text.replace(original, replacement)
    return text.encode("utf-8")


class QCShareServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 24

    def __init__(self, addr, upstream_port, networks, allowed_hosts=(), egress_ips=(), *, public_access=False):
        address = ipaddress.ip_address(addr[0])
        if address.is_unspecified or not address.is_private:
            raise ValueError("Bind a specific private company address")
        self.public_access = public_access
        self.networks = tuple(ipaddress.ip_network(n, strict=True) for n in networks)
        if not public_access and (not self.networks or any(not any(n.version == p.version and n.subnet_of(p)
                                           for p in PRIVATE_NETWORKS) for n in self.networks)):
            raise ValueError("An explicit private source allowlist is required")
        for value in egress_ips:
            egress = ipaddress.ip_address(value)
            if not egress.is_global or egress.is_multicast:
                raise ValueError("Company egress must be a verified individual global unicast IP")
            self.networks += (ipaddress.ip_network(f"{egress}/{egress.max_prefixlen}"),)
        extra_hosts = set()
        for host in allowed_hosts:
            if not re.fullmatch(r"[A-Za-z0-9.-]+:[0-9]{1,5}", host):
                raise ValueError("Allowed Host must be an explicit hostname:port")
            if not 1 <= int(host.rsplit(":", 1)[1]) <= 65535:
                raise ValueError("Invalid allowed Host port")
            extra_hosts.add(host)
        if not 1 <= int(upstream_port) <= 65535:
            raise ValueError("Invalid upstream port")
        self.upstream_port = int(upstream_port)
        self.health_lock = threading.Lock()
        self.health_time = 0.0
        # Reserve capacity for reviewing and committing regardless of replay load.
        self.request_lanes = {
            'replay': threading.BoundedSemaphore(12),
            'review': threading.BoundedSemaphore(16),
            'write': threading.BoundedSemaphore(4),
        }
        super().__init__(addr, QCShareHandler)
        self.allowed_hosts = frozenset(extra_hosts | {f"{self.server_address[0]}:{self.server_address[1]}"})

    def upstream(self, method, target, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.upstream_port, timeout=120)
        try:
            conn.request(method, target, body=body, headers=headers or {})
            return conn, conn.getresponse()
        except Exception:
            conn.close()
            raise

    def require_qc_backend(self):
        with self.health_lock:
            if time.monotonic() - self.health_time < 15:
                return
            conn, response = self.upstream("GET", "/api/timeline/health")
            try:
                raw = response.read(16385)
                health = json.loads(raw) if len(raw) <= 16384 else None
                if (response.status != 200 or not isinstance(health, dict)
                        or health.get("ok") is not True or health.get("qc_enabled") is not True
                        or health.get("read_only") is not True or health.get("entry") != "qc.html"):
                    raise ValueError("Upstream is not the raw-read-only QC platform")
                self.health_time = time.monotonic()
            finally:
                conn.close()


class QCShareHandler(BaseHTTPRequestHandler):
    server_version = "VLNCompanyQC/1"
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(130)
        self.response_started = False

    def log_message(self, fmt, *args):
        # No query strings, annotation bodies, or anti-CSRF tokens in logs.
        print(f"{self.log_date_time_string()} {self.client_address[0]} {getattr(self, 'command', '-')}", flush=True)

    def log_request(self, code="-", size="-"):
        print(f"{self.log_date_time_string()} {self.client_address[0]} "
              f"{getattr(self, 'command', '-')} status={code}", flush=True)

    def response_headers(self, status, typ, length=None):
        self.response_started = True
        self.send_response(status)
        self.send_header("Content-Type", typ)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

    def reply(self, status, message):
        body = json.dumps({"error": message}).encode("utf-8")
        self.response_headers(status, "application/json; charset=utf-8", len(body))
        if status == 429:
            self.send_header("Retry-After", "1")
        self.end_headers()
        if getattr(self, "command", "") != "HEAD":
            self.wfile.write(body)

    def authorized_peer(self):
        peer = ipaddress.ip_address(self.client_address[0])
        if not self.server.public_access and not any(peer in n for n in self.server.networks):
            self.reply(403, "Company network access only")
            return False
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0] not in self.server.allowed_hosts:
            self.reply(403, "Invalid sharing Host")
            return False
        return True

    def post_body(self):
        origins = self.headers.get_all("Origin", [])
        site = self.headers.get_all("Sec-Fetch-Site", [])
        tokens = self.headers.get_all("X-Annotation-Token", [])
        # Fetch Metadata is absent in browsers on plain HTTP public IPs. Exact
        # Origin, JSON, and the backend-validated token remain mandatory there.
        if (origins != ["http://" + self.headers["Host"]]
                or site not in ([], ["same-origin"])
                or len(tokens) != 1 or not 0 < len(tokens[0]) <= 1024):
            self.reply(403, "Same-origin QC request and token required")
            return None
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1 or self.headers.get_content_type() != "application/json":
            self.reply(415, "application/json required")
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
                or self.headers.get_all("Transfer-Encoding", [])
                or self.headers.get_all("Expect", [])):
            self.reply(411, "Single Content-Length required; no transfer encoding/expect")
            return None
        length = int(lengths[0])
        if not 0 < length <= MAX_REQUEST_BODY:
            self.reply(413, f"Request must be 1..{MAX_REQUEST_BODY} bytes")
            return None
        self.connection.settimeout(10)
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete request body")
            value = json.loads(raw.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("JSON object required")
        except (ValueError, UnicodeError):
            self.reply(400, "Valid UTF-8 JSON object required")
            return None
        self.connection.settimeout(130)
        return raw

    def relay(self, method, body=None):
        headers = {}
        if method == "POST":
            # Only after external same-origin checks, translate to the exact
            # loopback origin expected by timeline_server's own CSRF guard.
            headers = {"Origin": f"http://127.0.0.1:{self.server.upstream_port}",
                       "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json",
                       "X-Annotation-Token": self.headers["X-Annotation-Token"]}
        else:
            for key in ("Range", "If-Range"):
                if self.headers.get(key):
                    headers[key] = self.headers[key]
        # HEAD uses GET upstream because legacy timeline handlers implement
        # GET only; the public response retains metadata without a body.
        conn, response = self.server.upstream(method, self.path, body, headers)
        try:
            typ = response.getheader("Content-Type", "application/octet-stream")
            if "text/html" in typ:
                raw = response.read(MAX_RESPONSE_BODY + 1)
                if len(raw) > MAX_RESPONSE_BODY:
                    raise ValueError("Oversized HTML")
                raw = share_html(raw)
                self.response_headers(response.status, typ, len(raw))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
                return
            # Compress aggregate JSON for slow external links; never compress ranges
            # or sidecar writes, and leave clients without gzip support unchanged.
            encodings = self.headers.get("Accept-Encoding", "")
            gzip_ok = any(part.strip().lower() == "gzip" for part in encodings.split(","))
            if (method == "GET" and response.status == 200 and "application/json" in typ
                    and gzip_ok and not self.headers.get("Range")):
                raw = response.read(MAX_RESPONSE_BODY + 1)
                if len(raw) > MAX_RESPONSE_BODY:
                    raise ValueError("Oversized JSON")
                raw = gzip.compress(raw, compresslevel=3)
                self.response_headers(response.status, typ, len(raw))
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
                return
            self.response_headers(response.status, typ, response.getheader("Content-Length"))
            for key in ("Accept-Ranges", "Content-Range"):
                if response.getheader(key):
                    self.send_header(key, response.getheader(key))
            self.end_headers()
            if self.command != "HEAD":
                while chunk := response.read(128 * 1024):
                    self.wfile.write(chunk)
        finally:
            conn.close()

    def handle_allowed(self, method):
        self.close_connection = True
        try:
            if not self.authorized_peer():
                return
            if not allowed_path(self.path, method):
                self.reply(405 if method == "POST" else 404, "QC sidecar or read-only preview route required")
                return
            lane = request_lane(self.path, method)
            slot = self.server.request_lanes[lane]
            # Bounded waiting absorbs page-open bursts; writes are never replayed.
            if not slot.acquire(timeout=0.1 if lane == 'replay' else 2.0):
                print(f"QC_CAPACITY lane={lane} path={urlsplit(self.path).path}", flush=True)
                self.reply(429, "Replay busy; retry shortly" if lane == 'replay' else "QC busy; retry shortly")
                return
            try:
                raw = None
                if method == "POST":
                    raw = self.post_body()
                    if raw is None:
                        return
                self.server.require_qc_backend()
                self.relay("POST" if method == "POST" else "GET", raw)
            finally:
                slot.release()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (OSError, ValueError, http.client.HTTPException):
            if not self.response_started:
                self.reply(502, "QC backend unavailable; retry shortly")

    def do_GET(self):
        self.handle_allowed("GET")

    def do_HEAD(self):
        self.handle_allowed("HEAD")

    def do_POST(self):
        self.handle_allowed("POST")

    def forbidden_method(self):
        self.close_connection = True
        self.reply(405, "Only QC sidecar POST and read-only GET/HEAD are permitted")

    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_CONNECT = do_TRACE = forbidden_method


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True)
    parser.add_argument("--port", type=int, default=43194)
    parser.add_argument("--upstream-port", type=int, default=8097)
    parser.add_argument("--allow-net", action="append", default=[])
    parser.add_argument("--public-access", action="store_true", help="Allow clients from any source network")
    parser.add_argument("--allow-host", action="append", default=[])
    parser.add_argument("--allow-egress-ip", action="append", default=[])
    args = parser.parse_args()
    with QCShareServer((args.bind, args.port), args.upstream_port, args.allow_net,
                       args.allow_host, args.allow_egress_ip, public_access=args.public_access) as server:
        server.require_qc_backend()
        print(f"QC platform (public_access={args.public_access}): http://{args.bind}:{args.port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
