#!/usr/bin/env python3
"""Read-only standalone gateway for the QC analytics dashboard.

The regular QC gateway exposes the dashboard at ``/qc_analytics.html`` on
43194.  This companion process deliberately exposes only that dashboard and
its aggregate analytics API, with the dashboard at the root URL.  It shares
the existing loopback QC backend, company-network allowlist and same-origin
guards from :mod:`qc_share_proxy`; no recording or annotation write route is
reachable from this port.
"""
from __future__ import annotations

import argparse
import html
import http.client
from urllib.parse import urlsplit

import qc_share_proxy as base


ANALYTICS_STATIC = {"/", "/index.html", "/qc_analytics.html",
                    "/qc_analytics.js", "/qc_analytics.css"}


def analytics_path(target: str, method: str) -> bool:
    """Allow only dashboard assets and the read-only aggregate API."""
    if method not in {"GET", "HEAD"}:
        return False
    parsed = base.parsed_target(target)
    if parsed is None:
        return False
    _, path = parsed
    return path in ANALYTICS_STATIC or path == "/api/qc/analytics"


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
                self.server.require_qc_backend()
                self.relay("GET")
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
                 egress_ips=(), qc_url="http://qc.example.invalid:43194/"):
        value = urlsplit(qc_url)
        if (value.scheme not in {"http", "https"} or not value.hostname
                or value.username or value.password or value.query or value.fragment
                or value.path not in {"", "/"}):
            raise ValueError("QC URL must be an explicit HTTP(S) origin")
        self.qc_url = qc_url.rstrip("/") + "/"
        super().__init__(addr, upstream_port, networks, allowed_hosts, egress_ips)
        self.RequestHandlerClass = AnalyticsHandler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True)
    parser.add_argument("--port", type=int, default=43195)
    parser.add_argument("--upstream-port", type=int, default=8096)
    parser.add_argument("--qc-url", default="http://qc.example.invalid:43194/")
    parser.add_argument("--allow-net", action="append", required=True)
    parser.add_argument("--allow-host", action="append", default=[])
    parser.add_argument("--allow-egress-ip", action="append", default=[])
    args = parser.parse_args()
    with AnalyticsServer((args.bind, args.port), args.upstream_port,
                         args.allow_net, args.allow_host, args.allow_egress_ip,
                         args.qc_url) as server:
        server.require_qc_backend()
        print(f"Company QC analytics: http://{args.bind}:{args.port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
