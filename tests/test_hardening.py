"""Security and failure-mode tests: CSRF, headers, deadlines, Stripe errors, webhooks, accept flow."""
import json
import time

from app import db, main
from app.stripe_adapter import StripeActionError
from tests.conftest import client


# ---------- CSRF + headers + health -----------------------------------------

def test_posts_without_or_with_wrong_csrf_are_refused(fresh):
    c = client()
    assert c.post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "x"}, csrf=None).status_code == 403
    assert c.post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "x"}, csrf="forged").status_code == 403
    assert c.post("/disputes/dp_dd_1/accept", data={"confirm": "yes"}, csrf=None).status_code == 403
    assert fresh.get_dispute("dp_dd_1")["status"] == "needs_response"
    assert not fresh.get_dispute("dp_dd_1")["evidence_details"]["has_evidence"]


def test_csrf_token_from_another_session_is_refused(fresh):
    other = client().token()
    c = client()
    c.get("/login")
    assert c.post("/disputes/dp_dd_1/accept", data={"confirm": "yes"}, csrf=other).status_code == 403


def test_security_headers(fresh):
    r = client().get("/")
    for h in ("content-security-policy", "x-frame-options", "x-content-type-options", "referrer-policy"):
        assert h in r.headers
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_healthz_and_no_api_docs(fresh):
    c = client()
    assert c.get("/healthz").json() == {"ok": True, "mode": "demo"}
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert c.get(path).status_code == 404


# ---------- staging rules ----------------------------------------------------

def test_only_known_evidence_fields_are_sent(fresh):
    c = client()
    c.post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "ok", "ev_hacker_field": "x",
                                            "ev_receipt": "file_injected", "other": "y"})
    ev = fresh.get_dispute("dp_dd_1")["evidence"]
    assert ev["uncategorized_text"] == "ok"
    assert "hacker_field" not in ev and "other" not in ev
    assert ev["receipt"].startswith("file_mock_")  # our uploaded receipt, not the typed value


def test_text_over_stripe_limit_is_refused(fresh):
    r = client().post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "x" * 150_001})
    assert r.status_code == 400 and "150,000" in r.text
    assert not fresh.get_dispute("dp_dd_1")["evidence_details"]["has_evidence"]


def test_deadline_passed_blocks_every_action(fresh):
    fresh.disputes["dp_dd_1"]["evidence_details"]["due_by"] = int(time.time()) - 60
    c = client()
    page = c.get("/disputes/dp_dd_1")
    assert "deadline passed" in page.text and "Approve &amp; submit" not in page.text
    assert c.post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "x"}).status_code == 409
    assert c.post("/disputes/dp_dd_1/submit", data={"confirm": "yes"}).status_code == 409
    assert c.post("/disputes/dp_dd_1/accept", data={"confirm": "yes"}).status_code == 409


def test_no_response_allowed_when_due_by_is_zero(fresh):
    fresh.disputes["dp_dd_1"]["evidence_details"]["due_by"] = 0
    assert client().post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "x"}).status_code == 409


def test_stripe_error_shows_a_page_not_a_crash(fresh, monkeypatch):
    def boom(*a, **k):
        raise StripeActionError("The evidence file is too large.")
    monkeypatch.setattr(fresh, "stage_evidence", boom)
    r = client().post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "x"})
    assert r.status_code == 502 and "evidence file is too large" in r.text
    assert not [a for a in db.audit_for("dp_dd_1") if a["action"] == "staged"]


def test_unexpected_error_is_a_clean_500(fresh, monkeypatch):
    from fastapi.testclient import TestClient

    def boom(*a, **k):
        raise RuntimeError("secret internal detail")
    monkeypatch.setattr(fresh, "stage_evidence", boom)
    c = TestClient(main.app, raise_server_exceptions=False)
    tok = client.__globals__["TOKEN"].search(c.get("/login").text).group(1)
    r = c.post("/disputes/dp_dd_1/stage", data={"ev_uncategorized_text": "x", "csrf": tok})
    assert r.status_code == 500 and "secret internal detail" not in r.text


def test_unknown_dispute_is_404(fresh):
    assert client().get("/disputes/dp_nope").status_code == 404


def test_one_broken_dispute_does_not_hide_the_rest(fresh, monkeypatch):
    real = fresh.get_charge

    def flaky(cid):
        if cid == "ch_fr_3":
            raise StripeActionError("Stripe timed out")
        return real(cid)
    monkeypatch.setattr(fresh, "get_charge", flaky)
    r = client().get("/")
    assert r.status_code == 200 and "Could not build" in r.text and "dp_dd_1" in r.text


def test_files_route_only_serves_this_disputes_pdfs(fresh):
    c = client()
    c.get("/disputes/dp_dd_1")
    assert c.get("/files/dp_dd_1/dp_dd_1_service_record.pdf").status_code == 200
    for bad in ("/files/dp_dd_1/..%2Fdp_dd_2%2Fdp_dd_2_receipt.pdf", "/files/..%2F..%2Fapp/main.py",
                "/files/dp_dd_1/nothing.pdf", "/files/dp_dd_1/%2E%2E"):
        assert c.get(bad).status_code == 404


# ---------- submit / accept / results ---------------------------------------

def test_accept_flow(fresh):
    c = client()
    assert c.post("/disputes/dp_lo_1/accept", data={}).status_code == 400
    assert fresh.get_dispute("dp_lo_1")["status"] == "needs_response"
    assert c.post("/disputes/dp_lo_1/accept", data={"confirm": "yes"}).status_code == 200
    assert fresh.get_dispute("dp_lo_1")["status"] == "lost"
    assert db.responses()["dp_lo_1"]["action"] == "accepted"
    assert c.post("/disputes/dp_lo_1/accept", data={"confirm": "yes"}).status_code == 409


