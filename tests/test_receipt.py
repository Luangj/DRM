import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.conftest import client as make_client

from app import db
from app.main import app, stripe as backend
from app.stripe_adapter import RealStripe, ReceiptError, download_stripe_pdf

ROOT = Path(__file__).parent.parent
PDF = b"%PDF-1.4\n...\n%%EOF"


# ---------- receipt in the app (mock backend) ------------------------------

def test_subscription_dispute_gets_receipt_and_uploads_it():
    c = make_client()
    r = c.get("/disputes/dp_dd_1")
    assert "dp_dd_1_receipt.pdf" in r.text
    assert "not attached automatically" not in r.text
    assert c.get("/files/dp_dd_1/dp_dd_1_receipt.pdf").content.startswith(b"%PDF")
    c.post("/disputes/dp_dd_1/stage", data={"ev_cancellation_rebuttal": "x"}, follow_redirects=True)
    assert "receipt" in backend.get_dispute("dp_dd_1")["evidence"]
    staged = [a for a in db.audit_for("dp_dd_1") if a["action"] == "staged"][-1]
    assert "receipt" in staged["detail"]


def test_one_off_charge_warns_instead_of_attaching():
    r = make_client().get("/disputes/dp_fr_1")
    assert "No Stripe invoice for this charge" in r.text
    assert "dp_fr_1_receipt.pdf" not in r.text


# ---------- download safety ----------------------------------------------

def fake_get(routes):
    def get(url):
        status, headers, body = routes[url]
        return SimpleNamespace(status_code=status, headers=headers, content=body)
    return get


def test_download_follows_stripe_redirects():
    get = fake_get({
        "https://pay.stripe.com/invoice/acct_1/x/pdf": (302, {"location": "https://files.stripe.com/f/x.pdf"}, b""),
        "https://files.stripe.com/f/x.pdf": (200, {}, PDF),
    })
    assert download_stripe_pdf("https://pay.stripe.com/invoice/acct_1/x/pdf", get) == PDF


@pytest.mark.parametrize("url,routes", [
    ("http://pay.stripe.com/x", {}),                                    # not https
    ("https://evil.example.com/x", {}),                                 # not Stripe
    ("https://stripe.com.evil.example/x", {}),                          # lookalike
    ("https://pay.stripe.com/x", {"https://pay.stripe.com/x": (302, {"location": "https://169.254.169.254/"}, b"")}),
    ("https://pay.stripe.com/x", {"https://pay.stripe.com/x": (200, {}, b"<html>not a pdf")}),
    ("https://pay.stripe.com/x", {"https://pay.stripe.com/x": (404, {}, b"")}),
    ("https://pay.stripe.com/x", {"https://pay.stripe.com/x": (200, {}, b"%PDF" + b"0" * (5 * 1024 * 1024))}),
])
def test_download_refuses_bad_responses(url, routes):
    with pytest.raises(ReceiptError):
        download_stripe_pdf(url, fake_get(routes))


def test_download_network_error_becomes_receipt_error():
    def boom(url):
        raise ConnectionError("down")
    with pytest.raises(ReceiptError):
        download_stripe_pdf("https://pay.stripe.com/x", boom)


# ---------- invoice lookup on current Stripe API versions -----------------

class Obj(dict):
    def to_dict(self):
        return dict(self)


def test_invoice_found_via_invoice_payment_when_charge_has_no_invoice_field():
    """API versions since 2025-03-31 dropped charge.invoice; the link is on InvoicePayment."""
    seen = {}
    inv = SimpleNamespace(billing_reason="subscription_cycle", invoice_pdf="https://pay.stripe.com/invoice/x/pdf")

    def ip_list(**kw):
        seen.update(kw)
        return SimpleNamespace(data=[SimpleNamespace(invoice=inv)])

    rs = RealStripe.__new__(RealStripe)
    rs.kw = {}
    rs.s = SimpleNamespace(InvoicePayment=SimpleNamespace(list=ip_list))
    out = rs._charge(Obj(id="ch_1", payment_intent="pi_1", billing_details={"email": "a@b.com"}))
    assert seen["payment"] == {"type": "payment_intent", "payment_intent": "pi_1"}
    assert out["billing_reason"] == "subscription_cycle"
    assert out["invoice_pdf"] == "https://pay.stripe.com/invoice/x/pdf"


def test_one_off_payment_intent_has_no_invoice():
    rs = RealStripe.__new__(RealStripe)
    rs.kw = {}
    rs.s = SimpleNamespace(InvoicePayment=SimpleNamespace(list=lambda **kw: SimpleNamespace(data=[])))
    out = rs._charge(Obj(id="ch_1", payment_intent="pi_1", billing_details={"email": "a@b.com"}))
    assert out["billing_reason"] is None and out["invoice_pdf"] is None
    assert rs.get_receipt_pdf(out) is None


# ---------- login: password without a real secret key --------------------

def _import_app(env_overrides):
    env = dict(os.environ)
    # blank, not removed: a developer's .env must not fill these back in
    env.update({k: "" for k in ("STRIPE_API_KEY", "DASHBOARD_PASSWORD", "SECRET_KEY", "ACTIVITY_URL")})
    env.update(env_overrides, DATA_DIR=os.environ["DATA_DIR"])
    return subprocess.run([sys.executable, "-c", "import app.main"], cwd=ROOT, env=env,
                          capture_output=True, text=True)


def test_password_without_secret_key_refuses_to_start():
    r = _import_app({"DASHBOARD_PASSWORD": "a-long-enough-password"})
    assert r.returncode != 0 and "SECRET_KEY" in r.stderr


def test_password_with_secret_key_starts():
    r = _import_app({"DASHBOARD_PASSWORD": "a-long-enough-password", "SECRET_KEY": "k" * 32})
    assert r.returncode == 0, r.stderr


def test_redirect_to_stripes_s3_bucket_is_allowed_but_not_as_first_url():
    s3 = "https://stripe-upload-api.s3.us-west-1.amazonaws.com/invoices/x.pdf"
    get = fake_get({"https://pay.stripe.com/invoice/x/pdf": (302, {"location": s3}, b""), s3: (200, {}, PDF)})
    assert download_stripe_pdf("https://pay.stripe.com/invoice/x/pdf", get) == PDF
    with pytest.raises(ReceiptError):
        download_stripe_pdf(s3, get)
    for evil in ("https://evil-bucket.s3.amazonaws.com/x", "https://stripe-upload-api.s3.amazonaws.com.evil.io/x"):
        g = fake_get({"https://pay.stripe.com/x": (302, {"location": evil}, b"")})
        with pytest.raises(ReceiptError):
            download_stripe_pdf("https://pay.stripe.com/x", g)


def test_upload_sends_only_the_short_file_name(tmp_path):
    deep = tmp_path / ("d" * 200) / "case_receipt.pdf"
    deep.parent.mkdir()
    deep.write_bytes(PDF)
    sent = {}
    rs = RealStripe.__new__(RealStripe)
    rs.kw = {}
    rs.s = SimpleNamespace(File=SimpleNamespace(create=lambda **k: sent.update(k) or SimpleNamespace(id="file_1")))
    assert rs.upload_evidence_file(str(deep)) == "file_1"
    assert sent["file"].name == "case_receipt.pdf" and sent["file"].read() == PDF
