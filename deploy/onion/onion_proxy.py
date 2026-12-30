#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Read-only loopback gateway for ChartXMR's Tor v3 .onion Hidden Service.

Binds strictly to 127.0.0.1:8088 behind Tor's HiddenServicePort 80.
Security & DoS properties:
  * GET and HEAD only (405 on everything else, except the OPTIONS question a browser asks
    before it reads the public price API; no other /api/ path is reachable).
  * Strict exact path allowlist + canonicalized query parameters so random query
    strings over Tor can never bust the cache (every possible copy fits in MAX_COPIES).
  * Single-flight lock per cache key + short in-memory TTLs so a Tor flood
    produces at most 1 upstream HTTPS request per TTL window.
  * Zero visitor access logs, zero cookies forwarded, zero secrets or local node
    access (runs under systemd DynamicUser=yes, ProtectHome=true).
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx

UPSTREAM_URL = (os.environ.get("UPSTREAM_URL") or "https://www.chartxmr.com").strip().rstrip("/")
LISTEN_HOST = (os.environ.get("ONION_LISTEN_HOST") or "127.0.0.1").strip()
LISTEN_PORT = int(os.environ.get("ONION_LISTEN_PORT") or "8088")
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT") or "12.0")

# Exact allowlist of public read-only paths and their in-memory cache TTL (seconds).
STATIC_TTL = 3600.0
PAGE_TTL = 60.0
ALLOWED_PATHS: dict[str, float] = {
    "/": PAGE_TTL,
    "/lite": 12.0,
    "/lite/30d": 12.0,
    "/lite/90d": 12.0,
    "/lite/1y": 12.0,
    "/lite/all": 12.0,
    "/lite/btc": 12.0,
    "/lite/btc/30d": 12.0,
    "/lite/btc/90d": 12.0,
    "/lite/btc/1y": 12.0,
    "/lite/btc/all": 12.0,
    "/quotes": 8.0,
    "/candles": 60.0,
    "/health": 15.0,
    "/status.json": 30.0,
    "/depth/history": 300.0,
    "/terms": PAGE_TTL,
    "/developers": PAGE_TTL,
    "/api-terms": PAGE_TTL,
    "/embed": PAGE_TTL,
    "/api/v1/price": 15.0,
    "/api/v1/status": 15.0,
    "/api/v1/openapi.json": STATIC_TTL,
    "/privacy": PAGE_TTL,
    "/pages.css": STATIC_TTL,
    "/robots.txt": STATIC_TTL,
    "/manifest.webmanifest": STATIC_TTL,
    "/vendor/lightweight-charts-5.0.8.js": STATIC_TTL,
    "/favicon.ico": STATIC_TTL,
    "/favicon-16.png": STATIC_TTL,
    "/favicon-32.png": STATIC_TTL,
    "/favicon-48.png": STATIC_TTL,
    "/apple-touch-icon.png": STATIC_TTL,
    "/apple-touch-icon-precomposed.png": STATIC_TTL,
    "/icon-192.png": STATIC_TTL,
    "/icon-512.png": STATIC_TTL,
    "/icon-maskable-512.png": STATIC_TTL,
    "/logo-mark.png": STATIC_TTL,
    "/link-card.png": STATIC_TTL,
    "/support-blocks.jpg": STATIC_TTL,
    "/support-blocks.bin": STATIC_TTL,
    "/fonts/Geist-Variable.woff2": STATIC_TTL,
    "/fonts/Geist-Bold.woff2": STATIC_TTL,
    "/fonts/GeistMono-Regular.woff2": STATIC_TTL,
    "/fonts/GeistMono-Medium.woff2": STATIC_TTL,
}

BASE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(), bluetooth=(), browsing-topics=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Permitted-Cross-Domain-Policies": "none",
}
# As on the site itself: the embeddable chart may be framed by other sites and the public price API read by them. Nothing else may.
OPEN_API_PATHS = ("/api/v1/price", "/api/v1/status", "/api/v1/openapi.json")
PREFLIGHT = {"Access-Control-Allow-Methods": "GET, HEAD, OPTIONS", "Access-Control-Allow-Headers": "*", "Access-Control-Max-Age": "86400"}


def base_headers(path: str) -> dict[str, str]:
    headers = dict(BASE_HEADERS)
    if path == "/embed":
        del headers["X-Frame-Options"]
    if path in ("/embed", "/logo-mark.png", *OPEN_API_PATHS):
        headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    if path in OPEN_API_PATHS:
        headers["Access-Control-Allow-Origin"] = "*"
    return headers


EMBED_OPTIONS = {'unit': ('usd', 'btc', 'eur', 'aud', 'brl', 'cad', 'chf', 'cny', 'czk', 'dkk', 'gbp', 'hkd', 'huf', 'idr', 'ils', 'inr', 'isk', 'jpy', 'krw', 'mxn',
                          'myr', 'nok', 'nzd', 'php', 'pln', 'ron', 'sek', 'sgd', 'thb', 'try', 'zar'),
                 'tf': ('1d', '1m', '1w', '1y', '3m'), 'style': ('bars', 'candles')}

MAX_THREADS = 48
MAX_COPIES = 128
_CACHE: dict[str, tuple[float, int, dict[str, str], bytes]] = {}
_CACHE_LOCK = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}
_CLIENT: httpx.Client | None = None


