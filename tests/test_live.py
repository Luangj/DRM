import json
import time

import pytest
from tests.conftest import client as make_client

from app import activity, db
from app.main import app


def test_signature_roundtrip_and_tamper():
    ts = str(int(time.time()))
    sig = activity.sign("s3cret", "a@b.com", ts)
    assert activity.verify("s3cret", "a@b.com", ts, sig)
    assert not activity.verify("s3cret", "x@b.com", ts, sig)          # different email
    assert not activity.verify("other", "a@b.com", ts, sig)           # wrong secret
    assert not activity.verify("s3cret", "a@b.com", str(int(ts) - 3600), sig)  # stale


def test_private_urls_blocked(monkeypatch):
    monkeypatch.delenv("ALLOW_LOCAL_ACTIVITY", raising=False)
    for url in ("http://example.com/x", "https://127.0.0.1/x", "https://localhost/x", "https://10.0.0.5/x",
                "https://169.254.169.254/latest/meta-data"):
        with pytest.raises(activity.ActivityError):
            activity.check_url(url)


def test_validate_rejects_garbage_and_unknown_types():
    with pytest.raises(activity.ActivityError):
        activity.validate({"events": "nope"})
    with pytest.raises(activity.ActivityError):
        activity.validate({"events": [{"at": "2026-01-01T00:00:00Z", "type": "hack", "detail": "x"}]})
    with pytest.raises(activity.ActivityError):
        activity.validate({"events": [{"at": "not a date", "type": "usage", "detail": "x"}]})
    ok = activity.validate({"events": [{"at": "2026-01-01T00:00:00Z", "type": "usage", "detail": "x"}]})
    assert ok["contacts"] == {"emails": 0, "tickets": 0, "refund_requests": 0}


def test_http_source_end_to_end_against_a_local_merchant(monkeypatch):
    """Spin up the example merchant endpoint on localhost and fetch through the real HTTP path."""
    import threading
    import uvicorn
    from fastapi import FastAPI, Header, HTTPException

    secret = "shared-secret"
    m = FastAPI()

    @m.get("/dispute-activity")
    def ep(email: str, x_timestamp: str = Header(""), x_signature: str = Header("")):
        if not activity.verify(secret, email, x_timestamp, x_signature):
            raise HTTPException(401)
        return {"events": [{"at": "2026-06-17T16:38:00Z", "type": "signup", "detail": "Account created"}]}

    cfg = uvicorn.Config(m, port=8911, log_level="error")
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)
    monkeypatch.setenv("ALLOW_LOCAL_ACTIVITY", "1")
    try:
        good = activity.HttpActivitySource("http://127.0.0.1:8911/dispute-activity", secret).get("a@b.com")
        assert good["events"][0]["detail"] == "Account created"
        with pytest.raises(activity.ActivityError):   # wrong secret -> merchant says 401
            activity.HttpActivitySource("http://127.0.0.1:8911/dispute-activity", "wrong").get("a@b.com")
    finally:
        server.should_exit = True
        t.join(timeout=5)


def test_webhook_refuses_without_valid_signature(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    c = make_client()
    r = c.post("/webhooks/stripe", content=json.dumps({"type": "charge.dispute.created"}),
               headers={"stripe-signature": "t=1,v1=bad"})
    assert r.status_code == 400


def test_webhook_valid_signature_drafts_once(monkeypatch):
    import stripe as stripe_sdk
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    body = json.dumps({"id": "evt_1", "object": "event", "type": "charge.dispute.created",
                       "data": {"object": {"id": "dp_dd_1"}}})
    ts = int(time.time())
    sig = stripe_sdk.WebhookSignature._compute_signature(f"{ts}.{body}", "whsec_test")
    h = {"stripe-signature": f"t={ts},v1={sig}"}
    c = make_client()
    assert c.post("/webhooks/stripe", content=body, headers=h).status_code == 200
    assert c.post("/webhooks/stripe", content=body, headers=h).status_code == 200   # Stripe retry
    drafted = [a for a in db.audit_for("dp_dd_1") if a["action"] == "drafted"]
    assert len(drafted) == 1


def test_audit_records_stage_and_submit():
    c = make_client()
    c.post("/disputes/dp_fr_1/stage", data={"ev_uncategorized_text": "x"}, follow_redirects=True)
    c.post("/disputes/dp_fr_1/submit", data={"confirm": "yes"}, follow_redirects=True)
    actions = [a["action"] for a in db.audit_for("dp_fr_1")]
    assert "staged" in actions and "submitted" in actions


def test_real_stripe_charge_normalisation_handles_sdk_objects():
    """Regression: Stripe SDK returns objects, not dicts. Email must fall back to the Customer."""
    from types import SimpleNamespace
    from app.stripe_adapter import RealStripe

    class Obj(dict):
        def to_dict(self):
            return dict(self)

    rs = RealStripe.__new__(RealStripe)
    rs.kw = {}
    rs.s = SimpleNamespace(Customer=SimpleNamespace(retrieve=lambda *a, **k: SimpleNamespace(email="x@y.com", name="X")),
                           Invoice=SimpleNamespace(retrieve=lambda *a, **k: SimpleNamespace(billing_reason="subscription_cycle")))
    out = rs._charge(Obj(id="ch_1", customer="cus_1", billing_details={"email": None}, invoice="in_1"))
    assert out["billing_details"]["email"] == "x@y.com" and out["billing_reason"] == "subscription_cycle"
