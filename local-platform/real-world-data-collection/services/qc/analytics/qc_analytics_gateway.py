#!/usr/bin/env python3
"""Standalone analytics with a narrowly scoped collection-idle sidecar API.

Raw recordings and QC annotations remain unreachable for writes on this port.
"""
from __future__ import annotations

import gzip
from qc_analytics_snapshots import Snapshots, target
import argparse
import html
import http.client
from urllib.parse import urlsplit

import qc_share_proxy as base


ANALYTICS_STATIC = {"/", "/index.html", "/qc_analytics.html",
                    "/qc_analytics.js", "/qc_analytics.css"}


def analytics_path(target: str, method: str) -> bool:
    """Allow dashboard reads and only collection-idle mutations."""
    parsed = base.parsed_target(target)
    if parsed is None:
        return False
    _, path = parsed
    if method == "POST":
        return path in {"/api/qc/idle", "/api/qc/idle/delete"}
    return method in {"GET", "HEAD"} and (path in ANALYTICS_STATIC or path in {"/api/qc/analytics", "/api/qc/idle"})


class AnalyticsHandler(base.QCShareHandler):
    server_version = "VLNCompanyQCAnalytics/1"

    def relay(self, method, body=None):
        if base.parsed_target(self.path)[1] != "/qc_analytics.html":
            return super().relay(method, body)
        conn, response = self.server.upstream("GET", self.path)
        try:
            raw = response.read(base.MAX_RESPONSE_BODY + 1)
            if len(raw) > base.MAX_RESPONSE_BODY:
                raise ValueError("Oversized analytics HTML")
            # The dashboard is shared with the QC service. Its back link must
            # leave this analytics-only origin, not reload this page.
            raw = base.share_html(raw).replace(
                b'href="/"',
                ('href="' + html.escape(self.server.qc_url, quote=True) + '"').encode())
            self.response_headers(response.status,
                                  response.getheader("Content-Type", "text/html; charset=utf-8"),
                                  len(raw))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)
        finally:
            conn.close()

    def handle_allowed(self, method):
        self.close_connection = True
        try:
            if not self.authorized_peer():
                return
            original_path = self.path
            parsed = base.parsed_target(original_path)
            if parsed is not None:
                split, path = parsed
                # The browser-facing root is the analytics HTML document;
                # preserve query strings so future dashboard parameters are
                # not silently discarded.
                if method in {"GET", "HEAD"} and path in {"/", "/index.html"}:
                    self.path = "/qc_analytics.html"
                    if split.query:
                        self.path += "?" + split.query
            if not analytics_path(self.path, method):
                self.reply(404 if method != "POST" else 405,
                           "analytics dashboard route required")
                return
            if not self.server.slots.acquire(blocking=False):
                self.reply(429, "analytics busy; retry shortly")
                return
            try:
                raw = self.post_body() if method == "POST" else None
                if method == "POST" and raw is None:
                    return
                if method in {'GET','HEAD'} and parsed and parsed[1]=='/api/qc/analytics':
                    try: url = target(parsed[0].query)
                    except ValueError:
                        self.reply(400,'invalid date parameter'); return
                    status, packed, age = self.server.snapshots.get(url)
                    if status != 200:
                        self.reply(status,'refreshing' if status==202 else 'analytics snapshot unavailable'); return
                    compressed = 'gzip' in [v.strip().lower() for v in self.headers.get('Accept-Encoding','').split(',')]
                    raw = packed if compressed else gzip.decompress(packed)
                    self.response_headers(200,'application/json; charset=utf-8',len(raw))
                    if compressed: self.send_header('Content-Encoding','gzip')
                    self.send_header('Vary','Accept-Encoding')
                    self.send_header('X-Snapshot-Age',str(age)); self.end_headers()
                    if method=='GET': self.wfile.write(raw)
                    return
                self.server.require_qc_backend()
                self.relay("POST" if method == "POST" else "GET", raw)
            finally:
                self.server.slots.release()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (OSError, ValueError, http.client.HTTPException):
            if not self.response_started:
                self.reply(502, "QC analytics backend unavailable; retry shortly")


class AnalyticsServer(base.QCShareServer):
    """QCShareServer with a strict analytics-only request handler."""

    def __init__(self, addr, upstream_port, networks, allowed_hosts=(),
                 egress_ips=(), qc_url="http://127.0.0.1:43194/", *, public_access=False):
        value = urlsplit(qc_url)
        if (value.scheme not in {"http", "https"} or not value.hostname
                or value.username or value.password or value.query or value.fragment
                or value.path not in {"", "/"}):
            raise ValueError("QC URL must be an explicit HTTP(S) origin")
        self.qc_url = qc_url.rstrip("/") + "/"
        super().__init__(addr, upstream_port, networks, allowed_hosts, egress_ips,
                         public_access=public_access)
        self.RequestHandlerClass = AnalyticsHandler
        self.snapshots = Snapshots(self, base.MAX_RESPONSE_BODY)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True)
    parser.add_argument("--port", type=int, default=43195)
    parser.add_argument("--upstream-port", type=int, default=8097)
    parser.add_argument("--qc-url", default="http://127.0.0.1:43194/")
    parser.add_argument("--allow-net", action="append", default=[])
    parser.add_argument("--public-access", action="store_true")
    parser.add_argument("--allow-host", action="append", default=[])
    parser.add_argument("--allow-egress-ip", action="append", default=[])
    args = parser.parse_args()
    with AnalyticsServer((args.bind, args.port), args.upstream_port,
                         args.allow_net, args.allow_host, args.allow_egress_ip,
                         args.qc_url, public_access=args.public_access) as server:
        server.require_qc_backend()
        print(f"Company QC analytics: http://{args.bind}:{args.port}/", flush=True)
        server.snapshots.get('/api/qc/analytics')
        server.serve_forever()


if __name__ == "__main__":
    main()