def canonical_target(raw_target: str) -> tuple[str, float] | None:
    """Validate and canonicalize an incoming path+query into a bounded cache key."""
    parts = urlsplit(raw_target)
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    ttl = ALLOWED_PATHS.get(path)
    if ttl is None:
        return None
    qs = parse_qs(parts.query, keep_blank_values=False)
    if path == "/candles":
        unit = (qs.get("unit") or ["usd"])[0].lower()
        unit = unit if unit in EMBED_OPTIONS["unit"] else "usd"
        return f"/candles?limit=10000&unit={unit}", ttl
    if path in ("/api/v1/price", "/embed") and qs.get("accept_terms") == ["yes"]:
        # The embed page is the same for every option: its script reads them from the visitor's own address. One copy serves them all.
        return f"{path}?accept_terms=yes", ttl
    return path, ttl


def _key_lock(key: str) -> threading.Lock:
    with _CACHE_LOCK:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[key] = lock
        return lock


def _price_too_old(key: str, body: bytes) -> bool:
    # The gateway never repeats a price whose own reading time is over 10 minutes old.
    if not key.startswith(("/api/v1/price", "/quotes")):
        return False
    try:
        at = json.loads(body).get("price_read_at" if key.startswith("/quotes") else "updated_at")
        if not at:
            return False
        return time.time() - datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() > 600
    except Exception:
        return True


def fetch_cached(key: str, ttl: float) -> tuple[int, dict[str, str], bytes]:
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now and not _price_too_old(key, hit[3]):
            return hit[1], hit[2], hit[3]

    lock = _key_lock(key)
    with lock:
        now = time.monotonic()
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit and hit[0] > now and not _price_too_old(key, hit[3]):
                return hit[1], hit[2], hit[3]

        assert _CLIENT is not None
        try:
            resp = _CLIENT.get(UPSTREAM_URL + key)
        except Exception:
            # Serve stale entry briefly if upstream had a transient hiccup.
            limit = float("inf") if ttl >= STATIC_TTL else 60.0 if key.startswith("/api/v1/price") else 600.0
            if hit and time.monotonic() - hit[0] <= limit and not _price_too_old(key, hit[3]):
                return hit[1], hit[2], hit[3]
            body = b'{"detail":"Upstream temporarily unavailable"}'
            return 502, {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}, body

        headers: dict[str, str] = {}
        ct = resp.headers.get("content-type")
        if ct:
            headers["Content-Type"] = ct
        csp = resp.headers.get("content-security-policy")
        if csp:
            headers["Content-Security-Policy"] = csp
        else:
            headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        cc = resp.headers.get("cache-control") or ""
        headers["Cache-Control"] = "no-store" if ("no-store" in cc or resp.status_code >= 400) else "no-cache"

        status = resp.status_code
        body = resp.content
        if 200 <= status < 300 and "no-store" not in cc:
            with _CACHE_LOCK:
                if len(_CACHE) >= MAX_COPIES:
                    _CACHE.clear()
                _CACHE[key] = (time.monotonic() + ttl, status, headers, body)
        elif 200 <= status < 300:
            with _CACHE_LOCK:
                _CACHE.pop(key, None)  # a newer answer that may not be kept replaces the old copy
        return status, headers, body


class OnionGatewayHandler(BaseHTTPRequestHandler):
    server_version = "ChartXMROnion/1.0"
    sys_version = ""
    timeout = 15

    def log_message(self, fmt: str, *args: object) -> None:
        # Privacy by design: never log visitor requests or timestamps.
        return

    def _reject(self, code: int, msg: bytes) -> None:
        self.send_response(code)
        for k, v in BASE_HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(msg)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(msg)

    def _handle_read(self) -> None:
        resolved = canonical_target(self.path)
        if resolved is None:
            self._reject(404, b"Not found\n")
            return
        key, ttl = resolved
        status, headers, body = fetch_cached(key, ttl)
        self.send_response(status)
        for k, v in base_headers(key.partition("?")[0]).items():
            self.send_header(k, v)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_read()

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_read()

    def do_POST(self) -> None:  # noqa: N802
        self._reject(405, b"Method not allowed (read-only mirror)\n")

    do_PUT = do_DELETE = do_PATCH = do_POST

    def do_OPTIONS(self) -> None:  # noqa: N802
        resolved = canonical_target(self.path)
        path = resolved[0].partition("?")[0] if resolved else ""
        if path not in OPEN_API_PATHS:
            self._reject(405, b"Method not allowed (read-only mirror)\n")
            return
        self.send_response(204)
        for k, v in {**base_headers(path), **PREFLIGHT}.items():
            self.send_header(k, v)
        self.end_headers()


class BoundedServer(ThreadingHTTPServer):
    """Serves at most MAX_THREADS requests at once; more are closed straight away, so slow connections can't pile up."""

    daemon_threads = True

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self._slots = threading.BoundedSemaphore(MAX_THREADS)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address) -> None:
        # A visitor who leaves mid-answer is not an error, and the default would write a line with the time for each one.
        error = sys.exc_info()[1]
        if not isinstance(error, (ConnectionError, TimeoutError)):
            print(f"Request failed: {type(error).__name__}", file=sys.stderr, flush=True)


def main() -> int:
    global _CLIENT
    if LISTEN_HOST not in ("127.0.0.1", "::1", "localhost") and os.environ.get("ALLOW_NON_LOOPBACK") != "1":
        print(f"Refusing to bind onion gateway to non-loopback address {LISTEN_HOST}", file=sys.stderr)
        return 2
    _CLIENT = httpx.Client(
        timeout=httpx.Timeout(UPSTREAM_TIMEOUT),
        follow_redirects=True,
        headers={"User-Agent": "ChartXMROnionMirror/1.0 (+read-only-tor-hidden-service)"},
        limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
    )
    server = BoundedServer((LISTEN_HOST, LISTEN_PORT), OnionGatewayHandler)
    print(f"ChartXMR read-only onion gateway listening on http://{LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM_URL}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        _CLIENT.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
