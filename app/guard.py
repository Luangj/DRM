"""Protection against strangers on the internet: who is asking (an IP that can't be faked), how big a
request may be, and how many requests one IP may make. Pure ASGI, so it runs before any route code.

Client IP: behind a hosting platform's proxy, the TCP peer is the proxy, so the real client IP comes from a
header. Only a header the platform itself sets is trustworthy:
  Fly.io  -> Fly-Client-IP (the proxy overwrites it)
  Azure   -> the LAST entry of X-Forwarded-For (the platform appends it; earlier entries are client-supplied)
  other   -> CLIENT_IP_HEADER if set (e.g. cf-connecting-ip behind Cloudflare), else the TCP peer.
"""
from __future__ import annotations

import ipaddress
import json
import os
import threading
import time

from . import db

ON_FLY = bool(os.environ.get("FLY_APP_NAME"))
CLIENT_IP_HEADER = (os.environ.get("CLIENT_IP_HEADER")
                    or ("fly-client-ip" if ON_FLY else "x-forwarded-for" if db.ON_AZURE else "")).lower()

MAX_BODY = 2 * 2**20                      # Stripe's 150,000-character text limit fits with room to spare
BODY_LIMITS = {"/webhooks/stripe": 2**20}  # Stripe events are a few KB
RATE_PER_MIN = int(os.environ.get("RATE_LIMIT_PER_MINUTE") or 240)
RATE_EXEMPT = ("/healthz",)
MAX_TRACKED_IPS = 20_000


def _clean(value: str) -> str | None:
    v = value.strip()
    if v.startswith("["):                       # [v6]:port
        v = v[1:].split("]")[0]
    elif v.count(":") == 1:                     # v4:port
        v = v.split(":")[0]
    try:
        return str(ipaddress.ip_address(v))
    except ValueError:
        return None


def client_ip(headers: dict[str, str], peer: str | None) -> str:
    if CLIENT_IP_HEADER:
        raw = headers.get(CLIENT_IP_HEADER)
        if raw:
            if CLIENT_IP_HEADER == "x-forwarded-for":
                raw = raw.split(",")[-1]
            ip = _clean(raw)
            if ip:
                return ip
    return peer or "?"


def scope_ip(scope) -> str:
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
    peer = (scope.get("client") or (None,))[0]
    return client_ip(headers, peer)


async def _reply(send, status: int, message: str) -> None:
    body = json.dumps({"detail": message}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                            (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})


class RequestTooLarge(Exception):
    pass


class RateLimiter:
    """Fixed one-minute window per IP. Memory is bounded: old windows are dropped, and past
    MAX_TRACKED_IPS distinct IPs in one minute every new IP shares one bucket."""

    def __init__(self, per_minute: int = RATE_PER_MIN):
        self.per_minute = per_minute
        self._lock = threading.Lock()
        self._window = 0
        self._counts: dict[str, int] = {}

    def allow(self, ip: str, now: float | None = None) -> bool:
        if self.per_minute <= 0:
            return True
        window = int((now or time.time()) // 60)
        with self._lock:
            if window != self._window:
                self._window, self._counts = window, {}
            if ip not in self._counts and len(self._counts) >= MAX_TRACKED_IPS:
                ip = "overflow"
            n = self._counts[ip] = self._counts.get(ip, 0) + 1
            return n <= self.per_minute * (5 if ip == "overflow" else 1)


class Guard:
    def __init__(self, app, limiter: RateLimiter | None = None):
        self.app = app
        self.limiter = limiter or RateLimiter()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if not path.startswith(RATE_EXEMPT) and not self.limiter.allow(scope_ip(scope)):
            return await _reply(send, 429, "Too many requests. Slow down.")
        limit = BODY_LIMITS.get(path, MAX_BODY)
        for k, v in scope.get("headers") or []:
            if k.lower() == b"content-length":
                if not v.isdigit() or int(v) > limit:
                    return await _reply(send, 413, "Request too large.")
        seen = 0
        started = False

        async def limited_receive():
            nonlocal seen
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body") or b"")
                if seen > limit:  # chunked uploads have no Content-Length to check up front
                    raise RequestTooLarge()
            return msg

        async def tracking_send(msg):
            nonlocal started
            if msg["type"] == "http.response.start":
                started = True
            await send(msg)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except RequestTooLarge:
            if not started:
                await _reply(send, 413, "Request too large.")