def test_submit_records_strength_and_results_page_counts_it(fresh):
    c = client()
    c.post("/disputes/dp_dd_2/stage", data={"ev_cancellation_rebuttal": "x"})
    c.post("/disputes/dp_dd_2/submit", data={"confirm": "yes"})
    assert db.responses()["dp_dd_2"]["strength"] == "strong"
    c.post("/demo/disputes/dp_dd_2/resolve", data={"outcome": "won"})
    r = c.get("/results")
    assert r.status_code == 200
    s = main.stats_mod.compute(fresh.list_disputes(), db.responses(), db.outcomes())
    assert (s.handled.won, s.handled.lost) == (1, 0)
    assert (s.baseline.won, s.baseline.lost) == (1, 5)        # the made-up history
    assert s.by_strength["strong"].won == 1
    assert "$39.00" in r.text and "100%" in r.text


def test_demo_resolve_only_after_submission(fresh):
    assert client().post("/demo/disputes/dp_dd_1/resolve", data={"outcome": "won"}).status_code == 502
    assert fresh.get_dispute("dp_dd_1")["status"] == "needs_response"


# ---------- webhooks ---------------------------------------------------------

def _signed(body: dict, secret="whsec_test"):
    import stripe as sdk
    raw = json.dumps(body)
    ts = int(time.time())
    sig = sdk.WebhookSignature._compute_signature(f"{ts}.{raw}", secret)
    return raw, {"stripe-signature": f"t={ts},v1={sig}"}


def _event(type_, obj, livemode=False):
    return {"id": "evt_x", "object": "event", "type": type_, "livemode": livemode, "data": {"object": obj}}


def test_webhook_records_outcome_once(fresh, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    raw, h = _signed(_event("charge.dispute.closed", {"id": "dp_dd_1", "object": "dispute", "status": "won",
                                                      "reason": "subscription_canceled", "amount": 3900,
                                                      "currency": "usd"}))
    c = client()
    for _ in range(3):  # Stripe retries
        assert c.post("/webhooks/stripe", content=raw, headers=h).status_code == 200
    assert db.outcomes()["dp_dd_1"]["status"] == "won"
    assert len([a for a in db.audit_for("dp_dd_1") if a["action"] == "status"]) == 1


def test_webhook_ignores_events_from_the_other_mode(fresh, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(main, "MODE", "test")
    raw, h = _signed(_event("charge.dispute.closed", {"id": "dp_dd_1", "status": "lost"}, livemode=True))
    r = client().post("/webhooks/stripe", content=raw, headers=h)
    assert r.json().get("ignored") == "mode mismatch" and "dp_dd_1" not in db.outcomes()


def test_webhook_draft_failure_does_not_make_stripe_retry_forever(fresh, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    raw, h = _signed(_event("charge.dispute.created", {"id": "dp_missing"}))
    r = client().post("/webhooks/stripe", content=raw, headers=h)
    assert r.status_code == 200 and r.json()["drafted"] is False


def test_webhook_rejects_wrong_secret(fresh, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    raw, h = _signed(_event("charge.dispute.closed", {"id": "dp_dd_1", "status": "won"}), secret="whsec_other")
    assert client().post("/webhooks/stripe", content=raw, headers=h).status_code == 400
    assert "dp_dd_1" not in db.outcomes()


# ---------- small correctness fixes -----------------------------------------

def test_zero_decimal_currency():
    from app.engine import money
    assert money(3900, "jpy") == "JPY 3,900"
    assert money(3900, "usd") == "$39.00"
    assert money(3900, "GBP") == "£39.00"


def test_guest_checkout_charge_still_in_timeline(fresh):
    fresh.charges["ch_fr_3"]["customer"] = None
    c = main.get_case("dp_fr_1", fresh=True)
    assert any(e.disputed for e in c.p.timeline)


def test_merchant_text_is_escaped_in_pages(fresh, monkeypatch):
    evil = '<script>alert(1)</script>'

    class Src:
        def get(self, email):
            return {"events": [{"at": "2026-08-20T10:00:00Z", "type": "usage", "detail": evil}],
                    "contacts": {"emails": 0, "tickets": 0, "refund_requests": 0}}
    monkeypatch.setattr(main, "activity_source", Src())
    r = client().get("/disputes/dp_dd_2")
    assert evil not in r.text and "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text


def test_backup_is_a_consistent_copy_and_old_ones_are_pruned(fresh, tmp_path):
    import sqlite3
    db.log("dp_x", "t", "something")
    out = tmp_path / "bk"
    for i in range(4):
        (out / f"app-2000010{i}-000000.db").parent.mkdir(exist_ok=True)
        (out / f"app-2000010{i}-000000.db").write_bytes(b"old")
    path = db.backup(out, keep=3)
    kept = sorted(p.name for p in out.glob("app-*.db"))
    assert len(kept) == 3 and path.name in kept
    rows = sqlite3.connect(path).execute("SELECT action FROM audit WHERE dispute_id='dp_x'").fetchall()
    assert rows == [("something",)]


def test_lifespan_starts_and_logs(fresh, caplog):
    import logging
    from fastapi.testclient import TestClient
    caplog.set_level(logging.INFO, logger="dispute_desk")
    with TestClient(main.app) as c:
        assert c.get("/healthz").status_code == 200
    assert any("Dispute Desk starting: mode=demo" in r.message for r in caplog.records)
    assert not any(k in r.message for r in caplog.records for k in ("sk_", "rk_", "whsec_"))
