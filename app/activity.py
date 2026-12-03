"""Where a merchant's own data comes from.

HttpActivitySource calls an endpoint the merchant adds to their app:
    GET {url}?email=<customer email>
    headers: X-Timestamp, X-Signature = HMAC-SHA256(secret, f"{timestamp}.{email}")
The merchant verifies the signature (shared helper below) and returns JSON like fixtures.py's
activity dicts. We never get database access - only what the endpoint chooses to return.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from . import fixtures
from .db import DATA_DIR
from .engine import parse


class ActivityError(Exception):
    pass


# ---- signing (shared by us and the merchant's endpoint) -----------------

def sign(secret: str, email: str, timestamp: str) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.{email}".encode(), hashlib.sha256).hexdigest()


def verify(secret: str, email: str, timestamp: str, signature: str, max_age: int = 300) -> bool:
    try:
        fresh = abs(time.time() - int(timestamp)) <= max_age
    except (TypeError, ValueError):
        return False
    return fresh and hmac.compare_digest(sign(secret, email, timestamp), signature or "")


# ---- safety: merchant-supplied URLs must not reach our internal network --

def check_url(url: str) -> None:
    u = urllib.parse.urlparse(url)
    allow_local = os.environ.get("ALLOW_LOCAL_ACTIVITY") == "1"
    if u.scheme != "https" and not (allow_local and u.scheme == "http"):
        raise ActivityError("Activity URL must be https.")
    if not u.hostname:
        raise ActivityError("Activity URL has no host.")
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except socket.gaierror:
        raise ActivityError("Activity URL host does not resolve.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved) and not allow_local:
            raise ActivityError("Activity URL points at a private address.")


# ---- schema: never trust what comes back --------------------------------

TYPES = {"signup", "login", "usage", "delivery", "cancel_requested", "subscription_cancelled", "account_deleted"}


def validate(data) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise ActivityError("Response must be an object with an 'events' list.")
    events = []
    for i, ev in enumerate(data["events"][:2000]):
        if not isinstance(ev, dict) or not isinstance(ev.get("detail"), str) or not ev["detail"].strip():
            raise ActivityError(f"events[{i}] needs a text 'detail'.")
        if ev.get("type") not in TYPES:
            raise ActivityError(f"events[{i}] has unknown type {ev.get('type')!r}; allowed: {sorted(TYPES)}")
        try:
            if not isinstance(ev.get("at"), str):
                raise TypeError
            parse(ev["at"])
            if datetime.fromisoformat(ev["at"].replace("Z", "+00:00")).tzinfo is None:
                raise ActivityError(f"events[{i}] 'at' needs a timezone, e.g. 2026-08-01T12:00:00Z.")
        except ActivityError:
            raise
        except Exception:
            raise ActivityError(f"events[{i}] has an unreadable 'at' timestamp.")
        events.append({"at": ev["at"], "type": ev["type"], "detail": ev["detail"][:300], "ip": _ip(ev.get("ip"), i)})
    out: dict = {"events": events}
    if data.get("customer_email") is not None:
        out["customer_email"] = _text(data["customer_email"], "customer_email", 320)
    if data.get("purchase_ip") is not None:
        out["purchase_ip"] = _ip(data["purchase_ip"], None)
    for key, fields in (("product", ("description",)),
                        ("terms", ("version_date", "url", "shown_at", "cancellation_text", "refund_text"))):
        if data.get(key) is not None:
            if not isinstance(data[key], dict):
                raise ActivityError(f"'{key}' must be an object.")
            out[key] = {f: _text(data[key][f], f"{key}.{f}", 5000) for f in fields if data[key].get(f) is not None}
    c = data.get("contacts")
    if c is not None and not isinstance(c, dict):
        raise ActivityError("'contacts' must be an object.")
    out["contacts"] = {k: _count((c or {}).get(k, 0), k) for k in ("emails", "tickets", "refund_requests")}
    return out


def _text(v, name: str, limit: int) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ActivityError(f"'{name}' must be non-empty text.")
    return v.strip()[:limit]


def _count(v, name: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ActivityError(f"contacts.{name} must be a whole number of 0 or more.")
    return v


def _ip(v, i):
    if v is None:
        return None
    try:
        return str(ipaddress.ip_address(v))
    except (TypeError, ValueError):
        where = f"events[{i}].ip" if i is not None else "purchase_ip"
        raise ActivityError(f"'{where}' is not an IP address.")


# ---- sources ------------------------------------------------------------

class FixtureActivitySource:
    """Demo data, plus optional extra TEST activity written by scripts/make_test_disputes.py."""

    def __init__(self):
        self.data = fixtures.build()["activity"]
        extra = os.environ.get("TEST_ACTIVITY_FILE") or str(DATA_DIR / "test_activity.json")
        if os.path.exists(extra):
            with open(extra, encoding="utf-8") as f:
                self.data.update(json.load(f))

    def get(self, email):
        return self.data.get(email or "", {})


class HttpActivitySource:
    def __init__(self, url: str, secret: str, timeout: float = 10.0):
        self.url, self.secret, self.timeout = url, secret, timeout

    def get(self, email):
        if not email:
            raise ActivityError("Charge has no customer email to look up.")
        check_url(self.url)
        ts = str(int(time.time()))
        req = urllib.request.Request(
            f"{self.url}?{urllib.parse.urlencode({'email': email})}",
            headers={"X-Timestamp": ts, "X-Signature": sign(self.secret, email, ts), "Accept": "application/json"})
        try:
            # nosec B310: check_url() above only allows https (http only with ALLOW_LOCAL_ACTIVITY=1)
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # nosec B310
                body = r.read(2_000_000)
        except urllib.error.HTTPError as e:
            raise ActivityError(f"Merchant endpoint returned HTTP {e.code}.")
        except Exception as e:  # timeouts, connection errors
            raise ActivityError(f"Could not reach merchant endpoint ({type(e).__name__}).")
        try:
            return validate(json.loads(body))
        except json.JSONDecodeError:
            raise ActivityError("Merchant endpoint did not return JSON.")


def from_env():
    url = os.environ.get("ACTIVITY_URL")
    if url:
        secret = os.environ.get("ACTIVITY_SECRET") or ""
        if len(secret) < 16:
            raise RuntimeError("ACTIVITY_URL is set, so ACTIVITY_SECRET (16+ chars, shared with the merchant) "
                               "is required too.")
        check_url(url)  # fail at startup, not on the first dispute
        return HttpActivitySource(url, secret)
    return FixtureActivitySource()
