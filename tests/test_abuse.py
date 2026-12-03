"""A stranger with no password must not be able to: guess the password by faking their IP, lock the owner
out, crash the server with huge requests, flood it, or fill the disk. Plus the deadline alarm."""
import time

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app import db, guard, main
from tests.conftest import client

PW = "owner-password-123"


# ---------- client IP can't be faked ------------------------------------------

def test_fake_forwarded_for_is_ignored_unless_the_platform_sets_it(monkeypatch):
    fake = {"x-forwarded-for": "6.6.6.6", "fly-client-ip": "6.6.6.6"}
    monkeypatch.setattr(guard, "CLIENT_IP_HEADER", "")
    assert guard.client_ip(fake, "203.0.113.9") == "203.0.113.9"          # plain host: TCP peer only
    monkeypatch.setattr(guard, "CLIENT_IP_HEADER", "fly-client-ip")
    assert guard.client_ip({"fly-client-ip": "198.51.100.7"}, "10.0.0.1") == "198.51.100.7"
    monkeypatch.setattr(guard, "CLIENT_IP_HEADER", "x-forwarded-for")      # Azure appends the real IP last
    assert guard.client_ip({"x-forwarded-for": "6.6.6.6, 198.51.100.7:51234"}, "10.0.0.1") == "198.51.100.7"
    assert guard.client_ip({"x-forwarded-for": "[2001:db8::1]:443"}, "10.0.0.1") == "2001:db8::1"
    assert guard.client_ip({"x-forwarded-for": "not-an-ip"}, "10.0.0.1") == "10.0.0.1"


def _login(c, pw, **headers):
    return c.post("/login", data={"password": pw}, headers=headers, follow_redirects=False).status_code


def test_faking_ips_does_not_get_more_guesses_and_owner_is_not_locked_out(fresh, monkeypatch):
    monkeypatch.setattr(main, "PASSWORD", PW)
    monkeypatch.setattr(guard, "CLIENT_IP_HEADER", "fly-client-ip")
    attacker = client()
    codes = [_login(attacker, "guess", **{"fly-client-ip": "198.51.100.66", "x-forwarded-for": f"10.0.0.{i}"})
             for i in range(60)]
    assert codes[:5] == [401] * 5 and set(codes[5:]) == {429}
    assert _login(client(), PW, **{"fly-client-ip": "203.0.113.5"}) == 303   # owner from their own IP


def test_global_cap_still_stops_a_botnet(fresh, monkeypatch):
    monkeypatch.setattr(main, "PASSWORD", PW)
    monkeypatch.setattr(main, "FAIL_GLOBAL", 20)
    monkeypatch.setattr(guard, "CLIENT_IP_HEADER", "fly-client-ip")
    c = client()
    codes = [_login(c, "guess", **{"fly-client-ip": f"198.51.100.{i}"}) for i in range(25)]
    assert codes.count(401) == 20 and codes[-1] == 429


def test_throttled_attempts_do_not_fill_the_database(fresh, monkeypatch):
    monkeypatch.setattr(main, "PASSWORD", PW)
    c = client()
    for _ in range(200):
        _login(c, "guess")
    rows = [r for r in db._all("SELECT action FROM audit")]
    assert len(rows) == 5 and {r["action"] for r in rows} == {"login_failed"}


def test_old_failed_logins_are_pruned_but_real_history_is_kept(fresh):
    db._run("INSERT INTO audit(ts,dispute_id,actor,action,detail) VALUES(?,?,?,?,?)", (1, "-", "x", "login_failed", ""))
    db._run("INSERT INTO audit(ts,dispute_id,actor,action,detail) VALUES(?,?,?,?,?)", (1, "dp_1", "admin", "submitted", ""))
    db.log("-", "x", "login_failed")
    assert db.prune_login_noise() == 1
    assert sorted(r["action"] for r in db._all("SELECT action FROM audit")) == ["login_failed", "submitted"]


# ---------- request size and flood limits ----------------------------------

def test_huge_bodies_are_refused_before_they_are_read(fresh, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    c = client()
    big = b"a" * (guard.BODY_LIMITS["/webhooks/stripe"] + 1)
    assert c.post("/webhooks/stripe", content=big).status_code == 413

    def chunks():  # no Content-Length: must be cut off while streaming
        for _ in range(64):
            yield b"a" * 65536
    assert c.post("/webhooks/stripe", content=chunks()).status_code == 413
    r = c.post("/login", content=chunks(), headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code in (400, 413)
    assert c.post("/login", content=b"x", headers={"content-length": "abc"}).status_code in (400, 413)


def test_normal_sized_evidence_still_fits(fresh):
    r = client().post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "é" * 150_000},
                      follow_redirects=False)
    assert r.status_code == 303   # 150,000 accented chars URL-encode to ~1.35 MB, under the 2 MB cap


def _tiny_app(limiter):
    inner = Starlette(routes=[Route("/", lambda r: PlainTextResponse("ok")),
                              Route("/healthz", lambda r: PlainTextResponse("ok"))])
    return TestClient(guard.Guard(inner, limiter))


def test_rate_limit_per_ip_and_health_check_exempt():
    c = _tiny_app(guard.RateLimiter(per_minute=10))
    codes = [c.get("/").status_code for _ in range(15)]
    assert codes.count(200) == 10 and codes[-1] == 429
    assert all(c.get("/healthz").status_code == 200 for _ in range(20))


def test_rate_limiter_resets_each_minute_and_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(guard, "MAX_TRACKED_IPS", 100)
    lim = guard.RateLimiter(per_minute=2)
    t = 1_000_000.0
    assert [lim.allow("a", t) for _ in range(3)] == [True, True, False]
    assert lim.allow("a", t + 60)
    for i in range(5000):
        lim.allow(f"ip{i}", t + 60)
    assert len(lim._counts) <= 101


def test_real_app_runs_the_guard_before_sessions_and_routes():
    order = [m.cls for m in main.app.user_middleware]   # outermost first
    from starlette.middleware.sessions import SessionMiddleware
    assert order.index(guard.Guard) < order.index(SessionMiddleware)


# ---------- deadline alarm ---------------------------------------------------

def test_deadline_alarm_once_per_day_and_never_for_submitted(fresh, monkeypatch):
    sent = []
    monkeypatch.setattr(main, "send_alert", lambda text: sent.append(text) or True)
    now = time.time()
    fresh.disputes["dp_dd_1"]["evidence_details"]["due_by"] = int(now + 86400)
    fresh.disputes["dp_dd_2"]["evidence_details"].update(due_by=int(now + 3600), submission_count=1)
    assert main.check_deadlines(now) == ["dp_dd_1"]
    assert "dp_dd_1" in sent[0] and "$39.00" in sent[0] and "@" not in sent[0]   # no customer email
    assert main.check_deadlines(now + 3600) == []                 # same day: no repeat
    assert main.check_deadlines(now + 86400 - 60) == ["dp_dd_1"]  # next day, still open: again
    assert [a["action"] for a in db.audit_for("dp_dd_1")].count("deadline_alert") == 2


def test_dashboard_banner_for_due_soon(fresh):
    assert "due within" not in client().get("/").text
    fresh.disputes["dp_dd_1"]["evidence_details"]["due_by"] = int(time.time() + 7200)
    r = client().get("/")
    assert "1 dispute due within 3 days" in r.text and 'href="/disputes/dp_dd_1"' in r.text


def test_alert_failure_never_breaks_the_app(fresh, monkeypatch):
    monkeypatch.setattr(main, "ALERT_URL", "https://127.0.0.1:9/nothing-here")
    assert main.send_alert("x") is False
